"""The revised evaluation (bookrs/evaluation/revised.py).

The arithmetic on cases done by hand; then the whole run against a small
library in the test database with a structure planted in it (readers
who read one genre, texts that cluster by genre), where every measure
has a direction it must point in.
"""

import json
import os

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

from bookrs.evaluation import revised  # noqa: E402
from bookrs.evaluation.revised import (  # noqa: E402
    beyond, genre_match, heldout, loo_rank, reader_genres, similar_books,
)


class TestHeldOut:
    def test_a_case_done_by_hand(self):
        # 12 books; held out: 3 and 7. Ranked: 5, 7, 0, 1, 2, 4, 6, 8, 9, 10 | 3, 11.
        top = np.array([[5, 7, 0, 1, 2, 4, 6, 8, 9, 10, 3, 11]])
        rel = np.zeros((1, 12), dtype=bool)
        rel[0, [3, 7]] = True
        s = {k: float(v[0]) for k, v in heldout(top, rel).items()}
        assert s["p10"] == pytest.approx(0.1)
        assert s["ceiling"] == pytest.approx(0.2)        # two books: at best 2 of 10
        assert s["r10"] == pytest.approx(0.5)
        assert s["trunc_r10"] == pytest.approx(0.5)      # 1 of min(10, 2)
        assert s["map10"] == pytest.approx((1 / 2) / 2)  # P@2 = 1/2 at the one hit, over 2
        assert s["mrr"] == pytest.approx(0.5)
        assert s["hr10"] == 1.0
        ideal = 1 / np.log2(2) + 1 / np.log2(3)
        assert s["ndcg10"] == pytest.approx((1 / np.log2(3)) / ideal)

    def test_a_perfect_list_reaches_the_ceiling_and_one_on_the_rest(self):
        top = np.array([[2, 4, 0, 1, 3, 5, 6, 7, 8, 9, 10, 11]])
        rel = np.zeros((1, 12), dtype=bool)
        rel[0, [2, 4]] = True
        s = {k: float(v[0]) for k, v in heldout(top, rel).items()}
        assert s["p10"] == pytest.approx(s["ceiling"]) == pytest.approx(0.2)
        for k in ("trunc_r10", "map10", "mrr", "ndcg10", "hr10", "r10"):
            assert s[k] == pytest.approx(1.0), k

    def test_at_twenty_and_graded(self):
        # 25 books; liked held out: 3 (5 stars) and 15 (4 stars). Ranked 0..24 in order.
        top = np.array([np.arange(25)])
        gain = np.zeros((1, 25), dtype=np.float32)
        gain[0, 3], gain[0, 15] = 3.0, 1.0
        s = {k: float(v[0]) for k, v in heldout(top, gain > 0, gain).items()}
        assert s["trunc_r10"] == pytest.approx(0.5)      # only book 3 in the top 10
        assert s["trunc_r20"] == pytest.approx(1.0)      # both in the top 20
        d = 1 / np.log2(np.arange(2, 22))
        assert s["ndcg20"] == pytest.approx((d[3] + d[15]) / (d[0] + d[1]))
        # graded: 3 * d[3] got, against 3 * d[0] + 1 * d[1] at best
        assert s["gndcg10"] == pytest.approx(3 * d[3] / (3 * d[0] + d[1]))

    def test_graded_prefers_the_five_star_book_first(self):
        gain = np.zeros((1, 12), dtype=np.float32)
        gain[0, 0], gain[0, 1] = 1.0, 3.0
        five_first = heldout(np.array([[1, 0, *range(2, 12)]]), gain > 0, gain)["gndcg10"][0]
        four_first = heldout(np.array([[0, 1, *range(2, 12)]]), gain > 0, gain)["gndcg10"][0]
        assert five_first == pytest.approx(1.0) and four_first < five_first

    def test_readers_without_a_relevant_book_are_left_out(self):
        top = np.tile(np.arange(12), (2, 1))
        rel = np.zeros((2, 12), dtype=bool)
        rel[1, 0] = True
        assert len(heldout(top, rel)["p10"]) == 1


