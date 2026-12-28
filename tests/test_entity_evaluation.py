"""bookrs/evaluation/entity.py and tools/openlibrary_answer_key.py: scoring
the platform's same-book decisions against the Open Library answer key.

The decisions are the platform's own (``bookrs.api.main._how_same``); these
tests check how pairs are formed, sorted into kinds, decided, explained and
counted, on records written by hand.
"""

import csv
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

pytest.importorskip("fastapi")

from bookrs.api import main  # noqa: E402
from bookrs.evaluation import entity  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import openlibrary_answer_key as olk  # noqa: E402


def _w(i, title, author):
    return SimpleNamespace(id=i, title=title, authors=[author] if author else [])


def _cos(table):
    def cosine(a, b):
        return table.get((min(a.id, b.id), max(a.id, b.id)))
    return cosine


class TestTheKey:
    def test_works_sharing_a_ucsd_book_are_one_book(self):
        rows = [
            {"biblionumber": "1", "side": "ol", "work_key": "/works/W1", "lang": "spa"},
            {"biblionumber": "2", "side": "ol", "work_key": "/works/W2", "lang": "eng"},
            {"biblionumber": "9", "side": "ucsd", "work_key": "/works/W1", "lang": ""},
            {"biblionumber": "9", "side": "ucsd", "work_key": "/works/W2", "lang": ""},
            {"biblionumber": "3", "side": "ol", "work_key": "/works/W3", "lang": "eng"},
        ]
        book, side, lang = entity.read_key(rows)
        assert book[1] == book[2] == book[9] != book[3]
        assert side[9] == "ucsd" and lang[1] == "spa"

    def test_pairs_are_sorted_into_kinds(self):
        book = {1: "A", 2: "A", 3: "A", 9: "A", 8: "A"}
        side = {1: "ol", 2: "ol", 3: "ol", 9: "ucsd", 8: "ucsd"}
        lang = {1: "eng", 2: "eng", 3: "fre"}
        kinds = sorted(p.kind for p in entity.positive_pairs(book, side, lang))
        # 1-2 editions; 1-3, 2-3 translations; each OL record with 8 and 9
        # (eng, eng, fre); never 8-9, the thesis's own deduplication.
        assert kinds == ["editions", "translations", "translations",
                         "ucsd-english", "ucsd-english", "ucsd-english", "ucsd-english",
                         "ucsd-other", "ucsd-other"]


class TestDecisions:
    def test_each_kind_is_decided_by_the_platforms_rules(self):
        works = {
            1: _w(1, "La piràmide vermella", "Rick Riordan"),
            2: _w(2, "La piràmide vermella", "Rick Riordan"),
            3: _w(3, "The Red Pyramid (Kane Chronicles, #1)", "Rick Riordan"),
            4: _w(4, "La piràmide vermella (Les cròniques de Kane 1)", "Rick Riordan"),
            5: _w(5, "局外人", "Albert Camus"),
            6: _w(6, "The Stranger", "Albert Camus"),
        }
        pairs = [entity.Pair(1, 2, "editions"), entity.Pair(4, 3, "ucsd-other"),
                 entity.Pair(5, 6, "ucsd-other"), entity.Pair(3, 1, "not-same")]
        entity.decide(pairs, works, _cos({(5, 6): 0.744, (3, 4): 0.868, (1, 3): 0.86}), main)
        assert pairs[0].same == "rule"                     # same author and whole title
        assert pairs[1].same is None
        assert pairs[1].why == "numbered vs not: number written another way"
        assert pairs[2].same is None and pairs[2].why == "texts below the bar"
        assert pairs[3].same is None                       # numbered vs not: never by text

    def test_reasons_for_a_miss(self):
        def why(a, b, c=None):
            return entity.why_missed(a, b, c, main)
        assert why(_w(1, "Dune", "Frank Herbert"), _w(2, "Dune", "F. Herbert")) == "another first author"
        assert why(_w(1, "X (S, #1)", "A B"), _w(2, "X (S, #2)", "A B")) == "different series numbers"
        assert why(_w(1, "X (S, #1)", "A B"), _w(2, "Y", "A B")) == "numbered vs not"
        assert why(_w(1, "X (S, #1)", "A B"), _w(2, "Y (Saga, vol. 1)", "A B")) == \
            "numbered vs not: number written another way"
        assert why(_w(1, "X", "A B"), _w(2, "Y", "A B"), None) == "no vector"

    def test_a_record_missing_from_the_platform_is_not_counted(self):
        pairs = [entity.Pair(1, -1, "editions"), entity.Pair(1, 2, "editions")]
        works = {1: _w(1, "Dune", "Frank Herbert"), 2: _w(2, "Dune", "Frank Herbert")}
        entity.decide(pairs, works, _cos({}), main)
        s = entity.summarise(pairs)
        assert s["editions"]["pairs"] == 1 and s["editions"]["grouped"] == 1


