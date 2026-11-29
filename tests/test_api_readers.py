"""/patrons/me/readers-like-you: books liked by the readers closest in taste.

A library of three groups of readers, each rating its own eight books,
refitted as the scheduler does; then a patron who rated six books of the
second group asks. Their closest readers are that group's, so what is
listed is the rest of that group's books, each with how many of those
readers liked it.
"""

import os

import pytest

np = pytest.importorskip("numpy")
psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("implicit")

from fastapi.testclient import TestClient

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TOKEN = "shared-between-koha-and-bookrs"
REF = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def library():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    from bookrs.recommend.als import ALSParams
    from bookrs.recommend.pipeline import factorise

    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        works = [conn.execute(
            "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
            "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
            (sid, str(j), f"Book {j}", [f"Author {j}"])).fetchone()[0] for j in range(24)]
        rng = np.random.default_rng(5)
        for patron in range(150):
            group = patron % 3
            for w in rng.choice(8, size=6, replace=False) + group * 8:
                conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                             "VALUES (%s, %s, %s, %s)",
                             (sid, f"p{patron}", works[int(w)], int(rng.integers(4, 6))))
        conn.commit()
        factorise(conn, ALSParams(factors=8, iterations=10), sid, signal="ratings")
        for w in works[8:14]:
            conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                         "VALUES (%s, %s, %s, 5)", (sid, REF, w))
        conn.commit()
    return sid, works


@pytest.fixture
def client(library, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("BOOKRS_SERVICE_TOKEN", TOKEN)
    from bookrs.api import main
    main._spaces = main._SpaceCache()
    main._readers = main._ReaderCache()
    with TestClient(main.app) as c:
        yield c


def _get(client, sid, ref=REF, token=TOKEN, **params):
    headers = {"X-BookRS-Token": token} if token else {}
    if ref:
        headers["X-BookRS-Patron"] = ref
    return client.get("/patrons/me/readers-like-you",
                      params={"source_id": sid, **params}, headers=headers)


def test_the_closest_readers_liked_the_rest_of_their_group(client, library):
    sid, works = library
    r = _get(client, sid, limit=6)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store, private"
    d = r.json()
    assert d["readers"] == 50 and d["ratings_used"] == 6
    ids = [w["id"] for w in d["results"]]
    assert set(ids) == {works[14], works[15]}          # nothing rated, nothing from elsewhere
    counts = [w["liked_by"] for w in d["results"]]
    assert counts == sorted(counts, reverse=True) and min(counts) >= 2
    assert "score" not in d["results"][0]


def test_a_book_the_patron_rated_in_another_edition_is_left_out(client, library):
    sid, works = library
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        # Book 14 becomes a subtitle edition of Book 9, which the patron rated.
        conn.execute("UPDATE works SET title = 'Book 9: Special edition', "
                     "authors = '{Author 9}' WHERE id = %s", (works[14],))
    ids = [w["id"] for w in _get(client, sid).json()["results"]]
    assert works[14] not in ids and works[15] in ids


def test_paged_like_the_recommendations(client, library):
    sid, works = library
    first = _get(client, sid, limit=1).json()
    second = _get(client, sid, limit=1, offset=1).json()
    assert first["has_more"] and not second["has_more"]
    assert {first["results"][0]["id"], second["results"][0]["id"]} == {works[14], works[15]}


def test_a_patron_with_no_ratings_gets_an_empty_list(client, library):
    sid, _ = library
    d = _get(client, sid, ref="f" * 32).json()
    assert d == {"readers": 0, "ratings_used": 0, "offset": 0, "has_more": False, "results": []}


def test_without_stored_readers_an_empty_list(client, library):
    # A library refitted before migration 10. The API's startup may
    # already hold the vectors (only a refit makes it look again), so the
    # test waits for the startup to finish and then forgets them.
    from bookrs.api import main
    sid, _ = library
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DELETE FROM patron_factors")
    client.app.state.warm.join(10)
    main._readers = main._ReaderCache()
    d = _get(client, sid).json()
    assert d["readers"] == 0 and d["results"] == []


def test_only_koha_may_ask(client, library):
    sid, _ = library
    assert _get(client, sid, token="wrong").status_code in (401, 403)
    assert _get(client, sid, ref=None).status_code in (400, 401, 403)
