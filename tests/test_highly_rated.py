"""Highly rated in this library: the thesis's "Trending" section.

What must hold: the thesis's score and threshold, one book per author by
the whole name (not the first word, as the thesis's code did), a pool of
200, and a different but reproducible 100 every ten minutes, best first.
"""

import math

import pytest

np = pytest.importorskip("numpy")

from bookrs.recommend import highly_rated as hr


def test_mean_and_count_per_book():
    ids, means, counts = hr.per_work(np.array([7, 7, 9, 7]), np.array([5, 3, 4, 4]))
    assert ids.tolist() == [7, 9]
    assert means.tolist() == pytest.approx([4.0, 4.0])
    assert counts.tolist() == [3, 1]


def test_the_thesiss_score_and_threshold():
    ids = np.array([1, 2, 3])
    means = np.array([4.5, 4.9, 4.0])
    counts = np.array([5000, 999, 200000])
    pool = hr.build_pool(ids, means, counts, {})
    assert [e.work_id for e in pool] == [3, 1]          # 999 ratings: not considered
    assert pool[0].score == pytest.approx(4.0 * math.log1p(200000))
    assert pool[1].score == pytest.approx(4.5 * math.log1p(5000))


def test_one_book_per_author_by_the_whole_name():
    ids = np.array([1, 2, 3, 4])
    means = np.array([4.5, 4.4, 4.3, 4.2])
    counts = np.array([10000] * 4)
    authors = {1: hr.name_key("Stephen King"), 2: hr.name_key("Stephen Hawking"),
               3: hr.name_key("Stephen  King"), 4: hr.name_key("J. K. Rowling")}
    pool = hr.build_pool(ids, means, counts, authors)
    # The thesis kept the first word, so Hawking would have been dropped as
    # a second "stephen"; the same King twice is still one author.
    assert [e.work_id for e in pool] == [1, 2, 4]
    assert hr.name_key("J.K. Rowling") == hr.name_key("J. K. Rowling")
    assert hr.name_key("Théophile Gautier") == hr.name_key("Theophile Gautier")


def test_a_book_with_no_author_is_its_own():
    pool = hr.build_pool(np.array([1, 2]), np.array([4.0, 4.0]), np.array([2000, 3000]), {})
    assert {e.work_id for e in pool} == {1, 2}


def test_the_pool_holds_two_hundred():
    n = 500
    pool = hr.build_pool(np.arange(n), np.linspace(3, 5, n), np.full(n, 5000),
                         {i: f"author{i}" for i in range(n)})
    assert len(pool) == hr.POOL_SIZE
    assert pool[0].work_id == n - 1                     # the best mean first


def test_a_different_hundred_every_ten_minutes_best_first():
    n = 200
    pool = hr.build_pool(np.arange(n), np.linspace(3, 5, n), np.full(n, 5000),
                         {i: f"a{i}" for i in range(n)})
    one = hr.rotation(pool, 1000)
    again = hr.rotation(pool, 1000)
    other = hr.rotation(pool, 1001)
    assert len(one) == hr.SHOWN
    assert [e.work_id for e in one] == [e.work_id for e in again]      # same window, same list
    assert [e.work_id for e in one] != [e.work_id for e in other]      # next window, another
    assert [e.score for e in one] == sorted((e.score for e in one), reverse=True)
    assert hr.window_of(600 * 1000 + 599) == 1000 and hr.window_of(600 * 1001) == 1001


def test_the_rotation_draws_as_the_thesis_does():
    # The thesis: np.random.RandomState(window).choice(len(pool), size, replace=False),
    # then sorted by score.
    pool = hr.build_pool(np.arange(200), np.linspace(3, 5, 200), np.full(200, 5000),
                         {i: f"a{i}" for i in range(200)})
    window = 2_950_000
    idx = np.random.RandomState(window).choice(200, size=100, replace=False)
    expected = sorted((pool[i] for i in idx), key=lambda e: -e.score)
    assert [e.work_id for e in hr.rotation(pool, window)] == [e.work_id for e in expected]


