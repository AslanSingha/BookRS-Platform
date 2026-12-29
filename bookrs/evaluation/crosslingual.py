"""Does the text model find a book across languages?

The platform's text model (``paraphrase-multilingual-MiniLM-L12-v2``) is
meant to place a book and its translation close together, whatever their
languages. This tests it on books whose translations are known: the
entity-resolution answer key (``tools/openlibrary_answer_key.py``) links
each Open Library edition to its work, so two records of one work in two
languages are a translation, and an Open Library edition sharing a work
with a UCSD record is a new edition of that UCSD book.

For each such pair, one record's description vector is the query and the
other is the target: where does the target rank among **every record in
the library** (889,501, by cosine)? Other records of the same book are
left out of the ranking, so a pair is not marked down because a third
edition came first. Both directions of a pair are scored.

Reported for three kinds, the same as the entity score's:

* *same-language editions*: the reference -- how well the model finds a
  book in its own language;
* *translations*: two Open Library records of one work, two languages;
* *to the UCSD original*: a non-English Open Library edition finding the
  UCSD record of the same work (UCSD records are mostly English).

and, for translations, by the query's language. A random order would
place a target at rank ~445,000, and in the top 10 one time in 89,000.

    docker compose run --rm -T -v "$PWD/data/openlibrary:/data:ro" recommend \\
        python -m bookrs.evaluation.crosslingual --source-id 54 --key /data/answer_key.csv
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import time
from collections import defaultdict

import numpy as np

from bookrs.evaluation.entity import positive_pairs, read_key

log = logging.getLogger("bookrs.evaluation")

#: Queries ranked at once: (CHUNK, catalogue) scores held in memory.
CHUNK = 128

#: MARC language codes seen in the Open Library selection, for the report.
LANGUAGES = {
    "eng": "English", "fre": "French", "ger": "German", "spa": "Spanish", "ita": "Italian",
    "por": "Portuguese", "dut": "Dutch", "rus": "Russian", "pol": "Polish", "cze": "Czech",
    "slo": "Slovak", "hun": "Hungarian", "rum": "Romanian", "bul": "Bulgarian", "gre": "Greek",
    "tur": "Turkish", "ara": "Arabic", "per": "Persian", "heb": "Hebrew", "hin": "Hindi",
    "urd": "Urdu", "ben": "Bengali", "mar": "Marathi", "guj": "Gujarati", "tha": "Thai",
    "vie": "Vietnamese", "ind": "Indonesian", "may": "Malay", "chi": "Chinese",
    "jpn": "Japanese", "kor": "Korean", "swe": "Swedish", "nor": "Norwegian", "dan": "Danish",
    "fin": "Finnish", "nob": "Norwegian", "est": "Estonian", "lav": "Latvian", "lit": "Lithuanian",
    "ukr": "Ukrainian", "hrv": "Croatian", "srp": "Serbian", "slv": "Slovenian",
    "mac": "Macedonian", "alb": "Albanian", "cat": "Catalan", "glg": "Galician",
    "arm": "Armenian", "geo": "Georgian", "mon": "Mongolian", "bur": "Burmese", "kur": "Kurdish",
}

KINDS = {"editions": "same-language editions", "translations": "translations",
         "ucsd-other": "to the UCSD original"}


def rank_targets(vectors: np.ndarray, queries: np.ndarray, targets: np.ndarray,
                 excluded: list[np.ndarray], chunk: int = CHUNK) -> np.ndarray:
    """1-based rank of each target among all rows for its query, by cosine
    (``vectors`` unit length). ``excluded[k]``: rows not ranked for query
    k (the query itself, the book's other records); the target is never
    among them."""
    ranks = np.empty(len(queries), dtype=np.int64)
    for at in range(0, len(queries), chunk):
        q = queries[at:at + chunk]
        scores = vectors[q] @ vectors.T
        for j, k in enumerate(range(at, at + len(q))):
            row = scores[j]
            row[excluded[k]] = -np.inf
            ranks[k] = int((row > row[targets[k]]).sum()) + 1
    return ranks


def summary(ranks: np.ndarray) -> dict:
    if not len(ranks):
        return {"queries": 0}
    return {"queries": int(len(ranks)),
            "top1": float((ranks == 1).mean()),
            "top10": float((ranks <= 10).mean()),
            "top100": float((ranks <= 100).mean()),
            "mrr": float((1.0 / ranks).mean()),
            "median_rank": float(np.median(ranks))}


def load_all_vectors(conn, source_id: int) -> tuple[np.ndarray, np.ndarray, str]:
    """(work ids, unit vectors in that order, model) for every record of
    the library that has a vector."""
    from bookrs.evaluation.thesis import load_embeddings

    works = np.array([r[0] for r in conn.execute(
        "SELECT w.id FROM works w JOIN embeddings e ON e.work_id = w.id "
        "WHERE w.source_id = %s AND w.deleted_at IS NULL ORDER BY w.id",
        (source_id,)).fetchall()], dtype=np.int64)
    vectors, _, model = load_embeddings(conn, source_id, works)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    vectors = (vectors / np.maximum(norms, 1e-9)).astype(np.float32)
    return works, vectors, model


def run(conn, source_id: int, key_rows: list[dict]) -> dict:
    book, side, lang = read_key(key_rows)
    rec_to_id = {int(k): v for k, v in conn.execute(
        "SELECT source_record_id, id FROM works WHERE source_id = %s AND deleted_at IS NULL "
        "AND source_record_id = ANY(%s)", (source_id, [str(r) for r in book])).fetchall()}
    t0 = time.monotonic()
    works, vectors, model = load_all_vectors(conn, source_id)
    row_of = {int(w): n for n, w in enumerate(works)}
    log.info("%d records with a vector loaded in %.0fs", len(works), time.monotonic() - t0)

    # Each book's rows, so a pair is not marked down by a third edition.
    rows_of_book: dict[str, list[int]] = defaultdict(list)
    for rec, b in book.items():
        wid = rec_to_id.get(rec)
        if wid is not None and wid in row_of:
            rows_of_book[b].append(row_of[wid])

    queries, targets, excluded, kinds, qlang = [], [], [], [], []
    for p in positive_pairs(book, side, lang):
        if p.kind not in KINDS:
            continue
        ra, rb = rec_to_id.get(p.a), rec_to_id.get(p.b)
        if ra not in row_of or rb not in row_of:
            continue
        same = np.array(rows_of_book[book[p.a]], dtype=np.int64)
        for q_rec, t_rec, q, t in ((p.a, p.b, ra, rb), (p.b, p.a, rb, ra)):
            # To the UCSD original: from the Open Library edition only.
            if p.kind == "ucsd-other" and side[q_rec] != "ol":
                continue
            queries.append(row_of[q])
            targets.append(row_of[t])
            excluded.append(same[same != row_of[t]])
            kinds.append(p.kind)
            qlang.append(lang.get(q_rec, ""))
    queries, targets = np.array(queries, dtype=np.int64), np.array(targets, dtype=np.int64)
    log.info("%d queries; ranking against %d records", len(queries), len(works))
    t0 = time.monotonic()
    ranks = rank_targets(vectors, queries, targets, excluded)
    log.info("ranked in %.0fs", time.monotonic() - t0)

    kinds, qlang = np.array(kinds), np.array(qlang)
    by_kind = {k: summary(ranks[kinds == k]) for k in KINDS}
    tr = kinds == "translations"
    by_lang = {}
    for code in sorted(set(qlang[tr])):
        s = summary(ranks[tr & (qlang == code)])
        by_lang[code] = s
    return {"records": int(len(works)), "model": model, "kinds": by_kind, "languages": by_lang}


def report(r: dict, min_queries: int = 20) -> str:
    lines = [f"Across languages. Model: {r['model']}. Every target ranked among "
             f"{r['records']:,} records (random: top 10 one time in {r['records'] // 10:,}).", "",
             f"{'':28}{'queries':>9}{'top 1':>8}{'top 10':>8}{'top 100':>9}{'MRR':>8}{'median rank':>13}"]
    for k, name in KINDS.items():
        s = r["kinds"][k]
        if not s["queries"]:
            lines.append(f"  {name:26}{0:>9}")
            continue
        lines.append(f"  {name:26}{s['queries']:>9,}{s['top1']:>8.3f}{s['top10']:>8.3f}"
                     f"{s['top100']:>9.3f}{s['mrr']:>8.3f}{s['median_rank']:>13,.0f}")
    lines += ["", f"Translations by the query's language ({min_queries}+ queries; "
                  f"the rest together):",
              f"{'':28}{'queries':>9}{'top 1':>8}{'top 10':>8}{'top 100':>9}{'median rank':>13}"]
    rest = []
    for code, s in sorted(r["languages"].items(), key=lambda kv: -kv[1]["queries"]):
        if s["queries"] >= min_queries:
            name = LANGUAGES.get(code, code)
            lines.append(f"  {name:26}{s['queries']:>9,}{s['top1']:>8.3f}{s['top10']:>8.3f}"
                         f"{s['top100']:>9.3f}{s['median_rank']:>13,.0f}")
        else:
            rest.append(code)
    if rest:
        lines.append(f"  ({len(rest)} more languages with fewer queries: {', '.join(rest)})")
    lines += ["", "Other records of the same book are left out of each ranking: a pair is not "
                  "marked down because a third edition came first."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bookrs.evaluation.crosslingual", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--key", required=True, help="answer_key.csv (tools/openlibrary_answer_key.py)")
    ap.add_argument("--json", default=None, help="Also write every number here.")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    import json

    import psycopg

    with open(a.key, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        r = run(conn, a.source_id, rows)
    print(report(r))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(r, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
