"""Entity resolution, scored: does the platform group a book's editions?

The platform never merges records (a library keeps every edition); it
groups them when it shows a list, by the rules in bookrs/api/main.py
(``_how_same``: the same first author and title, the same series number,
or texts at least SAME_WORK_COSINE alike). This scores those decisions
against an answer key the platform never sees: the Open Library books
added to the test library (tools/openlibrary_select.py), each with its
Open Library work, and the UCSD books whose ISBN is an edition of one of
those works (tools/openlibrary_answer_key.py writes the key, by Koha
record number).

**Pairs that are one book** (recall). Every pair of records the key puts
in one work, in three kinds:

* *same-language editions*: two Open Library records of one work in one
  language;
* *translations*: two Open Library records of one work in two languages;
* *new editions of UCSD books*: an Open Library record and the UCSD record
  of its work (the library already held the book; this is the 2018+
  edition), split by whether the new edition is in English.

Works sharing a UCSD book are one book: Open Library sometimes holds one
book under two works. But a UCSD record with the ISBNs of several volumes
(a box set, a wrong ISBN) chains a series into one "book" this way
(Harry Potter #4 with #1, found 27 Dec), so the score counts only pairs
the key links directly, through one shared work; the pairs linked only
through a chain are counted apart, with examples to check by eye.

**Pairs that are not** (precision). Each Open Library record against the
library's other records that the platform would compare it with: the
same first author, or the same whole title (as ``_one_per_work`` does),
at most NEIGHBOURS per record. A pair the key does not put in one work
counts as two books. The key is incomplete (a UCSD edition without a
shared ISBN, two Open Library works for one book), so a "wrongly grouped"
pair is an upper bound: examples are printed to check by eye.

Each pair is decided by ``_how_same`` with the cosine of the two stored
vectors, pair by pair. In a list, a "text" decision also needs a margin
over the author's other books (``SAME_WORK_MARGIN``); that is a property
of the list, not of the pair, and is left out here, so text decisions are
counted slightly more readily than a list would.

Misses are sorted by what stopped them, for deciding which rule to change:
another first author; one record numbered in its series and the other
not (text never joins those), and among them those whose unnumbered title
carries a number in another form ("(Les cròniques de Kane 1)"); different
series numbers; texts below the bar; other titles.

    docker compose --profile fixture run --rm fixture python tools/openlibrary_answer_key.py
    docker compose run --rm -T -v "$PWD/data/openlibrary:/data" api \\
        python -m bookrs.evaluation.entity --source-id 54 --key /data/answer_key.csv \\
        --pairs /data/entity_pairs.csv
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np

log = logging.getLogger("bookrs.evaluation.entity")

NEIGHBOURS = 300          # records compared with each Open Library record, at most
EXAMPLES = 12
EXAMPLES_PER_REASON = 8
# A series number written another way than "(Name, #1)": "(Name 1)",
# "(Name, vol. 1)", "(Name, tome 1)", "(Name, Band 1)", "(Name no. 1)".
_OTHER_NUMBER = re.compile(
    r"\([^()#]*?\s(?:vol\.?|volume|tome|band|bd\.?|no\.?|nr\.?|livro|libro|book)?\s*\d+(?:\.\d+)?\)\s*$",
    re.IGNORECASE)


@dataclass
class Pair:
    a: int
    b: int
    kind: str                 # editions | translations | ucsd-english | ucsd-other | not-same
    same: str | None = None   # the platform's decision: "rule", "text" or None
    cosine: float | None = None
    why: str = ""             # for a miss, what stopped it
    chained: bool = False     # one book only through a chain of works (see key_works)


class _Groups:
    """Union-find over Open Library works: two works sharing a UCSD book
    are one book."""

    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, x: str, y: str) -> None:
        self.parent[self.find(x)] = self.find(y)


def read_key(rows) -> tuple[dict[int, str], dict[int, str], dict[int, str]]:
    """(record -> its book, record -> side, record -> language) from the
    answer key's rows. A record's book is the representative of its
    works' group."""
    groups = _Groups()
    works_of: dict[int, list[str]] = defaultdict(list)
    side: dict[int, str] = {}
    lang: dict[int, str] = {}
    for r in rows:
        bn = int(r["biblionumber"])
        works_of[bn].append(r["work_key"])
        side[bn] = r["side"]
        if r.get("lang"):
            lang[bn] = r["lang"]
    for works in works_of.values():
        for w in works[1:]:
            groups.union(works[0], w)
    return {bn: groups.find(ws[0]) for bn, ws in works_of.items()}, side, lang


