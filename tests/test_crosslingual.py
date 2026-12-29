"""The cross-language test: where a translation ranks among every record.

What must hold: ranks are counted against the whole catalogue, the
query itself and the book's other records are left out, both directions
of a translation are scored, and an Open Library edition is asked to
find its UCSD original (not the other way round).
"""

import pytest

np = pytest.importorskip("numpy")

from bookrs.evaluation import crosslingual as X


def unit(rows):
    a = np.asarray(rows, dtype=np.float32)
    return a / np.linalg.norm(a, axis=1, keepdims=True)


def test_rank_counts_every_record_that_scores_higher():
    v = unit([[1, 0], [0.9, 0.1], [0.8, 0.2], [0, 1]])
    # Query row 0: row 1 is closest, then 2, then 3.
    ranks = X.rank_targets(v, np.array([0, 0, 0]), np.array([1, 2, 3]),
                           [np.array([0]), np.array([0]), np.array([0])])
    assert ranks.tolist() == [1, 2, 3]


def test_the_books_other_records_are_left_out():
    v = unit([[1, 0], [0.99, 0.01], [0.8, 0.2]])
    # Row 1 is another edition of the same book: it must not push the target down.
    with_it = X.rank_targets(v, np.array([0]), np.array([2]), [np.array([0])])
    without = X.rank_targets(v, np.array([0]), np.array([2]), [np.array([0, 1])])
    assert with_it.tolist() == [2] and without.tolist() == [1]


def test_ranks_in_chunks_equal_ranks_at_once():
    rng = np.random.default_rng(0)
    v = unit(rng.normal(size=(500, 8)))
    q = rng.integers(0, 500, size=40)
    t = (q + 1) % 500
    ex = [np.array([x]) for x in q]
    assert np.array_equal(X.rank_targets(v, q, t, ex, chunk=7), X.rank_targets(v, q, t, ex, chunk=128))


def test_summary():
    s = X.summary(np.array([1, 5, 50, 500]))
    assert s["queries"] == 4 and s["top1"] == 0.25 and s["top10"] == 0.5 and s["top100"] == 0.75
    assert s["mrr"] == pytest.approx((1 + 1 / 5 + 1 / 50 + 1 / 500) / 4)
    assert s["median_rank"] == 27.5
    assert X.summary(np.array([], dtype=np.int64)) == {"queries": 0}


def test_the_report_names_languages_and_groups_the_small_ones():
    r = {"records": 1000, "model": "m",
         "kinds": {k: X.summary(np.array([1, 2, 30])) for k in X.KINDS},
         "languages": {"fre": X.summary(np.arange(1, 31)), "khm": X.summary(np.array([1]))}}
    text = X.report(r)
    assert "French" in text and "1 more languages" in text and "khm" in text
    assert "translations" in text and "to the UCSD original" in text


def test_a_run_against_the_database():
    import os
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    # Records 1 (French) and 2 (German) are one work; 3 is its UCSD original;
    # 4 and 5 are other books. Vectors put 2 nearest 1, then 3, then the others.
    vec = {1: [1, 0, 0], 2: [0.95, 0.3, 0], 3: [0.9, 0, 0.4], 4: [0, 1, 0], 5: [0, 0, 1]}
    key = [{"biblionumber": "1", "side": "ol", "work_key": "W1", "lang": "fre"},
           {"biblionumber": "2", "side": "ol", "work_key": "W1", "lang": "ger"},
           {"biblionumber": "3", "side": "ucsd", "work_key": "W1", "lang": ""}]
    with psycopg.connect(url) as conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        for rec, v in vec.items():
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                "items_hash) VALUES (%s, %s, 'T', '{A}', 'c', 'i') RETURNING id",
                (sid, str(rec))).fetchone()[0]
            conn.execute("INSERT INTO embeddings (work_id, vector, dimensions, model, "
                         "embedder_version, source_hash) VALUES (%s, %s, 3, 'm', 3, 'c')", (wid, [float(x) for x in v]))
        conn.commit()
        r = X.run(conn, sid, key)
    assert r["records"] == 5
    tr = r["kinds"]["translations"]
    # French -> German and German -> French: each finds the other first,
    # the UCSD record being the same book and left out.
    assert tr["queries"] == 2 and tr["top1"] == 1.0
    # Each Open Library edition looks for the UCSD original: 2 queries, never the reverse.
    up = r["kinds"]["ucsd-other"]
    assert up["queries"] == 2 and up["top1"] == 1.0
    assert set(r["languages"]) == {"fre", "ger"}
