"""The revised offline evaluation, to the field's standard practice.

The thesis's held-out protocol (``thesis.py``) asks one narrow question:
did the model put the exact books a reader went on to rate into their
top 10? Reported as P@10 alone it is hard to read: a reader with two
held-out books cannot score above 0.2, and a book the reader would love
but never rated counts as wrong (even perfect knowledge of each
generated reader's taste scores only 0.29 on it, ``synthetic.py``).

So the same models are scored the way recommender-system research
reports results:

1. **Main score: NDCG@10 and Recall@10 on held-out books the reader
   liked (4 or 5 stars)**, every list ranked against every book the
   reader has not rated (no sampled candidates). Both are per reader:
   Recall@K is hits over min(K, the reader's liked held-out books), so
   1.0 is the best list each reader could get, whatever their history.
   Also at K = 20, and NDCG@10 with graded relevance (5 stars above 4).
   Each model is compared with ALS reader by reader: paired t-test,
   Benjamini-Hochberg adjusted, with the effect size and how many readers
   get a better list (``stats.py``).
2. **Supporting measures** on the same lists: P@10 with its ceiling,
   R@10, MAP@10, MRR, HR@10; and the thesis's own definition (any held-out
   rating counts), for comparison with the thesis.
3. **Leave one out**: one liked held-out book per reader, ranked against
   every book the reader has not rated, their other held-out books left
   out. HR@10 and NDCG@10, the standard pair.
4. **Popular and less-known books**: Recall@10 separately on liked
   held-out books among the most-rated fifth of the catalogue (the head)
   and the rest (the tail).
5. **Genre match**: the share of the top 10 in the reader's own genres
   (those making up 20% or more of their training books), against what
   a random list would get.
6. **Beyond accuracy**: catalogue coverage, share outside the head,
   novelty, diversity within a list, and the Gini coefficient of how
   often each book is recommended (0 = all equally, 1 = one book only).
7. **Similar books**: for a sample of books, the share of their ten most
   similar that share their genre, by meaning, by ALS, and by the blend
   the API uses (0.7 meaning + 0.3 ALS over the 50 closest by meaning),
   beside lighter weights on meaning (0.5, 0.3).

Models: the most-rated books, content (the thesis's reader profile: the
mean vector of the books they rated), two strong simple baselines,
item-KNN and EASE^R (``baselines.py``; tuned on a validation split of
the training ratings, and run only where a books-by-books matrix fits),
ALS with the thesis's settings, and the thesis's hybrid.

It runs on the 2,000-book slice (``--slice koha_biblios.tsv``, the
population the thesis and the report used) or on everything the library
holds. On the full catalogue the candidates are the books with at least
one rating (a held-out rating can only ever be on one of those), and the
readers scored are a seeded sample (``--readers``, 20,000 by default).

    docker compose run --rm -T -v "$PWD/data/ucsd:/data:ro" recommend \\
        python -m bookrs.evaluation.revised --source-id 54 --slice /data/koha_biblios.tsv
    docker compose run --rm -T recommend python -m bookrs.evaluation.revised --source-id 54
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass, field

import numpy as np
from scipy.sparse import csr_matrix

from bookrs.evaluation import baselines
from bookrs.evaluation.stats import benjamini_hochberg, paired
from bookrs.evaluation.thesis import (
    CONFIDENCE, blend, content_scores, fit, load, load_embeddings, restrict,
    slice_works, split,
)

log = logging.getLogger("bookrs.evaluation")

K = 10
K20 = 20
DEEP = 50
#: A genre is one of the reader's own when it makes up at least this
#: share of the books they rated in training (and the most frequent
#: always is).
GENRE_SHARE = 0.2
#: The head: the most-rated fifth of the catalogue (the usual short-head
#: cut in long-tail evaluation).
HEAD_SHARE = 0.20
#: Graded relevance for liked books: gain 2^g - 1 with g = 1 for 4 stars
#: and 2 for 5 stars.
GAIN = {4: 1, 5: 3}
#: Readers the baselines are tuned on (validation split).
VALIDATION_READERS = 5_000

_DISCOUNT = 1.0 / np.log2(np.arange(2, K20 + 2))
_IDEAL = np.concatenate(([0.0], np.cumsum(_DISCOUNT)))


# -- per-reader arithmetic, on small arrays ---------------------------------

def heldout(top: np.ndarray, rel: np.ndarray,
            gain: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """Per-reader scores of ranked lists against held-out books.

    ``top``: (n, >=K) work indices, best first (K20 columns for the @20
    scores). ``rel``: (n, works) bool. ``gain``: (n, works), the graded
    gain of each relevant book, for graded NDCG@10. Readers with no
    relevant book are left out (they are counted by the caller). Returns
    arrays of equal length, one entry per reader kept.
    """
    n_rel = rel.sum(axis=1)
    keep = n_rel > 0
    top, rel, n_rel = top[keep], rel[keep], n_rel[keep]
    width = min(K20, top.shape[1])
    hit20 = np.take_along_axis(rel, top[:, :width], axis=1)
    hit = hit20[:, :K]
    got, got20 = hit.sum(axis=1), hit20.sum(axis=1)
    cap, cap20 = np.minimum(n_rel, K), np.minimum(n_rel, K20)
    precision_at = np.cumsum(hit, axis=1) / np.arange(1, K + 1)
    first = np.where(hit.any(axis=1), hit.argmax(axis=1) + 1, 0)
    out = {
        "p10": got / K,
        "ceiling": cap / K,
        "r10": got / n_rel,
        "trunc_r10": got / cap,
        "trunc_r20": got20 / cap20,
        "map10": (precision_at * hit).sum(axis=1) / cap,
        "mrr": np.divide(1.0, first, out=np.zeros(len(got)), where=first > 0),
        "ndcg10": (hit * _DISCOUNT[:K]).sum(axis=1) / _IDEAL[cap],
        "ndcg20": (hit20 * _DISCOUNT[:width]).sum(axis=1) / _IDEAL[cap20],
        "hr10": (got > 0).astype(float),
    }
    if gain is not None:
        gain = gain[keep].astype(np.float64)
        g = np.take_along_axis(gain, top[:, :K], axis=1)
        k = min(K, gain.shape[1])
        largest = (np.partition(gain, gain.shape[1] - k, axis=1)[:, -k:]
                   if k < gain.shape[1] else gain)
        best = -np.sort(-largest, axis=1)[:, :k]
        ideal = (best * _DISCOUNT[:k]).sum(axis=1)
        out["gndcg10"] = np.divide((g * _DISCOUNT[:K]).sum(axis=1), ideal,
                                   out=np.zeros(len(got)), where=ideal > 0)
    return out


def loo_rank(scores: np.ndarray, target: np.ndarray, exclude: np.ndarray) -> np.ndarray:
    """0-based rank of each reader's target book among their candidates.

    ``scores``: (n, works), with the reader's training books already at
    -inf. ``exclude``: (n, works) bool, books that are not candidates
    (their other held-out books). Ties are counted in the target's
    favour. Readers whose target is -1 get -1.
    """
    rows = np.arange(len(target))
    ok = target >= 0
    st = np.where(ok, scores[rows, np.maximum(target, 0)], np.inf)
    ahead = (scores > st[:, None]) & ~exclude
    return np.where(ok, ahead.sum(axis=1), -1)


def reader_genres(train_rows: list[np.ndarray], genre: np.ndarray,
                  n_genres: int) -> list[np.ndarray]:
    """Each reader's own genres: those making up GENRE_SHARE or more of
    the books they rated in training, and always the most frequent."""
    out = []
    for books in train_rows:
        g = genre[books]
        g = g[g >= 0]
        if not len(g):
            out.append(np.zeros(0, dtype=np.int32))
            continue
        counts = np.bincount(g, minlength=n_genres)
        own = np.flatnonzero(counts >= GENRE_SHARE * len(g))
        if not len(own):
            own = np.array([counts.argmax()])
        out.append(own.astype(np.int32))
    return out


def genre_match(top10: np.ndarray, own: list[np.ndarray], genre: np.ndarray,
                share: np.ndarray) -> tuple[float, float, int]:
    """(share of the top 10 in the reader's genres, what a random list
    gets, readers counted). ``share`` is each genre's share of the
    catalogue's books with a known genre."""
    matched, expected, n = [], [], 0
    for row, mine in zip(top10, own):
        if not len(mine):
            continue
        matched.append(np.isin(genre[row], mine).mean())
        expected.append(share[mine].sum())
        n += 1
    if not n:
        return float("nan"), float("nan"), 0
    return float(np.mean(matched)), float(np.mean(expected)), n