def test_a_small_pool_is_shown_whole():
    pool = hr.build_pool(np.arange(5), np.full(5, 4.0), np.arange(1000, 1005), {})
    assert len(hr.rotation(pool, 3)) == 5
    assert hr.rotation([], 3) == []


# -- stored at the refit, served by the API -----------------------------------

import os

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def stored():
    psycopg = pytest.importorskip("psycopg")
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = {}
        # title, author, mean stars, ratings
        for j, (title, author, mean, n) in enumerate([
                ("It", "Stephen King", 4.0, 3000), ("Misery", "Stephen King", 4.5, 2000),
                ("A Brief History of Time", "Stephen Hawking", 4.2, 1500),
                ("Rare gem", "Ann Author", 5.0, 999), ("Gone", "Gone Author", 4.9, 5000)]):
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                (sid, str(j), title, [author])).fetchone()[0]
            conn.execute("INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                         "factoriser_version, n_patrons) VALUES (%s, '{1,0}', '{1,0}', 2, 2, %s)",
                         (wid, n))
            ids[title] = (wid, mean, n)
        w = np.concatenate([np.full(n, wid) for wid, _, n in ids.values()])
        r = np.concatenate([np.full(n, mean) for _, mean, n in ids.values()])
        with conn.cursor() as cur:
            kept = hr.store(cur, sid, w, r)
        conn.execute("UPDATE works SET deleted_at = now() WHERE id = %s", (ids["Gone"][0],))
        conn.commit()
    return sid, ids, kept


def test_the_refit_stores_the_pool(stored):
    psycopg = pytest.importorskip("psycopg")
    sid, ids, kept = stored
    # It and Misery are one author; Rare gem has 999 ratings.
    assert kept == 3
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        rows = conn.execute("SELECT work_id, n_ratings FROM highly_rated WHERE source_id = %s "
                            "ORDER BY score DESC", (sid,)).fetchall()
    assert [r[0] for r in rows] == [ids["Gone"][0], ids["Misery"][0],
                                    ids["A Brief History of Time"][0]]


def test_the_route_serves_it_with_each_books_rating(stored, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    sid, ids, _ = stored
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    from bookrs.api import main
    main._spaces = main._SpaceCache()
    with TestClient(main.app) as c:
        got = c.get("/works/highly-rated", params={"source_id": sid, "limit": 10}).json()
    # A book withdrawn from the catalogue is not shown.
    assert [w["title"] for w in got["results"]] == ["Misery", "A Brief History of Time"]
    assert got["results"][0]["mean_rating"] == 4.5 and got["results"][0]["n_ratings"] == 2000
    assert got["window_seconds"] == 600 and got["has_more"] is False


def test_the_route_says_so_before_the_first_refit(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    pytest.importorskip("fastapi")
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    from fastapi.testclient import TestClient
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        conn.commit()
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    from bookrs.api import main
    with TestClient(main.app) as c:
        assert c.get("/works/highly-rated", params={"source_id": sid}).status_code == 503


def test_the_rebuild_command_matches_the_refit(stored, monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    sid, ids, _ = stored
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        before = conn.execute("SELECT work_id, score FROM highly_rated WHERE source_id = %s "
                              "ORDER BY work_id", (sid,)).fetchall()
        # The command averages the stored ratings: give each book its ratings.
        for wid, mean, n in ids.values():
            fives = int(round((mean - 4) * n))          # 4s and 5s that average ``mean``
            stars = [5] * fives + [4] * (n - fives)
            conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                         "SELECT %s, 'p' || g, %s, s FROM unnest(%s::int[]) WITH ORDINALITY AS t(s, g)",
                         (sid, wid, stars))
        conn.commit()
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    assert hr.main(["--source-id", str(sid)]) == 0
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        after = conn.execute("SELECT work_id, score FROM highly_rated WHERE source_id = %s "
                             "ORDER BY work_id", (sid,)).fetchall()
    assert [r[0] for r in after] == [r[0] for r in before]
    assert [r[1] for r in after] == pytest.approx([r[1] for r in before], rel=1e-4)
