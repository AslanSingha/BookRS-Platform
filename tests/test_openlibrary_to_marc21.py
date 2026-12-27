"""tools/openlibrary_to_marc21.py: the MARC records Koha imports.

Records are written and read back with pymarc, so each check is on what
Koha will actually be given.
"""

import json
import sys
from pathlib import Path

import pandas as pd
from pymarc import MARCReader

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import openlibrary_to_marc21 as olm  # noqa: E402

DESC = "Una novela sobre el mar y la memoria. " * 6


def _book(**over):
    b = {"edition_key": "/books/OL123M", "work_key": "/works/OL9W", "lang": "spa",
         "title": "El mar", "subtitle": "una novela", "authors": "Ana Autora; Bo Escritor",
         "description": DESC, "isbn_13": json.dumps(["978-0-00-000000-2"]), "isbn_10": None,
         "publishers": json.dumps(["Editorial Uno"]), "year": 2021, "number_of_pages": 240.0,
         "series": json.dumps(["Serie Azul"]),
         "subjects": json.dumps(["Novela", "Mar", "Novela"])}
    b.update(over)
    return b


def _read(rows, tmp_path):
    path = tmp_path / "out.mrc"
    olm.write(pd.DataFrame(rows), path, "CPL", "BK")
    with open(path, "rb") as fh:
        return list(MARCReader(fh, to_unicode=True, force_utf8=True))


def _sub(rec, tag, code):
    return [sf for f in rec.get_fields(tag) for sf in f.get_subfields(code)]


class TestTheRecord:
    def test_the_fields_the_platform_reads_are_where_koha_maps_them(self, tmp_path):
        (rec,) = _read([_book()], tmp_path)
        assert _sub(rec, "245", "a") == ["El mar"] and _sub(rec, "245", "b") == ["una novela"]
        assert _sub(rec, "100", "a") == ["Ana Autora"]
        assert _sub(rec, "520", "a")[0].startswith("Una novela sobre el mar")
        assert _sub(rec, "020", "a") == ["9780000000002"]
        assert _sub(rec, "260", "b") == ["Editorial Uno"] and _sub(rec, "260", "c") == ["2021"]

    def test_the_rest_of_the_book_is_kept_for_the_opac(self, tmp_path):
        (rec,) = _read([_book()], tmp_path)
        assert _sub(rec, "700", "a") == ["Bo Escritor"]
        assert _sub(rec, "300", "a") == ["240 p."]
        assert _sub(rec, "490", "a") == ["Serie Azul"]
        assert _sub(rec, "650", "a") == ["Novela", "Mar"]          # repeated subject once
        assert _sub(rec, "041", "a") == ["spa"]

    def test_the_008_carries_year_and_language_in_their_positions(self, tmp_path):
        (rec,) = _read([_book()], tmp_path)
        data = rec["008"].data
        assert len(data) == 40 and data[7:11] == "2021" and data[35:38] == "spa"

    def test_the_fields_koha_requires_for_an_edit_are_filled(self, tmp_path):
        """Koha's default framework makes 003 and 040$c mandatory: without
        them the editor refuses to save a change to the record."""
        (rec,) = _read([_book()], tmp_path)
        assert rec["003"].data == "CPL"
        assert rec["040"].get_subfields("a", "b", "c") == ["CPL", "eng", "CPL"]

    def test_the_source_is_recorded_and_linked(self, tmp_path):
        (rec,) = _read([_book()], tmp_path)
        assert _sub(rec, "035", "a") == ["(OpenLibrary)OL123M"]
        assert _sub(rec, "856", "u") == ["https://openlibrary.org/books/OL123M"]
        assert "Open Library" in _sub(rec, "588", "a")[0]

    def test_one_copy_and_no_collection_code(self, tmp_path):
        (rec,) = _read([_book()], tmp_path)
        item = rec["952"]
        assert item.get_subfields("a", "b", "y", "p") == ["CPL", "CPL", "BK", "OL-OL123M"]
        assert item.get_subfields("8") == []

    def test_the_work_key_is_not_in_the_record(self, tmp_path):
        path = tmp_path / "out.mrc"
        olm.write(pd.DataFrame([_book()]), path, "CPL", "BK")
        assert b"OL9W" not in path.read_bytes()

    def test_missing_values_leave_their_fields_out(self, tmp_path):
        (rec,) = _read([_book(subtitle=None, isbn_13=None, isbn_10=None, series=None,
                              number_of_pages=float("nan"), subjects=None, authors="Solo")],
                       tmp_path)
        for tag in ("020", "300", "490", "650", "700"):
            assert rec.get_fields(tag) == [], tag
        assert _sub(rec, "245", "b") == []

    def test_an_isbn_10_stands_in_for_a_missing_isbn_13(self, tmp_path):
        (rec,) = _read([_book(isbn_13=None, isbn_10=json.dumps(["0-306-40615-2"]))], tmp_path)
        assert _sub(rec, "020", "a") == ["0306406152"]


def test_markdown_source_links_are_taken_out_of_descriptions():
    text = "A fine book about whales. ([source][1])\n\n----------\n[1]: https://example.org/x"
    assert olm.description(text) == "A fine book about whales."


class TestFirstBatch:
    def test_it_mixes_languages_and_keeps_works_whole(self):
        rows = [{"edition_key": f"/books/{l}{w}{e}", "work_key": f"/works/{l}{w}", "lang": l}
                for l in ("eng", "spa", "ger") for w in range(5) for e in range(2)]
        first = olm.first_batch(pd.DataFrame(rows), n=12)
        assert len(first) == 12
        assert first["lang"].value_counts().to_dict() == {"eng": 4, "spa": 4, "ger": 4}
        assert (first.groupby("work_key").size() == 2).all()

    def test_it_is_the_same_on_every_run(self):
        rows = [{"edition_key": f"/books/E{i}", "work_key": f"/works/W{i % 4}",
                 "lang": ("eng", "fre")[i % 2]} for i in range(20)]
        a = olm.first_batch(pd.DataFrame(rows), n=6)
        b = olm.first_batch(pd.DataFrame(rows[::-1]), n=6)
        assert sorted(a["edition_key"]) == sorted(b["edition_key"])