def test_the_summary_counts_recall_and_precision():
    P = entity.Pair
    pairs = [P(1, 2, "editions", "rule"), P(3, 4, "editions", None, 0.5, "texts below the bar"),
             P(5, 6, "translations", "text", 0.83), P(7, 8, "ucsd-english", None, 0.4, "numbered vs not"),
             P(1, 9, "not-same", "rule"), P(1, 10, "not-same", None)]
    s = entity.summarise(pairs)
    assert s["editions"]["recall"] == 0.5
    assert s["translations"] == {"pairs": 1, "grouped": 1, "recall": 1.0, "by_rule": 0,
                                 "by_text": 1, "missed": {}}
    assert s["recall"] == pytest.approx(2 / 4)
    assert s["precision"] == pytest.approx(2 / 3)
    assert s["not-same"]["grouped"] == 1
    text = entity.report(s, pairs, {})
    assert "texts below the bar" in text and "numbered vs not" in text


class TestTheAnswerKeyTool:
    SELECTED = pd.DataFrame({
        "edition_key": ["/books/OL1M", "/books/OL2M", "/books/OL3M"],
        "work_key": ["/works/W1", "/works/W1", "/works/W2"],
        "lang": ["spa", "eng", "fre"]})

    def test_records_are_found_by_their_links(self):
        links = pd.DataFrame({"work_key": ["/works/W1", "/works/W9"], "ucsd_book_id": ["77", "88"]})
        key = olk.build_key(self.SELECTED, links,
                            ol_records={"OL1M": 501, "OL2M": 502},      # OL3M deleted in Koha
                            ucsd_records={"77": [12], "88": [13]})
        assert key.to_dict("records") == [
            {"biblionumber": 501, "side": "ol", "work_key": "/works/W1", "lang": "spa",
             "edition_key": "/books/OL1M", "ucsd_book_id": ""},
            {"biblionumber": 502, "side": "ol", "work_key": "/works/W1", "lang": "eng",
             "edition_key": "/books/OL2M", "ucsd_book_id": ""},
            {"biblionumber": 12, "side": "ucsd", "work_key": "/works/W1", "lang": "",
             "edition_key": "", "ucsd_book_id": "77"},
        ]   # W9 has no record in Koha; W2's only edition is gone


class TestThroughTheDatabase:
    """``run``: the key's records found by Koha record number, the
    library's other records by the same author compared as two books,
    the cosine read from the stored vectors."""

    def test_a_whole_run(self):
        import os

        psycopg = pytest.importorskip("psycopg")
        dsn = os.environ.get("TEST_DATABASE_URL")
        if not dsn:
            pytest.skip("TEST_DATABASE_URL not set")
        books = [  # record, title, author, vector
            ("101", "La piràmide vermella", "Rick Riordan", [1.0, 0.0, 0.0]),
            ("102", "La piràmide vermella", "Rick Riordan", [1.0, 0.0, 0.0]),
            ("103", "The Red Pyramid (Kane Chronicles, #1)", "Rick Riordan", [0.9, 0.1, 0.0]),
            ("104", "The Throne of Fire (Kane Chronicles, #2)", "Rick Riordan", [0.0, 1.0, 0.0]),
            ("105", "Gone", "Somebody Else", [0.0, 0.0, 1.0]),
        ]
        with psycopg.connect(dsn) as conn:
            conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
            sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                               "RETURNING id").fetchone()[0]
            for rec, title, author, vec in books:
                wid = conn.execute(
                    "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                    "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                    (sid, rec, title, [author])).fetchone()[0]
                conn.execute("INSERT INTO embeddings (work_id, vector, dimensions, model, "
                             "embedder_version, source_hash) VALUES (%s, %s, 3, 'm', 1, 'h')", (wid, vec))
            conn.commit()
            rows = [{"biblionumber": "101", "side": "ol", "work_key": "/works/W1", "lang": "cat"},
                    {"biblionumber": "102", "side": "ol", "work_key": "/works/W1", "lang": "cat"},
                    {"biblionumber": "103", "side": "ucsd", "work_key": "/works/W1", "lang": ""},
                    {"biblionumber": "999", "side": "ol", "work_key": "/works/W1", "lang": "cat"}]
            pairs, works, s = entity.run(conn, sid, rows)
        assert s["editions"]["pairs"] == 1 and s["editions"]["grouped"] == 1      # 101-102
        assert s["ucsd-other"]["pairs"] == 2 and s["ucsd-other"]["grouped"] == 0  # 101/102-103
        # The Throne of Fire: same author, another book, compared with
        # both Open Library records and kept apart; Gone never compared.
        assert s["not-same"] == {"pairs": 2, "grouped": 0, "by_rule": 0, "by_text": 0}
        assert s["precision"] == 1.0
        missed = {p.why for p in pairs if p.kind == "ucsd-other" and -1 not in (p.a, p.b)}
        assert missed == {"numbered vs not"}
        assert sum(p.why == "not in the platform" for p in pairs) == 3              # 999 is not