def key_works(rows) -> dict[int, set[str]]:
    """Record -> the Open Library works the key links it to. Two records
    are linked *directly* when they share a work; otherwise only through a
    chain (a UCSD record linked to two works joins them, and a UCSD record
    with the ISBNs of several volumes chains a series into one "book")."""
    out: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        out[int(r["biblionumber"])].add(r["work_key"])
    return out


def mark_chained(pairs: list[Pair], works_of: dict[int, set[str]]) -> None:
    """Mark the pairs (still in record numbers) linked only through a chain."""
    for p in pairs:
        p.chained = not (works_of.get(p.a, set()) & works_of.get(p.b, set()))


def positive_pairs(book: dict[int, str], side: dict[int, str], lang: dict[int, str]) -> list[Pair]:
    """Every pair of records of one book with at least one Open Library
    record (two UCSD records of one book are the thesis's own
    deduplication, not this test)."""
    members = defaultdict(list)
    for r, b in book.items():
        members[b].append(r)
    pairs = []
    for rs in members.values():
        rs.sort()
        for i, x in enumerate(rs):
            for y in rs[i + 1:]:
                sx, sy = side[x], side[y]
                if sx == "ucsd" and sy == "ucsd":
                    continue
                if sx == "ol" and sy == "ol":
                    kind = "editions" if lang.get(x) == lang.get(y) else "translations"
                else:
                    ol = x if sx == "ol" else y
                    kind = "ucsd-english" if lang.get(ol) == "eng" else "ucsd-other"
                pairs.append(Pair(x, y, kind))
    return pairs


def why_missed(a, b, cosine: float | None, main) -> str:
    if main._first_author(a) != main._first_author(b):
        return "another first author"
    sa, sb = main._series(a), main._series(b)
    if sa and sb and sa[1] != sb[1]:
        return "different series numbers"
    if bool(sa) != bool(sb):
        bare = b if sa else a
        if _OTHER_NUMBER.search(bare.title or ""):
            return "numbered vs not: number written another way"
        return "numbered vs not"
    if sa and sb:
        return "same number, series named otherwise, texts below the bar"
    if cosine is None:
        return "no vector"
    return "texts below the bar"


def decide(pairs: list[Pair], works: dict, cosine, main) -> None:
    """Fill each pair's decision, cosine and, for a miss, its reason."""
    for p in pairs:
        a, b = works.get(p.a), works.get(p.b)
        if a is None or b is None:
            p.why = "not in the platform"
            continue
        p.cosine = cosine(a, b)
        p.same = main._how_same(a, b, p.cosine)
        if p.same is None and p.kind != "not-same":
            p.why = why_missed(a, b, p.cosine, main)


def summarise(pairs: list[Pair]) -> dict:
    out = {}
    for kind in ("editions", "translations", "ucsd-english", "ucsd-other"):
        ps = [p for p in pairs if p.kind == kind and p.why != "not in the platform"]
        grouped = [p for p in ps if p.same]
        out[kind] = {
            "pairs": len(ps), "grouped": len(grouped),
            "recall": len(grouped) / len(ps) if ps else None,
            "by_rule": sum(p.same == "rule" for p in grouped),
            "by_text": sum(p.same == "text" for p in grouped),
            "missed": dict(Counter(p.why for p in ps if not p.same).most_common()),
        }
    neg = [p for p in pairs if p.kind == "not-same" and p.why != "not in the platform"]
    fp = [p for p in neg if p.same]
    tp = sum(out[k]["grouped"] for k in out)
    out["not-same"] = {"pairs": len(neg), "grouped": len(fp),
                       "by_rule": sum(p.same == "rule" for p in fp),
                       "by_text": sum(p.same == "text" for p in fp)}
    out["precision"] = tp / (tp + len(fp)) if tp + len(fp) else None
    pos = sum(out[k]["pairs"] for k in ("editions", "translations", "ucsd-english", "ucsd-other"))
    out["recall"] = tp / pos if pos else None
    return out


# -- the database -------------------------------------------------------------

def _load_works(conn, source_id: int, records: list[int], main):
    """Record number -> work summary for the key's records, and the
    library's other records each Open Library record would be compared
    with (same first author or same whole title)."""
    ids = dict(conn.execute(
        "SELECT source_record_id, id FROM works WHERE source_id = %s AND deleted_at IS NULL "
        "AND source_record_id = ANY(%s)", (source_id, [str(r) for r in records])).fetchall())
    return {int(k): v for k, v in ids.items()}