class TestLeaveOneOut:
    def test_rank_counts_only_candidates(self):
        scores = np.array([[5.0, 4.0, 3.0, -np.inf, 2.0]])   # book 3 rated in training
        exclude = np.array([[True, False, False, False, False]])   # 0: another held-out book
        # target 2: only book 1 (4.0) is a candidate above it
        assert loo_rank(scores, np.array([2]), exclude).tolist() == [1]

    def test_no_target(self):
        assert loo_rank(np.zeros((1, 3)), np.array([-1]), np.zeros((1, 3), bool)).tolist() == [-1]


class TestGenres:
    def test_the_readers_own_genres(self):
        genre = np.array([0, 0, 0, 1, 1, 2, -1])
        own = reader_genres([np.array([0, 1, 2, 3]), np.array([5, 6])], genre, 3)
        # 0 is 75% and 1 is 25% of the first reader's books: both theirs
        assert own[0].tolist() == [0, 1]
        assert own[1].tolist() == [2]

    def test_match_against_random(self):
        genre = np.array([0, 0, 1, 1])
        share = np.array([0.5, 0.5])
        match, random, n = genre_match(np.array([[0, 1, 2, 3]]), [np.array([0])], genre, share)
        assert (match, random, n) == (0.5, 0.5, 1)


class TestBeyond:
    def test_coverage_head_and_genres(self):
        popularity = np.arange(20, 0, -1, dtype=np.float32)     # book 0 most rated
        genre = np.repeat(np.arange(4), 5)
        top10 = np.array([np.arange(10), np.arange(10)])        # the same 10 twice
        b = beyond(top10, popularity, 100, genre, None)
        assert b["coverage"] == pytest.approx(10 / 20)
        assert b["outside_head"] == pytest.approx(6 / 10)       # head: books 0 to 3
        assert b["gini"] == pytest.approx(0.5)                  # half shown equally, half never
        assert b["genres_per_list"] == pytest.approx(2)
        assert "diversity" not in b

    def test_gini_is_zero_when_every_book_is_shown_equally(self):
        top10 = np.array([np.arange(10), np.arange(10, 20)])
        b = beyond(top10, np.ones(20, np.float32), 2, np.zeros(20, int), None)
        assert b["gini"] == pytest.approx(0.0, abs=1e-9)

    def test_identical_texts_have_no_diversity(self):
        unit = np.tile([[1.0, 0.0]], (12, 1)).astype(np.float32)
        b = beyond(np.array([np.arange(10)]), np.ones(12, np.float32), 10,
                   np.zeros(12, int), unit)
        assert b["diversity"] == pytest.approx(0.0, abs=1e-6)


class TestSimilarBooks:
    def test_texts_that_cluster_by_genre_agree(self):
        rng = np.random.default_rng(0)
        genre = np.repeat(np.arange(4), 25)
        centres = rng.normal(size=(4, 16))
        vectors = centres[genre] + 0.1 * rng.normal(size=(100, 16))
        unit = (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).astype(np.float32)
        noise = rng.normal(size=(100, 8)).astype(np.float32)
        noise /= np.linalg.norm(noise, axis=1, keepdims=True)
        s = similar_books(np.arange(0, 100, 5), unit, noise, genre)
        assert s["meaning"]["agreement10"] > 0.95
        assert s["meaning"]["random"] == pytest.approx(0.25)
        assert s["ALS"]["agreement10"] < 0.6               # random factors know no genre