def test_examples_are_one_per_pair_of_authors():
    works = {i: _w(i, f"T{i}", "Antoine de Saint-Exupéry" if i < 10 else f"Author {i}") for i in range(20)}
    pairs = [entity.Pair(i, i + 1, "translations", None, 0.7, "texts below the bar") for i in range(0, 8)]
    pairs += [entity.Pair(i, i + 1, "translations", None, 0.7, "texts below the bar") for i in range(10, 18, 2)]
    chosen = entity._varied(pairs, works, 10)
    assert len(chosen) == 5                       # one Saint-Exupéry pair, four others
    assert chosen == entity._varied(pairs, works, 10)
    text = entity.report(entity.summarise(pairs), pairs, works)
    assert "-- texts below the bar" in text and text.count("Saint-Exup") == 2


def test_a_chain_of_works_is_counted_apart():
    # 9 is a UCSD box set holding the ISBNs of #1 (W1) and #4 (W4): the key
    # makes one "book" of 1, 4 and 9, but only 1-9 and 4-9 are direct.
    rows = [{"biblionumber": "1", "side": "ol", "work_key": "/works/W1", "lang": "fre"},
            {"biblionumber": "4", "side": "ol", "work_key": "/works/W4", "lang": "lit"},
            {"biblionumber": "9", "side": "ucsd", "work_key": "/works/W1", "lang": ""},
            {"biblionumber": "9", "side": "ucsd", "work_key": "/works/W4", "lang": ""}]
    book, side, lang = entity.read_key(rows)
    pairs = entity.positive_pairs(book, side, lang)
    entity.mark_chained(pairs, entity.key_works(rows))
    assert {(p.a, p.b): p.chained for p in pairs} == {(1, 4): True, (1, 9): False, (4, 9): False}
    works = {1: _w(1, "Harry Potter à l'école des sorciers", "J.K. Rowling"),
             4: _w(4, "Haris Poteris ir Ugnies Taurė", "J.K. Rowling")}
    entity.decide(pairs, works, _cos({(1, 4): 0.63}), main)
    text = entity.chain_report(pairs, works, rows)
    assert "Left out: 1 pairs" in text and "records linked to 1, 2, 3+ works: 2, 1, 0" in text


class TestTheHandMarkedSample:
    def _pairs(self):
        P = entity.Pair
        pos = [P(i, i + 100, "editions", "rule") for i in range(60)]
        doubt = [P(i, i + 200, "not-same", "text", 0.85) for i in range(40)]
        apart = [P(i, i + 300, "not-same", None, 0.3) for i in range(40)]
        return pos + doubt + apart

    def test_only_doubtful_pairs_are_drawn_and_the_draw_repeats(self):
        pairs = self._pairs()
        s1 = entity.draw_sample(pairs, 10)
        assert len(s1) == 10 and all(p.kind == "not-same" and p.same for p in s1)
        assert s1 == entity.draw_sample(list(reversed(pairs)), 10)
        assert len(entity.draw_sample(pairs, 500)) == 40

    def test_written_marked_and_read_back(self, tmp_path):
        pairs = self._pairs()
        works = {i: SimpleNamespace(id=i, title=f"Книга {i}", authors=["Ana"], source_record_id=str(900 + i))
                 for i in range(400)}
        path = tmp_path / "sample.csv"
        entity.write_sample(str(path), entity.draw_sample(pairs, 5), works)
        assert path.read_bytes().startswith(b"\xef\xbb\xbf")          # Excel reads it as UTF-8
        rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
        assert list(rows[0]) == entity.SAMPLE_COLUMNS and rows[0]["title_a"].startswith("Книга")
        assert rows[0]["opac_a"] == entity.OPAC + str(900 + int(rows[0]["work_a"]))
        for row, mark in zip(rows, ["y", "Y", "n", "yes", ""]):
            row["one_book"] = mark
        with path.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=entity.SAMPLE_COLUMNS)
            w.writeheader()
            w.writerows(rows)
        assert entity.read_marks(str(path)) == (3, 1, 1)

    def test_precision_from_the_marks(self):
        s = entity.summarise(self._pairs())          # 60 one book, 40 doubtful grouped
        text = entity.precision_from_marks(s, 3, 1)
        # (60 + 40 x 0.75) / 100 = 0.900
        assert "precision 0.900" in text and "share 0.75" in text
        lo, hi = entity.wilson(3, 4)
        assert 0.30 < lo < 0.31 and 0.95 < hi < 0.96         # the Wilson interval of 3/4
        assert entity.precision_from_marks(s, 0, 0) == "no pairs marked y or n"


