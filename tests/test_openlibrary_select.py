"""tools/openlibrary_select.py: which candidates go into the library.

The detector is replaced by a lookup on the description text, so each case
says exactly which language a description is "in".
"""

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import openlibrary_select as ols  # noqa: E402


def _cand(*rows):
    """rows: (edition_key, work_key, lang, description-language)."""
    return pd.DataFrame([{"edition_key": e, "work_key": w, "lang": lang,
                          "title": e, "description": f"text in {said}"}
                         for e, w, lang, said in rows])


def _detect(text: str) -> str:
    return text.removeprefix("text in ")


NO_LINKS = pd.DataFrame({"work_key": [], "ucsd_book_id": []})


def _keys(sel):
    return sorted(sel["edition_key"])


class TestOwnLanguage:
    def test_a_description_in_another_language_is_left_out(self):
        sel = ols.select(_cand(("e1", "w1", "spa", "es"), ("e2", "w2", "spa", "en")),
                         NO_LINKS, _detect)
        assert _keys(sel) == ["e1"]
        assert sel.iloc[0]["detected"] == "es"

    def test_both_chinese_scripts_count_as_chinese(self):
        sel = ols.select(_cand(("e1", "w1", "chi", "zh-cn"), ("e2", "w2", "chi", "zh-tw")),
                         NO_LINKS, _detect)
        assert _keys(sel) == ["e1", "e2"]

    def test_malay_is_read_as_indonesian(self):
        sel = ols.select(_cand(("e1", "w1", "may", "id")), NO_LINKS, _detect)
        assert _keys(sel) == ["e1"]

    def test_norwegian_under_either_code_is_one_language(self):
        sel = ols.select(_cand(("e1", "w1", "nob", "no"), ("e2", "w2", "nor", "no")),
                         NO_LINKS, _detect, cap=1)
        assert len(sel) == 1 and set(sel["lang"]) == {"nor"}

    def test_a_language_the_detector_cannot_check_is_left_out(self):
        sel = ols.select(_cand(("e1", "w1", "arm", "hy"), ("e2", "w2", "spa", "es")),
                         NO_LINKS, _detect)
        assert _keys(sel) == ["e2"]


class TestQuota:
    def test_no_language_passes_its_cap(self):
        rows = [(f"e{i}", f"w{i}", "fre", "fr") for i in range(10)]
        rows += [(f"g{i}", f"x{i}", "ger", "de") for i in range(3)]
        sel = ols.select(_cand(*rows), NO_LINKS, _detect, cap=4)
        assert sel["lang"].value_counts().to_dict() == {"fre": 4, "ger": 3}

    def test_no_work_passes_its_editions(self):
        rows = [(f"e{i}", "w1", "fre", "fr") for i in range(5)]
        sel = ols.select(_cand(*rows), NO_LINKS, _detect, cap=10, per_work=3)
        assert len(sel) == 3

    def test_a_rejected_edition_does_not_use_up_the_quota(self):
        rows = [("e1", "w1", "fre", "en"), ("e2", "w2", "fre", "fr"), ("e3", "w3", "fre", "fr")]
        sel = ols.select(_cand(*rows), NO_LINKS, _detect, cap=2)
        assert _keys(sel) == ["e2", "e3"]

    def test_a_rerun_chooses_the_same_books(self):
        rows = [(f"e{i}", f"w{i % 7}", "ita", "it") for i in range(30)]
        a = ols.select(_cand(*rows), NO_LINKS, _detect, cap=5)
        b = ols.select(_cand(*reversed(rows)), NO_LINKS, _detect, cap=5)
        assert _keys(a) == _keys(b)


class TestEntityResolutionCasesComeFirst:
    def test_a_translation_pair_is_taken_on_both_sides(self):
        # w1 has a Spanish and an English edition; twenty other English works
        # compete for an English quota of one. The pair's English side wins.
        rows = [("es1", "w1", "spa", "es"), ("en1", "w1", "eng", "en")]
        rows += [(f"en{i}", f"o{i}", "eng", "en") for i in range(2, 22)]
        sel = ols.select(_cand(*rows), NO_LINKS, _detect, cap=1, case_share=1)
        assert _keys(sel) == ["en1", "es1"]
        assert set(sel["reason"]) == {"translation"}

    def test_a_ucsd_book_comes_before_a_plain_one(self):
        rows = [(f"e{i}", f"w{i}", "dut", "nl") for i in range(20)]
        links = pd.DataFrame({"work_key": ["w13"], "ucsd_book_id": ["g42"]})
        sel = ols.select(_cand(*rows), links, _detect, cap=1, case_share=1)
        assert _keys(sel) == ["e13"]
        assert sel.iloc[0]["reason"] == "ucsd" and list(sel.iloc[0]["ucsd_book_ids"]) == ["g42"]

    def test_a_work_with_several_editions_comes_before_a_single_one(self):
        rows = [(f"s{i}", f"w{i}", "por", "pt") for i in range(20)]
        rows += [("m1", "wm", "por", "pt"), ("m2", "wm", "por", "pt")]
        sel = ols.select(_cand(*rows), NO_LINKS, _detect, cap=2, case_share=1)
        assert _keys(sel) == ["m1", "m2"]
        assert set(sel["reason"]) == {"editions"}


class TestNewWorksKeepTheirShare:
    LINKS = pd.DataFrame({"work_key": [f"u{i}" for i in range(10)],
                          "ucsd_book_id": [f"g{i}" for i in range(10)]})

    def test_cases_fill_only_their_share(self):
        rows = [(f"c{i}", f"u{i}", "eng", "en") for i in range(10)]
        rows += [(f"n{i}", f"w{i}", "eng", "en") for i in range(10)]
        sel = ols.select(_cand(*rows), self.LINKS, _detect, cap=4)
        assert sel["reason"].value_counts().to_dict() == {"ucsd": 2, "rest": 2}

    def test_without_new_works_the_cases_fill_the_quota(self):
        rows = [(f"c{i}", f"u{i}", "eng", "en") for i in range(10)]
        rows += [("n1", "w1", "eng", "en")]
        sel = ols.select(_cand(*rows), self.LINKS, _detect, cap=4)
        assert sel["reason"].value_counts().to_dict() == {"ucsd": 3, "rest": 1}
        assert sel["work_key"].is_unique


def test_summary_counts_per_language():
    rows = [("es1", "w1", "spa", "es"), ("en1", "w1", "eng", "en"),
            ("es2", "w2", "spa", "es"), ("es3", "w2", "spa", "es")]
    links = pd.DataFrame({"work_key": ["w2"], "ucsd_book_id": ["g1"]})
    s = ols.summary(ols.select(_cand(*rows), links, _detect)).set_index("lang")
    assert s.loc["spa"].to_dict() == {"editions": 3, "works": 2, "multi": 1, "translated": 1, "ucsd": 1}
    assert s.loc["eng"].to_dict() == {"editions": 1, "works": 1, "multi": 0, "translated": 1, "ucsd": 0}


def test_every_checked_language_is_a_model_language():
    import openlibrary_candidates as olc
    assert set(ols.DETECTED_AS) | ols.UNCHECKABLE <= set(olc.LANGUAGES)
    assert not set(ols.DETECTED_AS) & ols.UNCHECKABLE