class TestBaselines:
    X = None

    def _readers(self):
        from scipy.sparse import csr_matrix
        # two groups of readers, books 0-4 and 5-9
        rows, cols = [], []
        for r in range(40):
            for b in range(5):
                if (r + b) % 4:
                    rows.append(r)
                    cols.append(b + (5 if r % 2 else 0))
        return csr_matrix((np.ones(len(rows), np.float32), (rows, cols)), shape=(40, 10))

    def test_ease_is_the_closed_form(self):
        from bookrs.evaluation.baselines import ease, gram

        X = self._readers()
        G = gram(X)
        B = ease(G, 5.0)
        assert np.allclose(np.diag(B), 0.0)
        # Steck's B minimises ||X - XB||^2 + lambda ||B||^2 with diag(B) = 0:
        # off the diagonal, (G + lambda I) B = G + a diagonal matrix.
        R = (G + 5.0 * np.eye(10)) @ B.astype(np.float64) - G
        off = R - np.diag(np.diag(R))
        assert np.allclose(off, 0.0, atol=1e-3)

    def test_ease_and_knn_recommend_within_the_group(self):
        from bookrs.evaluation.baselines import ease, gram, item_knn

        X = self._readers()
        G = gram(X)
        x = X[0].toarray()[0]                      # a reader of books 0-4
        for M in (ease(G, 5.0), item_knn(G, 3)):
            s = x @ M
            s[x > 0] = -np.inf
            assert int(np.argmax(s)) < 5

    def test_the_grid_grows_when_the_best_is_its_largest(self):
        from bookrs.evaluation import baselines

        X = self._readers()
        # a validation score that keeps rising with lambda
        seen = []

        def score(M):
            seen.append(M)
            return float(len(seen))

        best, tried, edge = baselines.tune("EASE^R", X, score, grid=(1.0, 2.0))
        assert [v for v, _ in tried] == [1.0, 2.0, 8.0, 32.0, 128.0]
        assert best == 128.0 and edge

    def test_knn_keeps_k_neighbours(self):
        from bookrs.evaluation.baselines import gram, item_knn

        S = item_knn(gram(self._readers()), 3)
        assert ((S != 0).sum(axis=1) <= 3).all() and np.allclose(np.diag(S), 0.0)


class TestPaired:
    def test_differences_effect_and_wins(self):
        from bookrs.evaluation.stats import paired

        a = np.array([0.5, 0.6, 0.4, 0.5, 0.7])
        b = np.array([0.4, 0.6, 0.3, 0.5, 0.5])
        r = paired(a, b)
        d = a - b
        assert r["difference"] == pytest.approx(d.mean())
        assert r["d"] == pytest.approx(d.mean() / d.std(ddof=1))
        assert (r["better"], r["same"], r["worse"]) == (0.6, 0.4, 0.0)
        assert 0 < r["p"] < 1 and r["ci95"] > 0

    def test_benjamini_hochberg(self):
        from bookrs.evaluation.stats import benjamini_hochberg

        got = benjamini_hochberg([0.01, 0.04, 0.03, 0.20])
        # sorted 0.01, 0.03, 0.04, 0.20 -> 0.04, 0.0533, 0.0533, 0.20
        assert got == pytest.approx([0.04, 0.04 * 4 / 3, 0.04 * 4 / 3, 0.20])


# -- the whole run, on a library with a structure planted in it --------------

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def planted_library(per_reader: int = 14, n_readers: int = 400):
    """A library with a structure planted in it: four genres of thirty
    books, texts that cluster by genre, and readers who each rate books
    of one genre only. Returns (connection, source id), or skips."""
    psycopg = pytest.importorskip("psycopg")
    pytest.importorskip("implicit")
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    rng = np.random.default_rng(3)
    genres, per_genre = 4, 30
    conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
    sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                       "RETURNING id").fetchone()[0]
    centres = rng.normal(size=(genres, 16))
    works = []
    for g in range(genres):
        for b in range(per_genre):
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, content_hash, "
                "items_hash) VALUES (%s, %s, %s, 'c', 'i') RETURNING id",
                (sid, f"{g}-{b}", f"book {g}-{b}")).fetchone()[0]
            conn.execute("INSERT INTO items (work_id, barcode, collection) "
                         "VALUES (%s, %s, %s)", (wid, f"B{wid}", f"G{g}"))
            v = centres[g] + 0.2 * rng.normal(size=16)
            v = (v / np.linalg.norm(v)).astype(np.float32)
            conn.execute("INSERT INTO embeddings (work_id, vector, dimensions, model, "
                         "embedder_version, source_hash) VALUES (%s, %s, 16, 'm', 1, 'h')",
                         (wid, v.tolist()))
            works.append((wid, g))
    by_genre = {g: [w for w, gg in works if gg == g] for g in range(genres)}
    with conn.cursor() as cur:
        with cur.copy("COPY ratings (source_id, patron_ref, work_id, rating, reviewed) "
                      "FROM STDIN") as cp:
            for reader in range(n_readers):
                g = reader % genres
                for w in rng.choice(by_genre[g], size=per_reader, replace=False):
                    cp.write_row((sid, f"p{reader:04d}", int(w),
                                  int(rng.choice([3, 4, 5])), False))
    conn.commit()
    return conn, sid