def _neighbours(conn, source_id: int, keyed: dict[int, object], ol: list[int], main) -> dict[int, list[int]]:
    """Open Library record -> work ids of the library's records sharing its
    first author or whole title (itself and its own book's records left to
    the caller), at most NEIGHBOURS each, lowest ids first."""
    authors, titles = defaultdict(set), defaultdict(set)
    for r in ol:
        w = keyed.get(r)
        if w is None:
            continue
        if main._first_author(w):
            authors[main._first_author(w)].add(r)
        if main._whole_title(w):
            titles[main._whole_title(w)].add(r)
    found: dict[int, list[int]] = defaultdict(list)
    with conn.cursor(name="entity_scan") as cur:
        cur.itersize = 20_000
        cur.execute("SELECT id, title, authors FROM works WHERE source_id = %s "
                    "AND deleted_at IS NULL ORDER BY id", (source_id,))
        for wid, title, auth in cur:
            w = SimpleNamespace(id=wid, title=title or "", authors=auth or [])
            hit = set()
            fa = main._first_author(w)
            if fa in authors:
                hit |= authors[fa]
            wt = main._whole_title(w)
            if wt in titles:
                hit |= titles[wt]
            for r in hit:
                if len(found[r]) < NEIGHBOURS:
                    found[r].append(wid)
    return found


def _cosine_from(conn, ids: set[int]):
    vecs = {}
    rows = conn.execute("SELECT work_id, vector FROM embeddings WHERE work_id = ANY(%s)",
                        (list(ids),)).fetchall()
    for wid, v in rows:
        a = np.asarray(v, dtype=np.float32)
        n = float(np.linalg.norm(a))
        if n:
            vecs[wid] = a / n

    def cosine(a, b):
        va, vb = vecs.get(a.id), vecs.get(b.id)
        return None if va is None or vb is None else float(va @ vb)
    return cosine


def run(conn, source_id: int, key_rows: list[dict]) -> tuple[list[Pair], dict, dict]:
    from bookrs.api import main

    book, side, lang = read_key(key_rows)
    rec_to_id = _load_works(conn, source_id, list(book), main)
    summaries = {w.id: w for w in main._summaries(conn, list(rec_to_id.values()))}
    keyed = {r: summaries.get(i) for r, i in rec_to_id.items()}
    ol = [r for r, s in side.items() if s == "ol"]
    log.info("%d records in the key (%d Open Library), %d found in the platform",
             len(book), len(ol), sum(v is not None for v in keyed.values()))

    pairs = positive_pairs(book, side, lang)
    mark_chained(pairs, key_works(key_rows))
    for p in pairs:                   # pairs speak in record numbers; decide by work
        p.a, p.b = rec_to_id.get(p.a, -1), rec_to_id.get(p.b, -1)
    id_book = {rec_to_id[r]: b for r, b in book.items() if r in rec_to_id}
    near = _neighbours(conn, source_id, keyed, ol, main)
    seen = {(min(p.a, p.b), max(p.a, p.b)) for p in pairs}
    for r in ol:
        a = rec_to_id.get(r)
        if a is None:
            continue
        for wid in near.get(r, ()):
            if wid == a or id_book.get(wid) == id_book.get(a):
                continue
            k = (min(a, wid), max(a, wid))
            if k not in seen:
                seen.add(k)
                pairs.append(Pair(a, wid, "not-same"))
    others = {p.b for p in pairs} | {p.a for p in pairs}
    missing = [i for i in others if i not in summaries and i > 0]
    for w in main._summaries(conn, missing):
        summaries[w.id] = w
    cosine = _cosine_from(conn, {i for i in others if i > 0})
    decide(pairs, summaries, cosine, main)
    return pairs, summaries, summarise([p for p in pairs if not p.chained])


def _show(p: Pair, works: dict) -> str:
    a, b = works.get(p.a), works.get(p.b)
    def one(w):
        return f"{(w.title or '')[:55]!r} / {(w.authors or ['?'])[0][:40]}" if w else "?"
    c = "—" if p.cosine is None else f"{p.cosine:.3f}"
    return f"  {one(a)}\n    ~ {one(b)}   cosine {c}{'  (' + p.why + ')' if p.why else ''}"


def _varied(pairs: list[Pair], works: dict, n: int, seed: int = 0) -> list[Pair]:
    """Up to ``n`` pairs, one per pair of first authors, drawn at random
    (with a fixed seed, so a rerun shows the same ones): a book with many
    editions would otherwise fill the list."""
    import random

    rng = random.Random(seed)
    order = list(pairs)
    rng.shuffle(order)
    seen, out = set(), []
    for p in order:
        a, b = works.get(p.a), works.get(p.b)
        k = frozenset(((a.authors or [""])[0] if a else "", (b.authors or [""])[0] if b else ""))
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
        if len(out) == n:
            break
    return out


