"""Does the model find taste that is really there?

The real evaluation (``thesis.py``) scores the model against what real
readers happened to rate. Two things hold that score down for every
model: people rate inconsistently, and a book a reader would have loved
but never met counts as a miss. Neither can be removed from real data.

Here they can. The books are the real 2,000 -- their real Goodreads
genres and the description vectors the platform already holds -- but
the readers are generated, so each one's true taste is known:

* a taste over the ten Goodreads genres (most readers like a few), and
* a hidden "style" preference, over a hidden style each book is given,
  that no text reveals. Real readers like things genres do not capture;
  without this, content-based recommendation would be handed a world
  in which genre is everything.

A reader reads books in proportion to how much they would like them and
how popular they are, then rates them: better-liked books get higher
stars. How many books each reader reads and the spread of stars are
copied from the real ratings in the library. A noise level replaces
that share of each reader's reads with books picked at random and
stars picked at random -- taste-free behaviour, the stand-in for
everything a model cannot know.

Every method is then scored two ways:

* **held-out** -- exactly the real protocol: 80/20 split, rank every
  book, compare with the 20%. Comparable to the real numbers.
* **truth** -- the books this reader would love: their top 5% by true
  taste (100 of 2,000), among those not in their training ratings.
  P@10 is then the share of the ten recommendations the reader would
  love; a perfect model scores 1.0. (Asking for each reader's exact ten
  best of 2,000 would test whether a model can pin down a precise
  order, not whether it finds good books.)

Two rows know what no model can:

* **true taste** ranks by the real utility. On truth it is 1.0 by
  construction. On held-out it is *not* a ceiling: readers choose by
  taste and by popularity, so taste alone predicts poorly what they
  happened to read. On the 2,000-book slice it sat above ALS; across
  the full catalogue, where popularity varies far more, it falls well
  below -- the held-out score rewards predicting what was read, not
  what would be loved.
* **how readers chose** ranks by the generator's own reading odds
  (utility over temperature, plus popularity). It is the best possible
  order for the held-out books, and so the true ceiling on held-out at
  that noise level.

These are generated readers. Their scores say whether the methods work
when the answer is known; they are not a substitute for the scores on
real readers, and are reported beside them, never instead.

    docker compose run --rm -T -v "$PWD/data/ucsd:/data:ro" recommend \\
        python -m bookrs.evaluation.synthetic --source-id 54 \\
        --books /data/books.jsonl --biblios /data/koha_biblios.tsv \\
        --genres /data/goodreads_book_genres_initial.json.gz
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sys
import time
from dataclasses import dataclass

import numpy as np
from scipy.sparse import csr_matrix

from bookrs.evaluation.thesis import (
    Scores, blend, content_scores, evaluate, fit, split,
)

log = logging.getLogger("bookrs.evaluation")

GENRES = (
    "children", "comics, graphic", "fantasy, paranormal", "fiction",
    "history, historical fiction, biography", "mystery, thriller, crime",
    "non-fiction", "poetry", "romance", "young-adult",
)


@dataclass
class World:
    """The real books, and what is true about them."""

    genre: np.ndarray        # (n, 10) rows sum to 1
    style: np.ndarray        # (n, d) hidden, unit-scale
    log_pop: np.ndarray      # (n,) log of real rating counts, centred
    vectors: np.ndarray      # (n, e) the platform's description vectors
    activity: np.ndarray     # real ratings-per-reader counts, to resample
    stars: np.ndarray        # (5,) real share of 1..5 stars


@dataclass
class Readers:
    taste: np.ndarray        # (m, 10)
    style: np.ndarray        # (m, d)


@dataclass
class Settings:
    style_dims: int = 16
    genre_concentration: float = 0.3   # Dirichlet: low = few favourite genres
    temperature: float = 0.5           # how strongly reading follows liking
    popularity: float = 1.0            # how strongly reading follows popularity
    rating_noise: float = 0.5          # stars follow liking, not exactly


def make_readers(m: int, s: Settings, rng, n_genres: int = len(GENRES)) -> Readers:
    taste = rng.dirichlet(np.full(n_genres, s.genre_concentration), size=m)
    style = rng.normal(size=(m, s.style_dims))
    style /= np.linalg.norm(style, axis=1, keepdims=True)
    return Readers(taste.astype(np.float32), style.astype(np.float32))


def utility(world: World, readers: Readers, rows: np.ndarray) -> np.ndarray:
    """How much each reader truly likes each book: genre and style, each
    standardised per reader so neither dominates by scale."""
    g = readers.taste[rows] @ world.genre.T
    h = readers.style[rows] @ world.style.T
    def z(x):
        return (x - x.mean(axis=1, keepdims=True)) / (x.std(axis=1, keepdims=True) + 1e-9)
    return (z(g) + z(h)).astype(np.float32)


def generate(world: World, readers: Readers, noise: float, s: Settings, rng,
             chunk: int | None = None):
    """Reads and stars for every reader. Returns (u, i, r) arrays.

    ``chunk``: readers generated at once, by default 2,000 on the slice
    and fewer on a larger catalogue, so a chunk's scores stay near 4
    million cells."""
    m, n = len(readers.taste), len(world.genre)
    chunk = chunk or max(16, min(2000, 4_000_000 // max(n, 1)))
    counts = np.minimum(rng.choice(world.activity, size=m), n // 2)
    star_values = np.arange(1, 6)
    share = np.asarray(world.stars, dtype=np.float64)
    share = share / share.sum()
    cum = np.cumsum(share)
    us, is_, rs = [], [], []
    for at in range(0, m, chunk):
        rows = np.arange(at, min(at + chunk, m))
        u = utility(world, readers, rows)
        logits = u / s.temperature + s.popularity * world.log_pop
        # Gumbel top-k: a sample without replacement, weighted by exp(logits)
        keys = logits + rng.gumbel(size=logits.shape)
        order = first_by_key(keys, int(counts[rows].max()))
        for j, row in enumerate(rows):
            k = int(counts[row])
            n_random = int(round(noise * k))
            chosen = order[j, :k - n_random]
            if n_random:
                free = np.ones(n, dtype=bool)
                free[chosen] = False
                pool = np.flatnonzero(free)
                chosen = np.concatenate([chosen, rng.choice(pool, size=n_random, replace=False)])
            # Stars: rank the read books by liking (plus noise), then cut
            # at the real star shares, so the spread matches the library.
            liked = u[j, chosen] + rng.normal(scale=s.rating_noise, size=len(chosen))
            rank = np.argsort(np.argsort(liked)) / max(len(chosen) - 1, 1)
            stars = star_values[np.searchsorted(cum, rank, side="left").clip(0, 4)]
            if n_random:
                stars[-n_random:] = rng.choice(star_values, size=n_random, p=share)
            us.append(np.full(len(chosen), row, dtype=np.int32))
            is_.append(chosen.astype(np.int32))
            rs.append(stars.astype(np.int8))
    u, i, r = np.concatenate(us), np.concatenate(is_), np.concatenate(rs)
    order = np.lexsort((i, u))
    return u[order], i[order], r[order]


def first_by_key(keys: np.ndarray, deep: int) -> np.ndarray:
    """Each row's ``deep`` highest keys, highest first: the same as the
    first ``deep`` columns of a full sort, at a fraction of the cost on a
    large catalogue."""
    n = keys.shape[1]
    if deep >= n:
        return np.argsort(-keys, axis=1)
    part = np.argpartition(-keys, deep - 1, axis=1)[:, :deep]
    inner = np.argsort(-np.take_along_axis(keys, part, axis=1), axis=1)
    return np.take_along_axis(part, inner, axis=1)


LOVE = 0.05


def truth(world: World, readers: Readers, rows: np.ndarray, seen: csr_matrix,
          share: float = LOVE) -> csr_matrix:
    """The books each reader would love -- their top ``share`` of the
    catalogue by true taste -- among those not in training."""
    n = world.genre.shape[0]
    k = max(10, int(round(share * n)))
    step = max(16, 4_000_000 // max(n, 1))
    tops = []
    for at in range(0, len(rows), step):
        part = rows[at:at + step]
        u = utility(world, readers, part)
        u[seen[part].toarray() > 0] = -np.inf
        tops.append(np.argpartition(-u, k - 1, axis=1)[:, :k])
    top = np.concatenate(tops) if tops else np.zeros((0, k), dtype=np.int64)
    r = np.repeat(rows, k)
    return csr_matrix((np.ones(len(r), dtype=np.int8), (r, top.ravel())),
                      shape=seen.shape)


def gini(x: np.ndarray) -> float:
    x = np.sort(np.asarray(x, dtype=np.float64))
    n = len(x)
    return float((2 * np.arange(1, n + 1) - n - 1) @ x / (n * x.sum())) if x.sum() else 0.0


def run_level(world: World, noise: float, args, s: Settings) -> dict:
    from bookrs.evaluation.coldstart import fold_in, reveal_order
    from bookrs.evaluation.thesis import CONFIDENCE

    rng = np.random.default_rng(args.seed)
    readers = make_readers(args.readers, s, rng, world.genre.shape[1])
    t0 = time.monotonic()
    u, i, r = generate(world, readers, noise, s, rng)
    m, n = args.readers, len(world.genre)
    shape = (m, n)
    log.info("noise %.0f%%: %d reads by %d readers in %.0fs", 100 * noise, len(u), m,
             time.monotonic() - t0)

    held = split(u, m, 0.2, args.seed)
    tr = ~held
    conf = CONFIDENCE["1+2r"](r[tr].astype(np.float32), np.zeros(tr.sum(), np.float32))
    train = csr_matrix((conf.astype(np.float32), (u[tr], i[tr])), shape=shape)
    test = csr_matrix((np.ones(held.sum(), np.int8), (u[held], i[held])), shape=shape)
    readers_f, works_f = fit(train, args.factors, args.regularization, args.iterations, args.seed)

    sample = np.sort(np.random.default_rng(args.seed + 1).choice(m, size=min(args.scored, m),
                                                                 replace=False))
    best = truth(world, readers, sample, train)
    binary = (train > 0).astype(np.float32).tocsr()
    n_train = np.asarray(binary.sum(axis=1)).ravel()
    pop = np.asarray(binary.sum(axis=0)).ravel()

    methods = {
        "most-read books": lambda w: np.tile(pop, (len(w), 1)),
        "content only": lambda w: content_scores(binary, n_train, world.vectors, w),
        "ALS": lambda w: readers_f[w] @ works_f.T,
        "hybrid, alpha 0.1": lambda w: blend(0.1, content_scores(binary, n_train, world.vectors, w),
                                             readers_f[w] @ works_f.T),
        "true taste": lambda w: utility(world, readers, w),
        "how readers chose (best on held-out)": lambda w: (
            utility(world, readers, w) / s.temperature + s.popularity * world.log_pop),
    }
    rows = {name: (evaluate(f, train, test, sample), evaluate(f, train, best, sample))
            for name, f in methods.items()}

    # New readers: fit without some, reveal a few of their reads.
    cold = np.sort(np.random.default_rng(args.seed + 2).choice(
        np.flatnonzero(np.bincount(u[tr], minlength=m) >= 20), size=min(args.cold, m // 10),
        replace=False))
    warm = ~np.isin(u, cold)
    _, cold_books = fit(csr_matrix((np.where(tr & warm, 1.0 + 2.0 * r, 0).astype(np.float32),
                                    (u, i)), shape=shape),
                        args.factors, args.regularization, args.iterations, args.seed)
    gram = cold_books.T.astype(np.float64) @ cold_books.astype(np.float64)
    position = reveal_order(u, tr, args.seed + 3)
    cold_truth = truth(world, readers, cold, csr_matrix(
        (np.ones(int((tr & ~warm).sum()), np.int8), (u[tr & ~warm], i[tr & ~warm])), shape=shape))
    slot = np.full(m, -1)
    slot[cold] = np.arange(len(cold))
    new_rows = {}
    for k in (5, 20):
        shown = ~warm & tr & (position < k)
        given = csr_matrix(((1.0 + 2.0 * r[shown]).astype(np.float32), (u[shown], i[shown])),
                           shape=shape)
        gb = (given > 0).astype(np.float32).tocsr()
        gn = np.asarray(gb.sum(axis=1)).ravel()
        as_thesis = given.copy()
        as_thesis.data[:] = 3.0
        x_t = fold_in(as_thesis[cold], cold_books, args.regularization, None)
        x_f = fold_in(given[cold], cold_books, args.regularization, gram)
        for name, f in {
            "most-read books": lambda w: np.tile(pop, (len(w), 1)),
            "content only": lambda w: content_scores(gb, gn, world.vectors, w),
            "folding-in, as in the thesis": lambda w: x_t[slot[w]] @ cold_books.T,
            "folding-in, full": lambda w: x_f[slot[w]] @ cold_books.T,
        }.items():
            new_rows.setdefault(name, []).append(evaluate(f, given, cold_truth, cold))
    return {"reads": len(u), "gini": gini(np.bincount(i, minlength=n)), "rows": rows,
            "new": new_rows, "seconds": time.monotonic() - t0}


def load_world(conn, source_id: int, books_path: str, biblios_path: str, genres_path: str,
               s: Settings, seed: int) -> tuple[World, dict]:
    from bookrs.evaluation.thesis import load, load_embeddings, restrict, slice_works

    ucsd_to_bib = {}
    with open(biblios_path, encoding="utf-8") as fh:
        next(fh)
        for line in fh:
            a, b = line.rstrip("\n").split("\t")
            ucsd_to_bib[a] = b
    gid_to_bib = {}
    for line in open(books_path, encoding="utf-8"):
        b = json.loads(line)
        if b["ucsd_book_id"] in ucsd_to_bib:
            gid_to_bib[b["goodreads_id"]] = ucsd_to_bib[b["ucsd_book_id"]]
    bib_to_work = dict(conn.execute(
        "SELECT regexp_replace(source_record_id, '^.*:', ''), id FROM works "
        "WHERE source_id = %s AND deleted_at IS NULL", (source_id,)).fetchall())

    genre_of: dict[int, np.ndarray] = {}
    wanted = set(gid_to_bib)
    with gzip.open(genres_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            gid = str(rec.get("book_id"))
            if gid not in wanted:
                continue
            v = np.array([float(rec.get("genres", {}).get(g, 0)) for g in GENRES])
            work = bib_to_work.get(gid_to_bib[gid])
            if work is not None and v.sum() > 0:
                genre_of[int(work)] = v / v.sum()

    works = np.array(sorted(genre_of), dtype=np.int64)
    vectors, n_vec, model = load_embeddings(conn, source_id, works)
    # What is copied from the real library -- how popular each book is,
    # how many books a reader rates, the spread of stars -- is taken from
    # the slice's population only: its books, and the readers with ten or
    # more ratings among them. While the library held only the slice that
    # was every rating; once it holds more, the generated readers still
    # imitate the same real ones.
    real = restrict(load(conn, source_id, slice_works(conn, source_id, biblios_path)), 10)
    by_work = np.bincount(real.i, minlength=len(real.works))
    counts = {int(w): int(c) for w, c in zip(real.works, by_work)}
    pop = np.array([counts.get(int(w), 1) or 1 for w in works], dtype=np.float64)
    activity = np.bincount(real.u, minlength=len(real.patrons)).astype(np.int64)
    stars = np.bincount(real.r, minlength=6)[1:6].astype(np.float64)

    rng = np.random.default_rng(seed + 7)
    style = rng.normal(size=(len(works), s.style_dims)) / np.sqrt(s.style_dims)
    log_pop = np.log(pop)
    world = World(np.array([genre_of[int(w)] for w in works], dtype=np.float32),
                  style.astype(np.float32), (log_pop - log_pop.mean()).astype(np.float32),
                  vectors, activity, stars / stars.sum())
    info = {"works": len(works), "with_vectors": n_vec, "model": model,
            "real_gini": gini(pop), "activity_median": int(np.median(activity))}
    return world, info


def load_world_full(conn, source_id: int, s: Settings, seed: int) -> tuple[World, dict]:
    """The world on everything the library holds: every book rated by the
    readers with ten or more ratings, its genre the library's own
    collection (Koha's items.ccode, the thesis's 11 genres, one per book),
    and popularity, ratings per reader and stars copied from those same
    real readers. Books with no vector or no genre are left out."""
    from bookrs.evaluation.revised import load_genres
    from bookrs.evaluation.thesis import load, load_embeddings, restrict

    real = restrict(load(conn, source_id, None), 10)
    vectors, n_vec, model = load_embeddings(conn, source_id, real.works)
    genre, names = load_genres(conn, real.works)
    has_vector = np.abs(vectors).sum(axis=1) > 0
    keep = (genre >= 0) & has_vector
    by_work = np.bincount(real.i, minlength=len(real.works)).astype(np.float64)
    pop = np.maximum(by_work[keep], 1)
    one_hot = np.zeros((int(keep.sum()), len(names)), dtype=np.float32)
    one_hot[np.arange(len(one_hot)), genre[keep]] = 1.0
    activity = np.bincount(real.u, minlength=len(real.patrons)).astype(np.int64)
    stars = np.bincount(real.r, minlength=6)[1:6].astype(np.float64)

    rng = np.random.default_rng(seed + 7)
    style = rng.normal(size=(len(one_hot), s.style_dims)) / np.sqrt(s.style_dims)
    log_pop = np.log(pop)
    world = World(one_hot, style.astype(np.float32),
                  (log_pop - log_pop.mean()).astype(np.float32),
                  vectors[keep].astype(np.float32), activity, stars / stars.sum())
    info = {"works": int(keep.sum()), "with_vectors": int(has_vector[keep].sum()), "model": model,
            "real_gini": gini(pop), "activity_median": int(np.median(activity)),
            "genres": len(names)}
    return world, info


def table(title, rows, scores_of):
    head = f"{'':34}{'P@10':>8}{'R@10':>8}{'MRR':>8}{'HR@10':>8}{'NDCG@10':>9}"
    out = ["", title, head]
    for name, s in rows.items():
        sc = scores_of(s)
        out.append(f"  {name:32}{sc.p10:>8.4f}{sc.r10:>8.4f}{sc.mrr:>8.4f}"
                   f"{sc.hr10:>8.4f}{sc.ndcg10:>9.4f}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bookrs.evaluation.synthetic", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--full", action="store_true",
                    help="Every book the readers rated, with the library's own genres "
                         "(items.ccode), instead of the slice with Goodreads genres.")
    ap.add_argument("--books", help="books.jsonl (the slice)")
    ap.add_argument("--biblios", help="koha_biblios.tsv (the slice)")
    ap.add_argument("--genres", help="goodreads_book_genres_initial.json.gz (the slice)")
    ap.add_argument("--readers", type=int, default=50_000)
    ap.add_argument("--scored", type=int, default=5_000)
    ap.add_argument("--cold", type=int, default=2_000)
    ap.add_argument("--noise", default="0,0.1,0.3,0.5")
    ap.add_argument("--factors", type=int, default=128)
    ap.add_argument("--regularization", type=float, default=0.1)
    ap.add_argument("--iterations", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    # The generator's settings, for a sensitivity check: does the order of
    # the methods hold when readers follow popularity or taste more or less?
    ap.add_argument("--temperature", type=float, default=Settings.temperature,
                    help="How strongly reading follows liking (lower: more).")
    ap.add_argument("--popularity", type=float, default=Settings.popularity,
                    help="How strongly reading follows popularity (0: not at all).")
    a = ap.parse_args(argv)
    if not a.full and not (a.books and a.biblios and a.genres):
        ap.error("--books, --biblios and --genres are needed unless --full is given")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    import psycopg

    s = Settings(temperature=a.temperature, popularity=a.popularity)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if a.full:
            world, info = load_world_full(conn, a.source_id, s, a.seed)
        else:
            world, info = load_world(conn, a.source_id, a.books, a.biblios, a.genres, s, a.seed)
    if a.full:
        print(f"\nBooks: {info['works']:,} real books, everything the readers rated, with the "
              f"library's {info['genres']} genres ({info['with_vectors']:,} with description "
              f"vectors, {info['model']}).")
    else:
        print(f"\nBooks: {info['works']:,} real books with Goodreads genres "
              f"({info['with_vectors']:,} with description vectors, {info['model']}).")
    print(f"Copied from the real library: ratings per reader (median {info['activity_median']}), "
          f"the spread of stars. Real popularity Gini {info['real_gini']:.2f}.")
    print(f"Generated: {a.readers:,} readers; {a.scored:,} scored; {a.cold:,} kept out as new readers. "
          f"ALS k={a.factors}, lambda={a.regularization:g}, {a.iterations} iterations, c = 1 + 2r.")
    print(f"Generator: temperature {s.temperature:g}, popularity {s.popularity:g}, "
          f"style dimensions {s.style_dims}, genre concentration {s.genre_concentration:g}.")

    for noise in (float(x) for x in a.noise.split(",")):
        res = run_level(world, noise, a, s)
        print(f"\n===== noise {100 * noise:.0f}%: {res['reads']:,} reads, "
              f"generated popularity Gini {res['gini']:.2f} =====")
        for line in table("scored against held-out ratings (the real protocol)",
                          res["rows"], lambda t: t[0]):
            print(line)
        for line in table("scored against true taste (books the reader would love, their top 5%; perfect = 1.0)",
                          res["rows"], lambda t: t[1]):
            print(line)
        print("\nnew readers, scored against true taste: P@10 after 5 and after 20 ratings")
        for name, (five, twenty) in res["new"].items():
            print(f"  {name:32}{five.p10:>8.4f}{twenty.p10:>8.4f}")
    print("\nGenerated readers: these say whether the methods recover taste that is known to be "
          "there. They are reported beside the real results, not instead of them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
