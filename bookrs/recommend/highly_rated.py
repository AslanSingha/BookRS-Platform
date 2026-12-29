"""Highly rated in this library: the thesis's "Trending" section.

The thesis (BookRS-System, ``recommender._build_trending_pool`` and
``get_trending``) builds it like this, and so does this module:

* books with at least 1,000 ratings;
* scored ``mean rating x log(1 + number of ratings)``: rated highly *and*
  by many readers;
* one book per author, best first, and the best 200 kept as a pool;
* every ten minutes a different 100 of the pool, drawn with the window
  as the seed, shown best first.

Three things differ, each on purpose:

* **The name.** Nothing in the score measures time -- what is new or
  rising -- so the OPAC calls it "Highly rated in this library", not
  "Trending right now".
* **One book per author by the whole name.** The thesis keeps the first
  word of the first author's name, so every "Stephen" (King, Hawking,
  Chbosky) counts as one author, and so does every "J.K.". Here the
  name is compared whole, as the same-book rules compare it.
* **The library's own ratings.** The mean and the count are those of the
  ratings this library holds (Koha's ``ratings``), as every other list
  on the platform is; the thesis used Goodreads's global counts.

The pool is built at each refit (``pipeline.factorise``) and stored, so
a page reads 200 rows instead of averaging millions of ratings.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

import numpy as np

#: Ratings a book needs to be considered (the thesis's threshold).
MIN_RATINGS = 1000
#: Books kept in the pool (the thesis's 200).
POOL_SIZE = 200
#: Books shown in one ten-minute window (the thesis's 100).
SHOWN = 100
#: Seconds a window lasts (the thesis's ten minutes).
WINDOW = 600


@dataclass(frozen=True)
class Entry:
    work_id: int
    mean_rating: float
    n_ratings: int
    score: float


_ACCENTS = re.compile(r"[\u0300-\u036f]")


def name_key(name: str) -> str:
    """An author's name compared whole: lower case, Latin accents dropped,
    letters, digits and marks run together -- "J.K. Rowling" and "J. K.
    Rowling" are one author, "Stephen King" and "Stephen Hawking" two.
    The same key as the API's same-book rules (``api.main._name_key``),
    kept here so the refit does not import the web service."""
    t = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFD", (name or "").lower())))
    return "".join(c for c in t if unicodedata.category(c)[0] in "LNM" and c != "_")


def per_work(works: np.ndarray, ratings: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(work ids, mean rating, number of ratings) over every rating given."""
    ids, inverse, counts = np.unique(works, return_inverse=True, return_counts=True)
    sums = np.bincount(inverse, weights=ratings.astype(np.float64), minlength=len(ids))
    return ids, sums / counts, counts


def build_pool(ids, means, counts, first_author: dict, min_ratings: int = MIN_RATINGS,
               size: int = POOL_SIZE) -> list[Entry]:
    """The pool: books with ``min_ratings`` or more, best score first, one
    per author (``first_author``: work id -> the first author's name
    key; a book with no author is kept, each as its own)."""
    rows = [Entry(int(w), float(m), int(c), float(m) * math.log1p(int(c)))
            for w, m, c in zip(ids, means, counts) if int(c) >= min_ratings]
    rows.sort(key=lambda e: (-e.score, e.work_id))
    pool, authors = [], set()
    for e in rows:
        who = first_author.get(e.work_id, "")
        if who:
            if who in authors:
                continue
            authors.add(who)
        pool.append(e)
        if len(pool) == size:
            break
    return pool


def window_of(now: float) -> int:
    """The ten-minute window ``now`` (seconds since the epoch) falls in."""
    return int(now // WINDOW)


def rotation(pool: list[Entry], window: int, shown: int = SHOWN) -> list[Entry]:
    """The books shown in one window: ``shown`` of the pool, drawn with the
    window as the seed (the same for everyone in that window, different
    in the next), best score first."""
    if not pool:
        return []
    rng = np.random.RandomState(window % (2 ** 32))
    pick = rng.choice(len(pool), size=min(shown, len(pool)), replace=False)
    return sorted((pool[i] for i in pick), key=lambda e: (-e.score, e.work_id))


def store(cur, source_id: int, works, ratings) -> int:
    """Rebuild the stored pool from every rating the library holds
    (``works``, ``ratings``: one entry per rating). Returns the books kept."""
    ids, means, counts = per_work(np.asarray(works), np.asarray(ratings))
    return store_per_work(cur, source_id, ids, means, counts)


def store_per_work(cur, source_id: int, ids, means, counts) -> int:
    """``store`` from each book's mean rating and number of ratings."""
    import logging
    log = logging.getLogger(__name__)
    eligible = [int(x) for x, c in zip(ids, counts) if c >= MIN_RATINGS]
    authors = {}
    if eligible:
        cur.execute("SELECT id, authors FROM works WHERE id = ANY(%s)", (eligible,))
        authors = {int(i): name_key(a[0]) if a else "" for i, a in cur.fetchall()}
    pool = build_pool(ids, means, counts, authors)
    cur.execute("DELETE FROM highly_rated WHERE source_id = %s", (source_id,))
    cur.executemany(
        "INSERT INTO highly_rated (source_id, work_id, mean_rating, n_ratings, score) "
        "VALUES (%s, %s, %s, %s, %s)",
        [(source_id, e.work_id, e.mean_rating, e.n_ratings, e.score) for e in pool])
    log.info("highly rated: %d books in the pool (%d with %d or more ratings)",
             len(pool), len(eligible), MIN_RATINGS)
    return len(pool)


def main(argv=None) -> int:
    """Rebuild the pool now, without waiting for the next refit."""
    import argparse
    import logging
    import os

    import psycopg

    ap = argparse.ArgumentParser(prog="bookrs.recommend.highly_rated", description=main.__doc__)
    ap.add_argument("--source-id", type=int, required=True)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute(
            "SELECT work_id, avg(rating), count(*) FROM ratings WHERE source_id = %s "
            "GROUP BY work_id HAVING count(*) >= %s", (a.source_id, MIN_RATINGS)).fetchall()
        ids = np.array([int(x[0]) for x in rows], dtype=np.int64)
        means = np.array([float(x[1]) for x in rows])
        counts = np.array([int(x[2]) for x in rows], dtype=np.int64)
        with conn.cursor() as cur:
            kept = store_per_work(cur, a.source_id, ids, means, counts)
        conn.commit()
    print(f"highly rated: {kept} books stored for source {a.source_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
