"""New books (item cold start): bookrs/evaluation/newbooks.py."""

import json

import numpy as np
import pytest

pytest.importorskip("scipy")

from bookrs.evaluation import newbooks  # noqa: E402
from bookrs.evaluation.thesis import Data  # noqa: E402


def _library(n_readers=200, genres=4, per_genre=25, per_reader=15, seed=1):
    """Readers who each rate one genre; book texts cluster by genre."""
    rng = np.random.default_rng(seed)
    centres = rng.normal(size=(genres, 16))
    vectors = np.concatenate([centres[g] + 0.2 * rng.normal(size=(per_genre, 16))
                              for g in range(genres)]).astype(np.float32)
    u, i, r = [], [], []
    for reader in range(n_readers):
        g = reader % genres
        books = rng.choice(np.arange(g * per_genre, (g + 1) * per_genre), size=per_reader,
                           replace=False)
        for b in sorted(books):
            u.append(reader)
            i.append(b)
            r.append(int(rng.choice([4, 5])))
    n = len(u)
    data = Data([f"p{k}" for k in range(n_readers)], np.arange(genres * per_genre),
                np.array(u), np.array(i), np.array(r), np.zeros(n, dtype=np.int8))
    return data, vectors


class TestPickNew:
    def test_a_share_of_the_books_with_a_vector(self):
        has = np.array([True] * 90 + [False] * 10)
        new = newbooks.pick_new(has, 0.1, np.random.default_rng(0))
        assert new.sum() == 9 and not new[90:].any()


class TestRun:
    def test_text_finds_new_books_that_random_does_not(self):
        data, vectors = _library()
        r = newbooks.run(data, vectors, 0.2, seed=7, max_readers=0)
        m = r["methods"]
        rnd = m["random (what ALS can do)"]
        sbert = m["SBERT, profile of every book rated (thesis)"]
        assert r["new_books"] == 20 and r["readers"] > 50
        # Texts cluster by genre and readers keep to one: the profile finds
        # the reader's genre among the new books; random does not.
        assert sbert["ndcg10"] > 2 * rnd["ndcg10"]
        assert sbert["trunc_r10"] > 0.8
        for s in m.values():
            for k in ("ndcg10", "trunc_r10", "hr10", "mrr", "p10"):
                assert 0 <= s[k] <= 1 + 1e-9
            assert s["p10"] <= s["ceiling"] + 1e-9
        c = next(c for c in r["comparisons"] if c["metric"] == "ndcg10"
                 and c["model"].startswith("SBERT, profile of every"))
        assert c["difference"] > 0 and c["better"] > c["worse"]
        assert c["p_adjusted"] >= c["p"]

    def test_ratings_on_new_books_never_reach_the_profile(self):
        """A reader whose every rating is on a new book has no profile left,
        so cannot be scored; every rating on a new book is counted hidden."""
        data, vectors = _library(n_readers=40)
        new = np.zeros(len(data.works), dtype=bool)
        new[:25] = True                                  # all of genre 0 is new
        r = newbooks.run(data, vectors, 0.0, seed=7, max_readers=0, new=new)
        assert r["hidden_ratings"] == int(new[data.i].sum())
        # Genre-0 readers rated only genre-0 books: nothing left to profile.
        assert r["eligible_readers"] == 0 and r["readers"] == 0

    def test_the_report(self):
        data, vectors = _library()
        r = newbooks.run(data, vectors, 0.2, seed=7, max_readers=0)
        text = newbooks.report(["header"], r)
        for words in ("20 new books", "Ranking the new books", "Against random",
                      "SBERT, profile of books liked", "ALS has no factors"):
            assert words in text, words
        json.dumps(r, default=float)


class TestTheWholeRun:
    def test_from_the_database(self, tmp_path, capsys, monkeypatch):
        from test_evaluation_revised import DATABASE_URL, planted_library

        conn, sid = planted_library(per_reader=14)
        conn.close()
        monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
        out = tmp_path / "newbooks.json"
        assert newbooks.main(["--source-id", str(sid), "--readers", "0", "--share", "0.2",
                              "--json", str(out)]) == 0
        text = capsys.readouterr().out
        assert "New books (item cold start)" in text and "Against random" in text
        result = json.loads(out.read_text())
        m = result["methods"]
        assert (m["SBERT, profile of every book rated (thesis)"]["ndcg10"]
                > 2 * m["random (what ALS can do)"]["ndcg10"])
