"""New books (item cold start): can the platform recommend a book nobody
has rated yet?

ALS learns a book from its ratings, so a book without any has no factors
and can never be recommended by it. On the full UCSD catalogue that is
741,000 of 883,545 books. Only the book's text (its SBERT vector) can
place it. This measures how well, with the standard item cold-start
protocol:

1. A seeded tenth of the books with a vector become **new books**: every
   rating on them is removed from what the model and the profiles learn.
2. **Readers scored**: those with at least one liked (4 or 5 stars) rating
   on a new book and at least MIN_PROFILE ratings on the other books, a
   seeded sample.
3. Each reader's list is the new books only, ranked; a hit is a new book
   the reader liked. The same five measures as the revised evaluation:
   NDCG@10, Recall@10 (per reader: hits over min(10, liked new books)),
   HR@10, MRR, P@10 with its ceiling.

Rankings compared:

* **random**: what ALS can do for a book with no ratings, and what any
  list that ignores the books' texts gets;
* **SBERT, the thesis's profile**: the mean vector of every book the
  reader rated (``thesis.content_scores``);
* **SBERT, liked books**: the mean vector of the books they rated 4 or 5
  (every rated book where they liked none).

Each SBERT ranking is compared with random reader by reader (paired
t-test, Benjamini-Hochberg adjusted, effect size, share of readers better
off; ``stats.py``).

There is no most-rated baseline: a new book has no ratings to count, and
using the ratings it went on to get would be using the answer.

    docker compose run --rm -T -v "$PWD/data/ucsd:/data:ro" recommend \\
        python -m bookrs.evaluation.newbooks --source-id 54 --slice /data/koha_biblios.tsv
    docker compose run --rm -T recommend python -m bookrs.evaluation.newbooks --source-id 54
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

import numpy as np
from scipy.sparse import csr_matrix

from bookrs.evaluation.revised import K, K20, _f, _p, _signed, _top, heldout
from bookrs.evaluation.stats import benjamini_hochberg, paired
from bookrs.evaluation.thesis import (
    chunk_for, load, load_embeddings, restrict, slice_works,
)

log = logging.getLogger("bookrs.evaluation")

#: Share of the books with a vector that become new books.
NEW_SHARE = 0.10
#: Ratings on other books a reader needs for a profile.
MIN_PROFILE = 5
METRICS = ("ndcg10", "trunc_r10", "hr10", "mrr", "p10")
NAMES = {"ndcg10": "NDCG@10", "trunc_r10": "Recall@10", "hr10": "HR@10",
         "mrr": "MRR", "p10": "P@10"}


def pick_new(has_vector: np.ndarray, share: float, rng) -> np.ndarray:
    """A seeded share of the books that have a vector, as a bool mask."""
    usable = np.flatnonzero(has_vector)
    n = max(1, int(round(share * len(usable))))
    new = np.zeros(len(has_vector), dtype=bool)
    new[rng.choice(usable, size=min(n, len(usable)), replace=False)] = True
    return new


def _unit(rows: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(rows, axis=1, keepdims=True)
    return np.divide(rows, norm, out=np.zeros_like(rows), where=norm > 0)


def profile_scores(seen: csr_matrix, vectors: np.ndarray, new_unit: np.ndarray,
                   who: np.ndarray, fallback: csr_matrix | None = None) -> np.ndarray:
    """Cosine of each reader's mean book vector to every new book.

    ``seen``: the books that make the profile (all rated, or liked). A
    reader with none there uses ``fallback`` instead.
    """
    rows = seen[who]
    if fallback is not None:
        empty = np.asarray(rows.sum(axis=1)).ravel() == 0
        if empty.any():
            rows = rows.tolil()
            back = fallback[who]
            for k in np.flatnonzero(empty):
                rows[k] = back[k]
            rows = rows.tocsr()
    profile = _unit(np.asarray(rows @ vectors, dtype=np.float32))
    return profile @ new_unit.T


def run(data, vectors: np.ndarray, share: float, seed: int, max_readers: int,
        new: np.ndarray | None = None) -> dict:
    """``new``: which books are new (a bool mask); by default ``pick_new``."""
    rng = np.random.default_rng(seed)
    has_vector = np.abs(vectors).sum(axis=1) > 0
    if new is None:
        new = pick_new(has_vector, share, rng)
    new_idx = np.flatnonzero(new)
    local = np.full(len(new), -1, dtype=np.int64)
    local[new_idx] = np.arange(len(new_idx))
    n_readers = len(data.patrons)

    on_new = new[data.i]
    old = ~on_new
    shape_old = (n_readers, len(new))
    seen = csr_matrix((np.ones(int(old.sum()), dtype=np.float32),
                       (data.u[old], data.i[old])), shape=shape_old)
    liked_old = old & (data.r >= 4)
    seen_liked = csr_matrix((np.ones(int(liked_old.sum()), dtype=np.float32),
                             (data.u[liked_old], data.i[liked_old])), shape=shape_old)
    liked_new = on_new & (data.r >= 4)
    target = csr_matrix((np.ones(int(liked_new.sum()), dtype=np.int8),
                         (data.u[liked_new], local[data.i[liked_new]])),
                        shape=(n_readers, len(new_idx)))

    profile_size = np.bincount(data.u[old], minlength=n_readers)
    has_target = np.bincount(data.u[liked_new], minlength=n_readers) > 0
    eligible = np.flatnonzero(has_target & (profile_size >= MIN_PROFILE))
    readers = (eligible if not max_readers or len(eligible) <= max_readers
               else np.sort(rng.choice(eligible, size=max_readers, replace=False)))
    log.info("%d new books (%.0f%% of %d with a vector), %d ratings on them hidden; "
             "%d readers eligible, %d scored", len(new_idx), 100 * share,
             int(has_vector.sum()), int(on_new.sum()), len(eligible), len(readers))

    new_unit = _unit(vectors[new_idx].astype(np.float32))
    chunk = chunk_for(len(new_idx))
    score_rng = np.random.default_rng(seed + 1)
    methods = {
        "random (what ALS can do)": lambda who: score_rng.random(
            (len(who), len(new_idx)), dtype=np.float32),
        "SBERT, profile of every book rated (thesis)": lambda who: profile_scores(
            seen, vectors, new_unit, who),
        "SBERT, profile of books liked": lambda who: profile_scores(
            seen_liked, vectors, new_unit, who, fallback=seen),
    }
    results, per_reader = {}, {}
    for name, score in methods.items():
        t = time.monotonic()
        cols: dict[str, list] = {}
        for at in range(0, len(readers), chunk):
            who = readers[at:at + chunk]
            s = np.asarray(score(who), dtype=np.float32)
            top = _top(s, min(K20, s.shape[1]))
            for k, v in heldout(top, target[who].toarray() > 0).items():
                cols.setdefault(k, []).append(v)
        c = {k: np.concatenate(v) for k, v in cols.items()}
        n = len(c["p10"]) if c else 0
        summary = {"readers": n}
        for k, v in c.items():
            summary[k] = float(v.mean()) if n else float("nan")
        for k in ("ndcg10", "trunc_r10"):
            summary[f"{k}_ci95"] = (float(1.96 * c[k].std(ddof=1) / np.sqrt(n))
                                    if n > 1 else 0.0)
        results[name] = summary
        per_reader[name] = c
        log.info("%s scored in %.0fs", name, time.monotonic() - t)

    reference = "random (what ALS can do)"
    comparisons = []
    for name in methods:
        if name == reference:
            continue
        for k in ("ndcg10", "trunc_r10"):
            a, b = per_reader[name].get(k), per_reader[reference].get(k)
            if a is None or b is None or not len(a):
                continue
            comparisons.append({"model": name, "metric": k, **paired(a, b)})
    for row, adj in zip(comparisons, benjamini_hochberg([r["p"] for r in comparisons])):
        row["p_adjusted"] = adj
    liked_per_reader = np.asarray(target[readers].sum(axis=1)).ravel()
    return {"new_books": int(len(new_idx)), "books_with_vector": int(has_vector.sum()),
            "hidden_ratings": int(on_new.sum()), "eligible_readers": int(len(eligible)),
            "readers": int(len(readers)),
            "liked_new_per_reader": float(liked_per_reader.mean()) if len(readers) else 0.0,
            "methods": results, "comparisons": comparisons}


def report(header: list[str], r: dict) -> str:
    out = header + [
        f"{r['new_books']:,} new books ({r['new_books'] / max(r['books_with_vector'], 1):.0%} "
        f"of the {r['books_with_vector']:,} with a vector); their {r['hidden_ratings']:,} "
        f"ratings hidden from everything.",
        f"{r['readers']:,} readers scored ({r['eligible_readers']:,} eligible: a liked new "
        f"book and {MIN_PROFILE}+ ratings on other books); {r['liked_new_per_reader']:.1f} "
        f"liked new books each on average.",
        "",
        "Ranking the new books for each reader (liked = 4 or 5 stars)",
        f"{'':46}{'NDCG@10':>9}{'±95%':>8}{'Recall@10':>11}{'±95%':>8}{'HR@10':>8}"
        f"{'MRR':>8}{'P@10':>8}{'ceiling':>9}",
    ]
    for name, s in r["methods"].items():
        if not s.get("readers"):
            continue
        out.append(f"  {name:44}{_f(s['ndcg10'], 9)}{_f(s['ndcg10_ci95'])}"
                   f"{_f(s['trunc_r10'], 11)}{_f(s['trunc_r10_ci95'])}{_f(s['hr10'])}"
                   f"{_f(s['mrr'])}{_f(s['p10'])}{_f(s['ceiling'], 9)}")
    if r["comparisons"]:
        out += ["",
                "  Against random, reader by reader (paired t-test, p adjusted by "
                "Benjamini-Hochberg; d = mean difference / its sd)",
                f"  {'':44}{'':10}{'difference':>11}{'95% CI':>10}{'p (adj.)':>10}{'d':>7}"
                f"{'better':>8}{'same':>7}{'worse':>7}"]
        for c in r["comparisons"]:
            out.append(f"  {c['model']:44}{NAMES[c['metric']]:10}{_signed(c['difference'])}"
                       f"{'±' + format(c['ci95'], '.4f'):>10}{_p(c['p_adjusted'])}"
                       f"{c['d']:>+7.2f}{c['better']:>8.1%}{c['same']:>7.1%}"
                       f"{c['worse']:>7.1%}")
    out += ["",
            "Reading it:",
            "  The candidates are the new books only: a book no reader has rated yet.",
            "  ALS has no factors for them, so its list is as good as random.",
            "  Recall@10 is per reader: hits / min(10, the reader's liked new books).",
            "  ceiling   the best P@10 any ranking could reach for these readers."]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bookrs.evaluation.newbooks", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--slice", default=None, metavar="KOHA_BIBLIOS_TSV",
                    help="Only the fixture slice's books (koha_biblios.tsv).")
    ap.add_argument("--share", type=float, default=NEW_SHARE,
                    help="Share of the books with a vector made new (default 0.1).")
    ap.add_argument("--readers", type=int, default=20_000,
                    help="Readers scored, drawn with the seed (0: all eligible).")
    ap.add_argument("--min-ratings", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--json", default=None, help="Also write every number here.")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S")

    import psycopg

    t0 = time.monotonic()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        data = load(conn, a.source_id,
                    slice_works(conn, a.source_id, a.slice) if a.slice else None)
        data = restrict(data, a.min_ratings)
        vectors, n_vectors, model = load_embeddings(conn, a.source_id, data.works)
    log.info("%d ratings, %d readers, %d books, %d with a vector; loaded in %.0fs",
             data.n, len(data.patrons), len(data.works), n_vectors, time.monotonic() - t0)
    if not n_vectors:
        print(f"no content vectors for source {a.source_id}: embed the catalogue first",
              file=sys.stderr)
        return 1

    result = run(data, vectors, a.share, a.seed, a.readers)
    scope = "the thesis's 2,000-book slice" if a.slice else "everything the library holds"
    header = [f"New books (item cold start). Source {a.source_id}, {scope}: "
              f"{data.n:,} ratings, {len(data.patrons):,} readers, "
              f"{len(data.works):,} books with ratings. Vectors: {model}. Seed {a.seed}."]
    print(report(header, result), flush=True)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"source_id": a.source_id, "slice": bool(a.slice), **result},
                      fh, indent=2, default=float)
    return 0


if __name__ == "__main__":
    sys.exit(main())
