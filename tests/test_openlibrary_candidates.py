"""tools/openlibrary_candidates.py: which Open Library editions are candidates.

Built on a tiny copy of the Hugging Face layout (editions/, works/,
authors/ as parquet, every list a JSON string), so the rules are checked
on the same column formats the real data has.
"""

import json
import sys
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import openlibrary_candidates as olc  # noqa: E402

LONG = "A long description of what this book is about, " * 5   # well over 150


def _j(*v):
    return json.dumps(list(v))


def _edition(key, work, lang='["spa"]', date="2021", title="T", authors=None,
             description=None, isbn=None, subjects=None):
    return {"key": key, "title": title, "subtitle": None,
            "author_keys": authors if authors is not None else _j("/authors/A1"),
            "work_keys": _j(work), "isbn_10": None, "isbn_13": isbn,
            "publishers": _j("P"), "publish_date": date, "series": None,
            "translation_of": None, "translated_from": None, "number_of_pages": 100,
            "physical_format": "Paperback", "by_statement": None,
            "description": description, "subjects": subjects, "languages": lang}


def _write(root: Path, editions, works, authors, ucsd=None):
    for name, rows in (("editions", editions), ("works", works), ("authors", authors)):
        (root / name).mkdir(parents=True)
        pd.DataFrame(rows).to_parquet(root / name / "part-0.parquet")
    if ucsd is not None:
        pd.DataFrame(ucsd).to_parquet(root / "ucsd.parquet")


def _run(tmp_path, editions, works, authors, ucsd=None):
    src = tmp_path / "ol"
    _write(src, editions, works, authors, ucsd)
    out = tmp_path / "out"
    args = ["--source", str(src), "--out", str(out), "--memory-limit", "1GB",
            "--ucsd-books", str(src / "ucsd.parquet")]
    assert olc.main(args) == 0
    cand = duckdb.sql(f"SELECT * FROM '{out / 'candidates.parquet'}'").df()
    links = (duckdb.sql(f"SELECT * FROM '{out / 'ucsd_links.parquet'}'").df()
             if (out / "ucsd_links.parquet").exists() else None)
    return cand.set_index("edition_key"), links


WORKS = [{"key": "/works/W1", "title": "Uno", "description": LONG, "subjects": _j("Novela"),
          "author_keys": _j("/authors/A1")},
         {"key": "/works/W2", "title": "Dos", "description": None, "subjects": None,
          "author_keys": _j("/authors/A1")}]
AUTHORS = [{"key": "/authors/A1", "name": "Ana Autora"}, {"key": "/authors/A2", "name": "Bo Writer"}]


class TestWhichEditions:
    def test_recent_supported_described_editions_are_kept(self, tmp_path):
        cand, _ = _run(tmp_path, [
            _edition("/books/E1", "/works/W1"),                           # kept: work's description
            _edition("/books/E2", "/works/W1", date="2015"),              # too old
            _edition("/books/E3", "/works/W1", lang='["khm"]'),           # not a model language
            _edition("/books/E4", "/works/W1", lang='["spa", "eng"]'),    # several languages
            _edition("/books/E5", "/works/W2"),                           # no description anywhere
            _edition("/books/E6", "/works/W2", description="Too short."),  # under 150 characters
            _edition("/books/E7", "/works/W2", description=LONG, date="February 4, 2020",
                     lang='["eng"]'),                                     # kept: its own description
            _edition("/books/E8", "/works/W1", authors="[]"),             # nobody to name
        ], WORKS, AUTHORS)
        assert sorted(cand.index) == ["/books/E1", "/books/E7"]
        assert cand.loc["/books/E1", "description_from"] == "work"
        assert cand.loc["/books/E7", "description_from"] == "edition"
        assert cand.loc["/books/E7", "year"] == 2020 and cand.loc["/books/E7", "lang"] == "eng"

    def test_subjects_fall_back_to_the_work(self, tmp_path):
        cand, _ = _run(tmp_path, [_edition("/books/E1", "/works/W1", authors=None)],
                       WORKS, AUTHORS)
        assert json.loads(cand.loc["/books/E1", "subjects"]) == ["Novela"]

    def test_authors_are_named_in_their_order(self, tmp_path):
        cand, _ = _run(tmp_path, [_edition("/books/E1", "/works/W1",
                                           authors=_j("/authors/A2", "/authors/A1"))],
                       WORKS, AUTHORS)
        assert cand.loc["/books/E1", "authors"] == "Bo Writer; Ana Autora"

    def test_an_edition_whose_authors_are_all_unknown_is_dropped(self, tmp_path):
        cand, _ = _run(tmp_path, [_edition("/books/E1", "/works/W1", authors=_j("/authors/ZZ"))],
                       WORKS, AUTHORS)
        assert cand.empty


class TestUcsdLinks:
    def test_a_candidate_work_is_linked_through_any_edition_isbn(self, tmp_path):
        # E1 is a 2021 candidate of W1; E0 is W1's 2009 edition, the one UCSD
        # holds. The link is found through E0, though E0 is no candidate.
        _, links = _run(tmp_path, [
            _edition("/books/E1", "/works/W1", isbn=_j("9780000000002")),
            _edition("/books/E0", "/works/W1", date="2009", isbn=_j("9780000000001")),
            _edition("/books/E9", "/works/W9", date="2009", isbn=_j("9780000000009")),
        ], WORKS, AUTHORS, ucsd={"book_id": ["g1", "g9", "g2"],
                                 "isbn13": ["9780000000001.0", "9780000000009", None]})
        assert links.to_dict("records") == [{"work_key": "/works/W1", "ucsd_book_id": "g1"}]

    def test_without_the_ucsd_file_the_links_are_skipped(self, tmp_path):
        _, links = _run(tmp_path, [_edition("/books/E1", "/works/W1")], WORKS, AUTHORS)
        assert links is None


def test_summary_counts_editions_works_and_translations(tmp_path):
    _run(tmp_path, [
        _edition("/books/E1", "/works/W1"), _edition("/books/E2", "/works/W1", date="2019"),
        _edition("/books/E3", "/works/W1", lang='["eng"]'),
    ], WORKS, AUTHORS)
    con = duckdb.connect()
    con.execute(f"CREATE TABLE candidates AS SELECT * FROM '{tmp_path / 'out' / 'candidates.parquet'}'")
    rows = {r[0]: r[1:] for r in olc.summary(con)}
    assert rows["spa"] == (2, 1, 1, 1)     # two Spanish editions of one work, translated
    assert rows["eng"] == (1, 1, 1, 1)


def test_every_language_code_is_three_letters():
    assert all(len(code) == 3 and code.isalpha() for code in olc.LANGUAGES)