@pytest.fixture
def library():
    conn, sid = planted_library()
    yield sid
    conn.close()


def test_the_whole_run(library, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    out_json = tmp_path / "revised.json"
    assert revised.main(["--source-id", str(library), "--readers", "0", "--factors", "16",
                         "--similar-books", "40", "--json", str(out_json)]) == 0
    text = capsys.readouterr().out
    for section in ("1. Main score", "Each model against ALS", "2. Supporting measures",
                    "the thesis's definition", "3. Leave one out", "4. Popular and less-known",
                    "5. Genre match", "6. Beyond accuracy", "7. Similar books",
                    "8. Baseline tuning"):
        assert section in text, section

    result = json.loads(out_json.read_text())
    m = {x["name"]: x for x in result["methods"]}
    als, pop, content = m["ALS"], m["most-rated books"], m["content (SBERT profile)"]
    hybrid = m["hybrid, alpha 0.1"]
    for x in m.values():
        h = x["heldout_liked"]
        assert 0 < h["ceiling"] <= 1 and h["p10"] <= h["ceiling"] + 1e-9
        for k in ("trunc_r10", "trunc_r20", "ndcg10", "ndcg20", "gndcg10"):
            assert 0 <= h[k] <= 1 + 1e-9, k
        assert h["trunc_r20"] >= h["trunc_r10"] - 1e-9
    # The baselines are tuned, run, and know the genres as ALS does.
    knn = next(x for name, x in m.items() if name.startswith("item-KNN"))
    ease_ = next(x for name, x in m.items() if name.startswith("EASE^R"))
    for b in (knn, ease_):
        assert b["heldout_liked"]["ndcg10"] > 2 * pop["heldout_liked"]["ndcg10"]
    assert set(result["tuning"]) == {"item-KNN", "EASE^R"}
    # Every other model compared with ALS, on both main metrics, p adjusted.
    comps = result["comparisons"]
    assert len(comps) == 2 * (len(m) - 1)
    assert all(c["p_adjusted"] >= c["p"] - 1e-12 for c in comps)
    pop_vs = next(c for c in comps if c["model"] == "most-rated books"
                  and c["metric"] == "ndcg10")
    assert pop_vs["difference"] < 0 and pop_vs["worse"] > pop_vs["better"]
    assert set(als["head_tail"]) == {"head", "tail"}
    # Readers read one genre: ALS and content must find it, popularity cannot.
    assert als["heldout_liked"]["p10"] > 2 * pop["heldout_liked"]["p10"]
    assert als["loo"]["hr10"] > pop["loo"]["hr10"]
    assert als["genre"]["match"] > 0.9 > 2 * als["genre"]["random"]
    assert content["genre"]["match"] > 0.9
    assert hybrid["heldout_liked"]["readers"] == als["heldout_liked"]["readers"]
    # The most-rated list is the same for everyone: it covers least.
    assert pop["beyond"]["coverage"] < als["beyond"]["coverage"]
    s = result["similar"]
    assert s["meaning"]["agreement10"] > 0.9 > 2 * s["meaning"]["random"]
    assert {"blend 0.7 meaning + 0.3 ALS (the API's)", "blend 0.5 meaning + 0.5 ALS",
            "blend 0.3 meaning + 0.7 ALS"} <= set(s)