def beyond(top10: np.ndarray, popularity: np.ndarray, n_readers: int,
           genre: np.ndarray, unit: np.ndarray | None) -> dict[str, float]:
    """Beyond accuracy, over every scored reader's top 10."""
    n_works = len(popularity)
    head = np.zeros(n_works, dtype=bool)
    head[np.argsort(-popularity, kind="stable")[:max(1, int(HEAD_SHARE * n_works))]] = True
    flat = top10.ravel()
    p = np.maximum(popularity[flat], 1) / max(n_readers, 1)
    shown = np.sort(np.bincount(flat, minlength=n_works).astype(np.float64))
    gini = (float(2.0 * (np.arange(1, n_works + 1) * shown).sum() / (n_works * shown.sum())
                  - (n_works + 1) / n_works) if shown.sum() else float("nan"))
    out = {
        "gini": gini,
        "coverage": len(np.unique(flat)) / n_works,
        "outside_head": float((~head[flat]).mean()),
        "mean_ratings": float(popularity[flat].mean()),
        "novelty": float((-np.log2(p)).mean()),
        "genres_per_list": float(np.mean([len(np.unique(g[g >= 0]))
                                          for g in genre[top10]])),
    }
    if unit is not None and unit.shape[1]:
        v = unit[top10]                                  # (n, K, d)
        sims = v @ v.transpose(0, 2, 1)                  # (n, K, K)
        k = top10.shape[1]
        off = (sims.sum(axis=(1, 2)) - np.trace(sims, axis1=1, axis2=2)) / (k * (k - 1))
        out["diversity"] = float((1.0 - off).mean())
    return out


