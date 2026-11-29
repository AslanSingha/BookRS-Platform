"""Genres from Koha's collection code: the list, popular in one genre, and
a patron's favourite genre."""

import os

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TOKEN = "shared-between-koha-and-bookrs"
REF = "0123456789abcdef0123456789abcdef"

# title, genre, readers who rated it
BOOKS = [("Dragon A", "fantasy, paranormal", 90), ("Dragon B", "fantasy, paranormal", 80),
         ("Dragon C", "fantasy, paranormal", 70), ("Dragon A: Special edition",
                                                   "fantasy, paranormal", 60),
         ("Dragon D", "fantasy, paranormal", 50), ("Kiss A", "romance", 95),
         ("Kiss B", "romance", 40), ("Poem A", "poetry", 30), ("Unshelved", None, 99),
         ("Never rated", "romance", None)]


@pytest.fixture
def library():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = {}
        for j, (title, genre, n) in enumerate(BOOKS):
            author = "Author " + title.split(":")[0]
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                (sid, str(j), title, [author])).fetchone()[0]
            conn.execute("INSERT INTO items (work_id, collection) VALUES (%s, %s)", (wid, genre))
            if n is not None:
                conn.execute("INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                             "factoriser_version, n_patrons) VALUES (%s, '{1,0}', '{1,0}', 2, 2, %s)",
                             (wid, n))
            ids[title] = wid
        # The patron liked two fantasy books and one romance; rated a poem 2.
        for title, stars in (("Dragon B", 5), ("Dragon D", 4), ("Kiss B", 5), ("Poem A", 2)):
            conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                         "VALUES (%s, %s, %s, %s)", (sid, REF, ids[title], stars))
        conn.commit()
    return sid, ids


@pytest.fixture
def client(library, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("BOOKRS_SERVICE_TOKEN", TOKEN)
    from bookrs.api import main
    main._spaces = main._SpaceCache()
    main._genres.clear()
    with TestClient(main.app) as c:
        yield c


def _titles(r):
    return [w["title"] for w in r.json()["results"]]


def test_the_genres_largest_first_with_what_readers_rated(client, library):
    sid, _ = library
    got = client.get("/genres", params={"source_id": sid}).json()["genres"]
    assert got == [{"name": "fantasy, paranormal", "books": 5, "rated_books": 5},
                   {"name": "romance", "books": 3, "rated_books": 2},
                   {"name": "poetry", "books": 1, "rated_books": 1}]


def test_popular_in_a_genre_most_rated_first_one_edition_each(client, library):
    sid, _ = library
    r = client.get("/genres/popular", params={"source_id": sid, "genre": "fantasy, paranormal",
                                              "limit": 3})
    assert r.status_code == 200
    assert _titles(r) == ["Dragon A", "Dragon B", "Dragon C"] and r.json()["has_more"]
    two = client.get("/genres/popular", params={"source_id": sid, "genre": "fantasy, paranormal",
                                                "limit": 3, "offset": 3})
    assert _titles(two) == ["Dragon D"] and not two.json()["has_more"]
    assert "score" not in r.json()["results"][0]


def test_a_genre_with_no_books_is_an_empty_list(client, library):
    sid, _ = library
    r = client.get("/genres/popular", params={"source_id": sid, "genre": "westerns"})
    assert r.status_code == 200 and r.json()["results"] == []


def _me(client, sid, **params):
    return client.get("/patrons/me/genre", params={"source_id": sid, **params},
                      headers={"X-BookRS-Token": TOKEN, "X-BookRS-Patron": REF})


def test_the_patrons_favourite_genre_without_what_they_rated(client, library):
    sid, _ = library
    r = _me(client, sid)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store, private"
    d = r.json()
    assert d["favourite"] == {"name": "fantasy, paranormal", "liked": 2}
    assert d["genre"] == "fantasy, paranormal" and d["ratings_used"] == 4
    assert _titles(r) == ["Dragon A", "Dragon C"]


def test_another_genre_when_asked(client, library):
    sid, _ = library
    d = _me(client, sid, genre="romance").json()
    assert d["genre"] == "romance" and d["favourite"]["name"] == "fantasy, paranormal"
    assert [w["title"] for w in d["results"]] == ["Kiss A"]


def test_a_patron_who_liked_nothing_has_no_favourite(client, library):
    sid, _ = library
    d = client.get("/patrons/me/genre", params={"source_id": sid},
                   headers={"X-BookRS-Token": TOKEN, "X-BookRS-Patron": "f" * 32}).json()
    assert d["favourite"] is None and d["genre"] is None and d["results"] == []


def test_only_koha_may_ask(client, library):
    sid, _ = library
    r = client.get("/patrons/me/genre", params={"source_id": sid},
                   headers={"X-BookRS-Token": "wrong", "X-BookRS-Patron": REF})
    assert r.status_code in (401, 403)



def test_a_live_rating_can_change_the_favourite_genre(client, library):
    # Two more romance books liked just now: romance (3) passes fantasy (2).
    import time
    sid, ids = library
    now = int(time.time())
    d = client.get("/patrons/me/genre", params={"source_id": sid}, headers={
        "X-BookRS-Token": TOKEN, "X-BookRS-Patron": REF,
        "X-BookRS-Recent": f"5:5:{now},9:4:{now}"}).json()
    assert d["favourite"] == {"name": "romance", "liked": 3} and d["ratings_used"] == 6
    assert [w["title"] for w in d["results"]] == []          # every romance book rated