def test_marks_saved_with_semicolons_are_read(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("n;one_book;title_a\n1;y;Dune\n2;n;Emma\n3;;X\n", encoding="utf-8-sig")
    assert entity.read_marks(str(path)) == (1, 1, 1)
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no one_book column"):
        entity.read_marks(str(path))


class TestAsAListGroupsThem:
    def test_the_margin_and_joins_through_other_records(self):
        works = {1: _w(1, "Xanadu", "Ann Lee"), 2: _w(2, "Yonder", "Ann Lee"),
                 3: _w(3, "Zebra", "Ann Lee"),                       # 0.85 to 1, 0.83 to 2
                 4: _w(4, "Dune", "Frank Herbert"), 5: _w(5, "Dune: Deluxe Edition", "Frank Herbert"),
                 6: _w(6, "Duna", "Frank Herbert"),                  # 0.90 to 5, 0.70 to 4
                 7: _w(7, "Dune", "Other Person")}
        cos = _cos({(1, 2): 0.5, (1, 3): 0.85, (2, 3): 0.83, (4, 5): 0.8, (4, 6): 0.70,
                    (5, 6): 0.90, (4, 7): 0.5, (5, 7): 0.5, (6, 7): 0.5})
        P = entity.Pair
        pairs = [P(1, 3, "not-same"), P(4, 6, "translations"), P(5, 6, "translations"),
                 P(4, 7, "not-same")]
        entity.decide(pairs, works, cos, main)
        entity.list_decisions(pairs, works, cos, main)
        assert pairs[0].same == "text" and pairs[0].in_list is False     # 0.85 - 0.83 < margin
        assert pairs[1].same is None and pairs[1].in_list is True        # through "Dune: Deluxe"
        assert pairs[2].same == "text" and pairs[2].in_list is True
        assert pairs[3].same is None and pairs[3].in_list is False       # other author: rule only
        listed = entity.as_listed(pairs)
        assert [p.same for p in listed] == [None, "through", "text", None]

    def test_the_list_report_with_marks(self):
        P = entity.Pair
        pairs = ([P(i, i + 100, "editions", "rule", in_list=True) for i in range(6)]
                 + [P(10, 11, "not-same", "text", in_list=True), P(12, 13, "not-same", "text", in_list=False),
                    P(14, 15, "not-same", None, in_list=True)])
        marks = {(10, 11): True, (12, 13): False}
        text = entity.list_report(pairs, marks)
        assert "doubtful pairs joined pair by pair: 1; marked 1, 1 one book" in text
        assert "joined only through other records: 1; none marked, counted at the other group's share 1.00" in text
        assert "precision 1.000" in text                       # (6 + 2 x 1.0) / 8
        # With the through pair marked two books, each group counts at its own share.
        text = entity.list_report(pairs, {**marks, (14, 15): False})
        assert "joined only through other records: 1; marked 1, 0 one book" in text
        assert "precision 0.875" in text                       # (6 + 1 + 0) / 8
        assert "marked pairs the list keeps apart: 1 (1 of them two books)" in text


def test_a_through_sample_draws_only_pairs_joined_through_others():
    P = entity.Pair
    pairs = [P(1, 2, "not-same", "text", in_list=True), P(3, 4, "not-same", None, in_list=True),
             P(5, 6, "not-same", None, in_list=False), P(7, 8, "editions", None, in_list=True),
             P(9, 10, "not-same", None, in_list=True, chained=True)]
    assert [(p.a, p.b) for p in entity.draw_sample(pairs, 10, through=True)] == [(3, 4)]
    assert [(p.a, p.b) for p in entity.draw_sample(pairs, 10)] == [(1, 2)]


def test_a_fresh_sample_skips_marked_pairs_and_can_keep_to_the_list():
    P = entity.Pair
    pairs = [P(i, i + 1, "not-same", "text", in_list=(i % 2 == 0)) for i in range(0, 40, 2)]
    pairs += [P(i, i + 1, "not-same", "text", in_list=False) for i in range(41, 60, 2)]
    marked = {(0, 1), (2, 3)}
    got = entity.draw_sample(pairs, 100, seed=2, listed=True, skip=frozenset(marked))
    assert {(p.a, p.b) for p in got} == {(i, i + 1) for i in range(4, 40, 2)}
    assert entity.draw_sample(pairs, 5, seed=2) != entity.draw_sample(pairs, 5, seed=3)
