#!/usr/bin/env python3
"""Write the chosen Open Library books as MARC21, for Koha to import.

Reads data/openlibrary/selected.parquet (tools/openlibrary_select.py) and
writes two files under data/openlibrary/marc/: first.mrc, a small mix of
languages to import first and follow through the platform (read, embed,
search, rate, edit, delete), and rest.mrc with everything else. Fixture
building, like tools/ucsd_to_marc21.py: the platform reads the library's
database columns and never parses MARC.

Where each field lands, and the Koha column it becomes:

  title, subtitle   245$a $b          biblio.title, biblio.subtitle
  first author      100$a             biblio.author
  other authors     700$a             (shown in the OPAC)
  description       520$a             biblio.abstract
  ISBN              020$a             biblioitems.isbn
  publisher, year   260$b $c          biblioitems.publishercode, biblio.copyrightdate
  language, year    008/35-37, 041$a  (the record's coded data)
  cataloguing       003, 040$a $b $c  the library's code: Koha's default
                                      framework makes 003 and 040$c
                                      mandatory, so a record without them
                                      cannot be saved after an edit
  pages, series     300$a, 490$a      (shown in the OPAC)
  subjects          650 _4 $a         (shown in the OPAC; local terms)
  edition id        035$a, 856$u      biblioitems.url, the link to Open Library
  source            588$a             a note that the record came from Open Library
  one copy          952               items, with no collection code

No collection code (items.ccode): this library keeps its genres there,
and Open Library's subjects are not those genres. The books show
everywhere except Browse by genre.

The Open Library work key is not written into the record. It is the answer
key for entity resolution, kept in selected.parquet, and a record that
carried it would hand the platform the answer.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pandas as pd
from pymarc import Field, MARCWriter, Record

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ucsd_to_marc21 import clean, clip, field  # noqa: E402

FIRST = 100
SUBJECTS = 10
URL = "https://openlibrary.org"

# Open Library descriptions carry Markdown reference links: "([source][1])"
# in the text and "[1]: https://..." lines after it, and "----------" rules.
_REF_IN_TEXT = re.compile(r"\(?\[(?:source|Source)\]\[\d+\]\)?")
_REF_LINE = re.compile(r"^\s*\[\d+\]:\s*\S+\s*$", re.M)
_RULE = re.compile(r"^\s*-{3,}\s*$", re.M)


def description(text: str) -> str:
    text = _REF_LINE.sub(" ", _RULE.sub(" ", _REF_IN_TEXT.sub(" ", text or "")))
    return clip(clean(text), 8000)[0]


def _first(js) -> str:
    try:
        values = json.loads(js) if isinstance(js, str) else []
    except ValueError:
        return ""
    return clean(str(values[0])) if values else ""


def _list(js, n: int) -> list[str]:
    try:
        values = json.loads(js) if isinstance(js, str) else []
    except ValueError:
        return []
    out = []
    for v in values:
        v = clean(str(v))[:200]
        if v and v not in out:
            out.append(v)
        if len(out) == n:
            break
    return out


def control_008(year, lang: str) -> str:
    year = f"{int(year):04d}" if year == year and year else "    "   # NaN-safe
    return f"261130s{year}    xx {' ' * 17}{lang[:3]:<3} d"


def to_record(b: dict, branch: str = "CPL", itype: str = "BK") -> Record:
    rec = Record(force_utf8=True)
    try:
        rec.leader.record_status = "n"
        rec.leader.type_of_record = "a"
        rec.leader.bibliographic_level = "m"
    except AttributeError:
        pass
    ol_id = b["edition_key"].rsplit("/", 1)[-1]          # OL12345M
    authors = [a.strip() for a in (b.get("authors") or "").split(";") if a.strip()]
    isbn = _first(b.get("isbn_13")) or _first(b.get("isbn_10"))
    isbn = re.sub(r"[^0-9Xx]", "", isbn)
    isbn = isbn if len(isbn) in (10, 13) else ""
    pages = b.get("number_of_pages")
    pages = f"{int(pages)} p." if pages == pages and pages else ""
    title = clip(clean(b.get("title")), 2000)[0]
    year = b.get("year")

    # The library's code as the record's identifier source and as the
    # agency that catalogued it, in English. Koha's default framework
    # requires 003 and 040$c: without them a librarian cannot save an edit
    # (found 27 Dec 2026, editing an imported record).
    rec.add_ordered_field(Field(tag="003", data=branch))
    rec.add_ordered_field(Field(tag="008", data=control_008(year, b["lang"])))
    for f in (
        field("020", "  ", ("a", isbn)),
        field("035", "  ", ("a", f"(OpenLibrary){ol_id}")),
        field("040", "  ", ("a", branch), ("b", "eng"), ("c", branch)),
        field("041", "0 ", ("a", b["lang"])),
        field("100", "1 ", ("a", authors[0] if authors else "")),
        field("245", "10" if authors else "00", ("a", title),
              ("b", clean(b.get("subtitle") or ""))),
        field("260", "  ", ("b", _first(b.get("publishers"))),
              ("c", str(int(year)) if year == year and year else "")),
        field("300", "  ", ("a", pages)),
        field("490", "0 ", ("a", _first(b.get("series")))),
        field("520", "  ", ("a", description(b.get("description")))),
        field("588", "0 ", ("a", f"Record from Open Library (CC0), {URL}/books/{ol_id}")),
        *(field("650", " 4", ("a", s)) for s in _list(b.get("subjects"), SUBJECTS)),
        *(field("700", "1 ", ("a", a)) for a in authors[1:]),
        field("856", "4 ", ("u", f"{URL}/books/{ol_id}")),
        field("942", "  ", ("c", itype)),
        field("952", "  ", ("a", branch), ("b", branch), ("y", itype),
              ("p", f"OL-{ol_id}"), ("o", f"OL {ol_id}")),
    ):
        if f is not None:
            rec.add_ordered_field(f)
    return rec


def first_batch(sel: pd.DataFrame, n: int = FIRST) -> pd.DataFrame:
    """A mix to import first: round-robin over the languages, and whole
    works, so the batch already holds some editions to group."""
    sel = sel.sort_values(["lang", "work_key", "edition_key"])
    by_lang = {lang: list(g.groupby("work_key", sort=True)) for lang, g in sel.groupby("lang")}
    chosen, i = [], 0
    while len(chosen) < n and any(i < len(works) for works in by_lang.values()):
        for lang in sorted(by_lang):
            works = by_lang[lang]
            if i < len(works) and len(chosen) < n:
                chosen.extend(works[i][1]["edition_key"].tolist()[: n - len(chosen)])
        i += 1
    return sel[sel["edition_key"].isin(chosen)]


def write(rows: pd.DataFrame, path: Path, branch: str, itype: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        w = MARCWriter(fh)
        for b in rows.to_dict("records"):
            w.write(to_record(b, branch, itype))
        w.close()
    return len(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default="data/openlibrary")
    ap.add_argument("--first", type=int, default=FIRST)
    ap.add_argument("--branch", default="CPL")
    ap.add_argument("--itype", default="BK")
    a = ap.parse_args(argv)
    d = Path(a.dir)
    sel = pd.read_parquet(d / "selected.parquet")
    first = first_batch(sel, a.first)
    rest = sel[~sel["edition_key"].isin(first["edition_key"])]
    n1 = write(first, d / "marc" / "first.mrc", a.branch, a.itype)
    n2 = write(rest, d / "marc" / "rest.mrc", a.branch, a.itype)
    print(f"{n1} records ({first['lang'].nunique()} languages) -> {d / 'marc' / 'first.mrc'}")
    print(f"{n2:,} records -> {d / 'marc' / 'rest.mrc'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