def report(s: dict, pairs: list[Pair], works: dict) -> str:
    lines = ["", f"{'kind':<26} {'pairs':>7} {'grouped':>8} {'recall':>7} {'by rule':>8} {'by text':>8}"]
    names = {"editions": "same-language editions", "translations": "translations",
             "ucsd-english": "new UCSD editions, Eng.", "ucsd-other": "new UCSD editions, other"}
    for k, name in names.items():
        r = s[k]
        rec = "—" if r["recall"] is None else f"{r['recall']:.3f}"
        lines.append(f"{name:<26} {r['pairs']:>7,} {r['grouped']:>8,} {rec:>7} "
                     f"{r['by_rule']:>8,} {r['by_text']:>8,}")
    n = s["not-same"]
    lines.append(f"{'not one book (compared)':<26} {n['pairs']:>7,} {n['grouped']:>8,} {'':>7} "
                 f"{n['by_rule']:>8,} {n['by_text']:>8,}")
    prec = "—" if s["precision"] is None else f"{s['precision']:.3f}"
    rec = "—" if s["recall"] is None else f"{s['recall']:.3f}"
    lines += ["", f"recall {rec} (pairs of one book grouped); precision {prec} "
                  "(of all pairs grouped, the share the key calls one book; a lower bound)"]
    lines.append("\nwhy pairs of one book were not grouped:")
    misses = Counter(p.why for p in pairs if p.kind != "not-same" and not p.same
                     and p.why != "not in the platform")
    for why, c in misses.most_common():
        lines.append(f"  {c:>6,}  {why}")
    lines.append("\nmissed, examples of each reason (at random, one per pair of authors):")
    for why, _ in misses.most_common():
        lines.append(f"  -- {why}")
        chosen = [p for p in pairs if p.kind != "not-same" and not p.same and p.why == why]
        for p in _varied(chosen, works, EXAMPLES_PER_REASON):
            lines.append(_show(p, works))
    lines.append("\ngrouped though the key says two books, examples (at random, one per pair of authors; check by eye):")
    for p in _varied([p for p in pairs if p.kind == "not-same" and p.same], works, EXAMPLES):
        lines.append(_show(p, works))
    return "\n".join(lines)


def chain_report(pairs: list[Pair], works: dict, rows) -> str:
    """The pairs left out above: one book in the key only through a chain
    of works. Their examples show whether the chains are one book."""
    linked = Counter(len(ws) for r, ws in key_works(rows).items())
    chained = [p for p in pairs if p.chained and p.why != "not in the platform"]
    grouped = sum(bool(p.same) for p in chained)
    lines = ["", "The table counts the pairs the key links directly (the same Open Library work).",
             f"Left out: {len(chained):,} pairs one book only through a chain of works "
             f"({grouped:,} of them grouped); records linked to 1, 2, 3+ works: "
             f"{linked.get(1, 0):,}, {linked.get(2, 0):,}, "
             f"{sum(c for n, c in linked.items() if n >= 3):,}.",
             "chained pairs not grouped, examples (at random, one per pair of authors):"]
    for p in _varied([p for p in chained if not p.same], works, EXAMPLES):
        lines.append(_show(p, works))
    return "\n".join(lines)


def _title_author(w) -> tuple[str, str]:
    return (getattr(w, "title", "") or "", "; ".join(getattr(w, "authors", None) or []))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bookrs.evaluation.entity", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--key", required=True, help="answer_key.csv (tools/openlibrary_answer_key.py)")
    ap.add_argument("--pairs", default=None, help="Also write every pair and its decision here.")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    import psycopg

    t0 = time.monotonic()
    with open(a.key, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        pairs, works, s = run(conn, a.source_id, rows)
    print(report(s, [p for p in pairs if not p.chained], works))
    print(chain_report(pairs, works, rows))
    if a.pairs:
        with open(a.pairs, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["work_a", "work_b", "kind", "chained", "decision", "cosine", "why",
                        "title_a", "author_a", "title_b", "author_b"])
            for p in pairs:
                w.writerow([p.a, p.b, p.kind, int(p.chained), p.same or "", "" if p.cosine is None else f"{p.cosine:.4f}",
                            p.why, *_title_author(works.get(p.a)), *_title_author(works.get(p.b))])
        print(f"\nevery pair -> {a.pairs}")
    print(f"{time.monotonic() - t0:,.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