def _unit_rows(x: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(x, axis=1, keepdims=True)
    return np.divide(x, norm, out=np.zeros_like(x), where=norm > 0)


def _top(scores: np.ndarray, deep: int) -> np.ndarray:
    part = np.argpartition(-scores, deep - 1, axis=1)[:, :deep]
    inner = np.argsort(-np.take_along_axis(scores, part, axis=1), axis=1, kind="stable")
    return np.take_along_axis(part, inner, axis=1)


# -- loading ----------------------------------------------------------------

def _works_table(conn, works: np.ndarray) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _revised_works (work_id bigint PRIMARY KEY)")
    conn.execute("TRUNCATE _revised_works")
    with conn.cursor() as cur:
        with cur.copy("COPY _revised_works (work_id) FROM STDIN") as cp:
            for wid in works:
                cp.write_row((int(wid),))


def load_genres(conn, works: np.ndarray) -> tuple[np.ndarray, list[str]]:
    """Each work's genre: its copies' collection (Koha's items.ccode),
    -1 where none is recorded."""
    _works_table(conn, works)
    rows = conn.execute(
        "SELECT i.work_id, min(i.collection) FROM items i "
        "JOIN _revised_works s ON s.work_id = i.work_id "
        "WHERE i.collection IS NOT NULL AND i.collection <> '' "
        "GROUP BY i.work_id").fetchall()
    names = sorted({r[1] for r in rows})
    code = {n: k for k, n in enumerate(names)}
    where = {int(w): n for n, w in enumerate(works)}
    genre = np.full(len(works), -1, dtype=np.int32)
    for work_id, name in rows:
        genre[where[int(work_id)]] = code[name]
    return genre, names


# -- the run ------------------------------------------------------------------

@dataclass
class Method:
    name: str
    heldout_liked: dict = field(default_factory=dict)
    heldout_any: dict = field(default_factory=dict)
    loo: dict = field(default_factory=dict)
    head_tail: dict = field(default_factory=dict)
    genre: dict = field(default_factory=dict)
    beyond: dict = field(default_factory=dict)


#: Per-reader values kept for the paired comparisons (not written out).
PAIRED_METRICS = ("ndcg10", "trunc_r10")


def _summary(cols: dict[str, list]) -> dict:
    if not cols or not cols.get("p10"):
        return {"readers": 0}
    c = {k: np.concatenate(v) for k, v in cols.items()}
    n = len(c["p10"])
    out = {"readers": n}
    for k, v in c.items():
        out[k] = float(v.mean())
    out["p10_se"] = float(c["p10"].std(ddof=1) / np.sqrt(n)) if n > 1 else 0.0
    for k in PAIRED_METRICS:
        out[f"{k}_ci95"] = (float(1.96 * c[k].std(ddof=1) / np.sqrt(n)) if n > 1 else 0.0)
    return out


def score_method(name, score_rows, readers, seen, liked, anyheld, target,
                 chunk, head: np.ndarray | None = None) -> tuple[Method, np.ndarray]:
    """Rank once per reader; every held-out score and the leave-one-out
    rank come from that one ranking. Returns the method and the top 10s.

    ``liked`` may hold graded gains (``GAIN``) rather than ones; any
    value above 0 is relevant. ``head``: (works,) bool, the most-rated
    books, for Recall@10 on the head and the tail separately. The
    per-reader main scores are kept on the method as ``per_reader``.
    """
    liked_cols: dict[str, list] = {}
    any_cols: dict[str, list] = {}
    split_cols: dict[str, list] = {"head": [], "tail": []}
    ranks, top10s = [], []
    for at in range(0, len(readers), chunk):
        who = readers[at:at + chunk]
        scores = np.array(score_rows(who), dtype=np.float32)
        scores[seen[who].toarray() > 0] = -np.inf
        top = _top(scores, min(DEEP, scores.shape[1]))
        top10s.append(top[:, :K])
        gain = liked[who].toarray().astype(np.float32)
        rel = gain > 0
        for k, v in heldout(top, rel, gain).items():
            liked_cols.setdefault(k, []).append(v)
        for k, v in heldout(top, anyheld[who].toarray() > 0).items():
            any_cols.setdefault(k, []).append(v)
        if head is not None:
            split_cols["head"].append(heldout(top, rel & head[None, :])["trunc_r10"])
            split_cols["tail"].append(heldout(top, rel & ~head[None, :])["trunc_r10"])
        exclude = anyheld[who].toarray() > 0
        t = target[who]
        exclude[np.arange(len(who))[t >= 0], t[t >= 0]] = False
        ranks.append(loo_rank(scores, t, exclude))
    rank = np.concatenate(ranks)
    rank = rank[rank >= 0]
    loo = {"readers": int(len(rank))}
    if len(rank):
        loo.update(hr10=float((rank < K).mean()),
                   ndcg10=float(np.where(rank < K, 1.0 / np.log2(rank + 2), 0.0).mean()),
                   mrr=float((1.0 / (rank + 1)).mean()),
                   median_rank=float(np.median(rank) + 1))
    m = Method(name, _summary(liked_cols), _summary(any_cols), loo)
    if head is not None:
        for part, v in split_cols.items():
            v = np.concatenate(v)
            m.head_tail[part] = {"readers": int(len(v)),
                                 "r10": float(v.mean()) if len(v) else float("nan")}
    m.per_reader = {k: np.concatenate(liked_cols[k]) for k in PAIRED_METRICS
                    if liked_cols.get(k)}
    return m, np.concatenate(top10s)


#: The API's weight on meaning for similar books (bookrs/api/queries.py,
#: BOOKRS_WEIGHT_CONTENT), and lighter ones to compare it with.
SIMILAR_WEIGHTS = (0.7, 0.5, 0.3)


def similar_books(sample, unit_vectors, unit_factors, genre, chunk=256,
                  weights=SIMILAR_WEIGHTS) -> dict[str, dict]:
    """Genre agreement of the ten most similar books: by meaning, by ALS,
    and by the API's way, the 50 closest by meaning reordered by
    ``w * meaning + (1 - w) * ALS`` for each weight on meaning."""
    known = genre >= 0
    share = np.bincount(genre[known]).astype(float) / max(known.sum(), 1)
    blends = {w: f"blend {w:g} meaning + {1 - w:g} ALS" + (" (the API's)" if w == 0.7 else "")
              for w in weights}
    agree = {name: [] for name in ["meaning", "ALS", *blends.values()]}
    for at in range(0, len(sample), chunk):
        q = sample[at:at + chunk]
        rows = np.arange(len(q))
        cs = unit_vectors[q] @ unit_vectors.T
        fs = unit_factors[q] @ unit_factors.T
        cs[rows, q] = -np.inf
        fs[rows, q] = -np.inf
        pool = _top(cs, min(DEEP, cs.shape[1]))
        pc, pf = np.take_along_axis(cs, pool, axis=1), np.take_along_axis(fs, pool, axis=1)
        lists = {"meaning": pool[:, :K], "ALS": _top(fs, K)}
        for w, name in blends.items():
            order = np.argsort(-(w * pc + (1 - w) * pf), axis=1, kind="stable")[:, :K]
            lists[name] = np.take_along_axis(pool, order, axis=1)
        for name, top in lists.items():
            agree[name].append((genre[top] == genre[q][:, None]).mean(axis=1))
    random = float(share[genre[sample]].mean())
    return {name: {"books": int(len(sample)), "agreement10": float(np.concatenate(v).mean()),
                   "random": random} for name, v in agree.items()}


# -- printing -----------------------------------------------------------------

def _f(x, w=8, p=4):
    return f"{x:>{w}.{p}f}" if isinstance(x, float) and np.isfinite(x) else f"{'-':>{w}}"


def _signed(x, w=11, p=4):
    return f"{x:>+{w}.{p}f}" if isinstance(x, float) and np.isfinite(x) else f"{'-':>{w}}"


def _p(x, w=10):
    if not (isinstance(x, float) and np.isfinite(x)):
        return f"{'-':>{w}}"
    return f"{'<0.0001':>{w}}" if x < 1e-4 else f"{x:>{w}.4f}"


METRIC_NAMES = {"ndcg10": "NDCG@10", "trunc_r10": "Recall@10"}


def report(header: list[str], methods: list[Method], similar: dict | None,
           genre_names: list[str], comparisons: list[dict] | None = None,
           tuning: dict | None = None, skipped: str | None = None) -> str:
    out = header + [""]
    out += ["1. Main score: held-out books the reader liked (4 or 5 stars), every list "
            "ranked against every book the reader has not rated",
            f"{'':30}{'readers':>9}{'NDCG@10':>9}{'±95%':>8}{'Recall@10':>11}{'±95%':>8}"
            f"{'NDCG@20':>9}{'Recall@20':>11}{'graded NDCG@10':>16}"]
    for m in methods:
        s = m.heldout_liked
        if s.get("readers"):
            out.append(f"  {m.name:28}{s['readers']:>9,}{_f(s['ndcg10'], 9)}"
                       f"{_f(s['ndcg10_ci95'])}{_f(s['trunc_r10'], 11)}{_f(s['trunc_r10_ci95'])}"
                       f"{_f(s['ndcg20'], 9)}{_f(s['trunc_r20'], 11)}"
                       f"{_f(s.get('gndcg10', float('nan')), 16)}")
    if skipped:
        out.append(f"  ({skipped})")
    if comparisons:
        out += ["",
                f"  Each model against ALS, reader by reader ({len(comparisons)} comparisons; "
                "paired t-test, p adjusted by Benjamini-Hochberg;",
                "  d = mean difference / its standard deviation; better/same/worse = share of "
                "readers whose list scores higher, equal, lower than ALS's)",
                f"  {'':28}{'':10}{'difference':>11}{'95% CI':>10}{'p (adj.)':>10}{'d':>7}"
                f"{'better':>8}{'same':>7}{'worse':>7}"]
        for c in comparisons:
            out.append(f"  {c['model']:28}{METRIC_NAMES[c['metric']]:10}"
                       f"{_signed(c['difference'])}{'±' + format(c['ci95'], '.4f'):>10}"
                       f"{_p(c['p_adjusted'])}{c['d']:>+7.2f}{c['better']:>8.1%}"
                       f"{c['same']:>7.1%}{c['worse']:>7.1%}")
    out.append("")

    for title, attr in (
            ("2. Supporting measures on the same lists, liked books", "heldout_liked"),
            ("   Any held-out rating counts (the thesis's definition, for comparison)",
             "heldout_any")):
        out += [title,
                f"{'':30}{'readers':>9}{'P@10':>8}{'±':>8}{'ceiling':>9}{'R@10':>8}"
                f"{'Recall@10':>10}{'MAP@10':>8}{'MRR':>8}{'NDCG@10':>8}{'HR@10':>8}"]
        for m in methods:
            s = getattr(m, attr)
            if not s.get("readers"):
                continue
            out.append(f"  {m.name:28}{s['readers']:>9,}{_f(s['p10'])}{_f(s['p10_se'])}"
                       f"{_f(s['ceiling'], 9)}{_f(s['r10'])}{_f(s['trunc_r10'], 10)}"
                       f"{_f(s['map10'])}{_f(s['mrr'])}{_f(s['ndcg10'])}{_f(s['hr10'])}")
        out.append("")

    out += ["3. Leave one out: one liked held-out book per reader, against every book "
            "they have not rated",
            f"{'':30}{'readers':>9}{'HR@10':>8}{'NDCG@10':>8}{'MRR':>8}{'median rank':>12}"]
    for m in methods:
        s = m.loo
        if s.get("readers"):
            out.append(f"  {m.name:28}{s['readers']:>9,}{_f(s['hr10'])}{_f(s['ndcg10'])}"
                       f"{_f(s['mrr'])}{s['median_rank']:>12,.0f}")
    out.append("")

    out += [f"4. Popular and less-known books: Recall@10 on liked held-out books in the "
            f"most-rated {HEAD_SHARE:.0%} of the catalogue (head) and the rest (tail)",
            f"{'':30}{'head readers':>13}{'head':>8}{'tail readers':>13}{'tail':>8}"]
    for m in methods:
        h, t = m.head_tail.get("head"), m.head_tail.get("tail")
        if h and t:
            out.append(f"  {m.name:28}{h['readers']:>13,}{_f(h['r10'])}"
                       f"{t['readers']:>13,}{_f(t['r10'])}")
    out.append("")

    if genre_names:
        out += [f"5. Genre match: share of the top 10 in the reader's own genres "
                f"({len(genre_names)} genres)",
                f"{'':30}{'readers':>9}{'match':>8}{'random':>8}{'lift':>8}"]
        for m in methods:
            g = m.genre
            if g.get("readers"):
                out.append(f"  {m.name:28}{g['readers']:>9,}{_f(g['match'])}"
                           f"{_f(g['random'])}{_f(g['match'] / g['random'], 8, 2)}")
        out.append("")
    else:
        out += ["5. Genre match: skipped, no genre recorded for these books (Koha's "
                "items.ccode, read by a full catalogue read)", ""]

    out += ["6. Beyond accuracy (each reader's top 10)",
            f"{'':30}{'coverage':>9}{'outside head':>13}{'Gini':>7}{'mean ratings':>13}"
            f"{'novelty':>9}{'diversity':>10}{'genres/list':>12}"]
    for m in methods:
        b = m.beyond
        if b:
            out.append(f"  {m.name:28}{_f(b['coverage'], 9)}{_f(b['outside_head'], 13)}"
                       f"{_f(b['gini'], 7, 3)}{b['mean_ratings']:>13,.0f}"
                       f"{_f(b['novelty'], 9, 2)}{_f(b.get('diversity', float('nan')), 10)}"
                       f"{_f(b['genres_per_list'], 12, 2)}")
    out.append("")

    if similar:
        books = next(iter(similar.values()))["books"]
        out += [f"7. Similar books: share of the 10 most similar sharing the book's genre "
                f"({books:,} books)",
                f"{'':44}{'agreement':>10}{'random':>8}{'lift':>8}"]
        for name, s in similar.items():
            out.append(f"  {name:42}{_f(s['agreement10'], 10)}{_f(s['random'])}"
                       f"{_f(s['agreement10'] / s['random'], 8, 2)}")
        out.append("")

    if tuning:
        out += ["8. Baseline tuning: NDCG@10 on liked books in a validation split of the "
                "training ratings (the test ratings play no part)"]
        for name, t in tuning.items():
            tried = "  ".join(f"{v:g}: {sc:.4f}" for v, sc in t["tried"])
            edge = " (still the largest tried)" if t.get("at_edge") else ""
            out.append(f"  {name:12}{t['param']} chosen {t['chosen']:g}{edge}.   {tried}")
        out.append("  ALS keeps the thesis's settings, validated the same way by "
                   "bookrs.evaluation.tuning.")
        out.append("")

    out += [
        "Reading it:",
        "  Recall@K  per reader: hits / min(K, the reader's liked held-out books). 1.0 is the",
        "            best list that reader could get; the mean is each reader's share of their",
        "            own best, averaged.",
        "  NDCG@K    per reader, against that reader's ideal list. graded: 5 stars count 3, 4",
        "            stars count 1 (gain 2^g - 1).",
        "  ceiling   the best P@10 any model could reach: a reader with 2 held-out books cannot",
        "            pass 0.2.",
        "  random    what a list drawn at random from the catalogue would get.",
        "  head      the most-rated fifth of the catalogue; 'outside head' is the share of",
        "            recommendations from the rest.",
        "  Gini      how unequally recommendations are spread over the catalogue.",
        "  novelty   mean -log2(share of readers who rated the book): higher is less obvious.",
        "  diversity mean 1 - cosine similarity of the texts of two books in one list.",
    ]
    return "\n".join(out)


def compare(methods: list[Method], reference: str = "ALS") -> list[dict]:
    """Every other model against the reference, reader by reader."""
    ref = next((m for m in methods if m.name == reference), None)
    if ref is None:
        return []
    rows = []
    for m in methods:
        if m is ref:
            continue
        for k in PAIRED_METRICS:
            a, b = m.per_reader.get(k), ref.per_reader.get(k)
            if a is None or b is None or len(a) != len(b):
                continue
            rows.append({"model": m.name, "metric": k, **paired(a, b)})
    for row, adj in zip(rows, benjamini_hochberg([r["p"] for r in rows])):
        row["p_adjusted"] = adj
    return rows


def _baselines(data, tr, n_readers, n_works, readers, seed, rng, chunk):
    """Tune each baseline on a validation split of the training ratings
    and return {name: (chosen value, item-to-item matrix)} and the tuning
    record. Skipped (with the reason) when the catalogue is too large."""
    if n_works > baselines.MAX_BOOKS:
        return {}, {}, (f"item-KNN and EASE^R not run: they need a {n_works:,} x "
                        f"{n_works:,} matrix; they are run on up to "
                        f"{baselines.MAX_BOOKS:,} books")
    shape = (n_readers, n_works)
    u, i, r = data.u[tr], data.i[tr], data.r[tr]
    vheld = split(u, n_readers, 0.2, seed + 1)
    val_train = csr_matrix((np.ones((~vheld).sum(), dtype=np.float32),
                            (u[~vheld], i[~vheld])), shape=shape)
    vl = vheld & (r >= 4)
    val_liked = csr_matrix((np.ones(vl.sum(), dtype=np.int8), (u[vl], i[vl])), shape=shape)
    who_val = (readers if len(readers) <= VALIDATION_READERS
               else np.sort(rng.choice(readers, size=VALIDATION_READERS, replace=False)))

    def val_score(M):
        vals = []
        for at in range(0, len(who_val), chunk):
            who = who_val[at:at + chunk]
            x = val_train[who]
            s = np.asarray(x @ M, dtype=np.float32)
            s[x.toarray() > 0] = -np.inf
            top = _top(s, min(K, s.shape[1]))
            vals.append(heldout(top, val_liked[who].toarray() > 0)["ndcg10"])
        v = np.concatenate(vals)
        return v.mean() if len(v) else 0.0

    train_binary = csr_matrix((np.ones(tr.sum(), dtype=np.float32), (u, i)), shape=shape)
    train_binary.data[:] = 1.0
    built, record = {}, {}
    for name, (_, _, param) in baselines.BUILDERS.items():
        t = time.monotonic()
        chosen, tried, edge = baselines.tune(name, val_train, val_score)
        built[name] = (chosen, baselines.build(name, train_binary, chosen))
        record[name] = {"param": param, "chosen": chosen, "tried": tried, "at_edge": edge}
        log.info("%s tuned (%s %g) in %.0fs", name, param, chosen, time.monotonic() - t)
    return built, record, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bookrs.evaluation.revised", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--slice", default=None, metavar="KOHA_BIBLIOS_TSV",
                    help="Only the fixture slice's books (koha_biblios.tsv).")
    ap.add_argument("--readers", type=int, default=20_000,
                    help="Readers scored, drawn at random with the seed (0: all).")
    ap.add_argument("--similar-books", type=int, default=2_000,
                    help="Books sampled for the similar-books check (0: skip).")
    ap.add_argument("--no-baselines", action="store_true",
                    help="Skip item-KNN and EASE^R.")
    ap.add_argument("--factors", type=int, default=128)
    ap.add_argument("--regularization", type=float, default=0.1)
    ap.add_argument("--iterations", type=int, default=10)
    ap.add_argument("--confidence", choices=sorted(CONFIDENCE), default="1+2r+3d")
    ap.add_argument("--alpha", type=float, default=0.1,
                    help="The hybrid's content weight (thesis: 0.1).")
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
        vectors, n_vectors, _ = load_embeddings(conn, a.source_id, data.works)
        genre, genre_names = load_genres(conn, data.works)
    n_readers, n_works = len(data.patrons), len(data.works)
    log.info("%d ratings, %d readers, %d books, %d with a vector, %d with a genre; "
             "loaded in %.0fs", data.n, n_readers, n_works, n_vectors,
             int((genre >= 0).sum()), time.monotonic() - t0)

    held = split(data.u, n_readers, 0.2, a.seed)
    tr = ~held
    shape = (n_readers, n_works)
    conf = CONFIDENCE[a.confidence](data.r[tr].astype(np.float32),
                                    data.d[tr].astype(np.float32))
    train = csr_matrix((conf.astype(np.float32), (data.u[tr], data.i[tr])), shape=shape)
    anyheld = csr_matrix((np.ones(held.sum(), dtype=np.int8),
                          (data.u[held], data.i[held])), shape=shape)
    liked_mask = held & (data.r >= 4)
    gains = np.where(data.r[liked_mask] >= 5, GAIN[5], GAIN[4]).astype(np.int8)
    liked = csr_matrix((gains, (data.u[liked_mask], data.i[liked_mask])), shape=shape)

    t1 = time.monotonic()
    readers_f, works_f = fit(train, a.factors, a.regularization, a.iterations, a.seed)
    log.info("ALS fitted in %.0fs", time.monotonic() - t1)

    rng = np.random.default_rng(a.seed)
    readers = (np.arange(n_readers) if not a.readers or a.readers >= n_readers
               else np.sort(rng.choice(n_readers, size=a.readers, replace=False)))
    # One liked held-out book per reader for leave-one-out, drawn with the seed.
    target = np.full(n_readers, -1, dtype=np.int64)
    lu, li = data.u[liked_mask], data.i[liked_mask]
    pick = np.lexsort((rng.random(len(lu)), lu))
    first = np.ones(len(pick), dtype=bool)
    first[1:] = lu[pick][1:] != lu[pick][:-1]
    target[lu[pick][first]] = li[pick][first]

    seen = (train > 0).astype(np.int8).tocsr()
    popularity = np.asarray(seen.sum(axis=0)).ravel().astype(np.float32)
    head = np.zeros(n_works, dtype=bool)
    head[np.argsort(-popularity, kind="stable")[:max(1, int(HEAD_SHARE * n_works))]] = True
    train_binary = seen.astype(np.float32)
    n_train = np.asarray(train_binary.sum(axis=1)).ravel()
    chunk = int(max(16, min(4096, 50_000_000 // max(n_works, 1))))

    built, tuning, skipped = ({}, {}, "item-KNN and EASE^R skipped (--no-baselines)") \
        if a.no_baselines else _baselines(data, tr, n_readers, n_works, readers,
                                          a.seed, rng, chunk)

    methods_rows = [("most-rated books", lambda who: np.tile(popularity, (len(who), 1)))]
    if n_vectors:
        methods_rows.append(("content (SBERT profile)",
                             lambda who: content_scores(train_binary, n_train, vectors, who)))
    for name, (value, M) in built.items():
        param = tuning[name]["param"]
        methods_rows.append((f"{name}, {param} {value:g}",
                             lambda who, M=M: np.asarray(train_binary[who] @ M)))
    methods_rows.append(("ALS", lambda who: readers_f[who] @ works_f.T))
    if n_vectors:
        methods_rows.append((f"hybrid, alpha {a.alpha:g}",
                             lambda who: blend(a.alpha,
                                               content_scores(train_binary, n_train, vectors, who),
                                               readers_f[who] @ works_f.T)))

    known = genre >= 0
    share = (np.bincount(genre[known], minlength=len(genre_names)).astype(float)
             / max(known.sum(), 1))
    own = (reader_genres([seen[r].indices for r in readers], genre, len(genre_names))
           if genre_names else [])
    unit_vectors = _unit_rows(vectors) if n_vectors else None

    methods = []
    for name, rows in methods_rows:
        t = time.monotonic()
        m, top10 = score_method(name, rows, readers, seen, liked, anyheld, target, chunk,
                                head=head)
        if genre_names:
            match, expected, n = genre_match(top10, own, genre, share)
            m.genre = {"readers": n, "match": match, "random": expected}
        m.beyond = beyond(top10, popularity, n_readers, genre, unit_vectors)
        methods.append(m)
        log.info("%s scored in %.0fs", name, time.monotonic() - t)
    comparisons = compare(methods)

    similar = None
    if a.similar_books and n_vectors and genre_names:
        usable = np.flatnonzero(known & (np.abs(vectors).sum(axis=1) > 0))
        sample = np.sort(rng.choice(usable, size=min(a.similar_books, len(usable)),
                                    replace=False))
        similar = similar_books(sample, unit_vectors, _unit_rows(works_f), genre)

    scope = "the thesis's 2,000-book slice" if a.slice else "everything the library holds"
    header = [
        f"Revised evaluation. Source {a.source_id}, {scope}: {data.n:,} ratings, "
        f"{n_readers:,} readers, {n_works:,} books with ratings.",
        f"{len(readers):,} readers scored (seed {a.seed}); 80/20 split per reader. ALS "
        f"k={a.factors}, lambda={a.regularization:g}, {a.iterations} iterations, "
        f"c = {a.confidence}. Content vectors for {n_vectors:,} books; a genre for "
        f"{int(known.sum()):,}.",
    ]
    print(report(header, methods, similar, genre_names, comparisons, tuning, skipped),
          flush=True)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"source_id": a.source_id, "slice": bool(a.slice),
                       "ratings": data.n, "readers": n_readers, "books": n_works,
                       "scored_readers": len(readers), "seed": a.seed,
                       "methods": [asdict(m) for m in methods],
                       "comparisons": comparisons, "tuning": tuning,
                       "baselines_skipped": skipped, "similar": similar},
                      fh, indent=2, default=float)
    return 0


if __name__ == "__main__":
    sys.exit(main())
