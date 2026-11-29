"""Tests for the one API route that answers differently per patron.

Through the real application and a real database: what is under test
is who may ask and what comes back, and both live in the route.
"""

import os

import pytest

psycopg = pytest.importorskip("psycopg")
np = pytest.importorskip("numpy")
pytest.importorskip("fastapi")
pytest.importorskip("psycopg_pool")
from fastapi.testclient import TestClient
from bookrs.api import vectors

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TOKEN = "shared-between-koha-and-bookrs"
REF = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def library():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    with conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        titles = ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "B1", "B2", "B3",
                  "Catching Fire", "Catching Fire"]
        ids = [conn.execute(
            "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
            "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
            (sid, str(100 + j), t, ["Someone"] if t == "Catching Fire" else [f"Author {t}"])
        ).fetchone()[0] for j, t in enumerate(titles)]
        # group A along one axis, group B along the other; the two
        # editions are the most-rated records
        for j, w in enumerate(ids):
            v = [1.0, 0.05 * j] if j < 7 else ([0.05 * j, 1.0] if j < 10 else [0.6, 0.6])
            conn.execute(
                "INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                "factoriser_version, n_patrons) VALUES (%s, %s, %s, 2, 2, %s)",
                (w, v, v, 1000 if j >= 10 else 100 - j))
        for w in ids[:5]:
            conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                         "VALUES (%s, %s, %s, 5)", (sid, REF, w))
        conn.commit()
    return sid, ids


@pytest.fixture
def client(library, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("BOOKRS_SERVICE_TOKEN", TOKEN)
    from bookrs.api import main
    main._spaces = main._SpaceCache()
    with TestClient(main.app) as c:
        yield c


def _get(client, sid, token=TOKEN, ref=REF, **params):
    headers = {}
    if token is not None:
        headers["X-BookRS-Token"] = token
    if ref is not None:
        headers["X-BookRS-Patron"] = ref
    return client.get("/patrons/me/recommendations",
                      params={"source_id": sid, **params}, headers=headers)


class TestWhoMayAsk:
    def test_no_token_is_refused(self, client, library):
        assert _get(client, library[0], token=None).status_code == 401

    def test_a_wrong_token_is_refused(self, client, library):
        assert _get(client, library[0], token="guess").status_code == 401

    def test_the_route_is_off_until_a_token_is_configured(self, client, library, monkeypatch):
        monkeypatch.delenv("BOOKRS_SERVICE_TOKEN")
        assert _get(client, library[0]).status_code == 503

    def test_a_borrower_number_is_not_accepted_as_a_patron(self, client, library):
        for bad in ("12345", "", REF.upper(), REF + "0", "../" + REF[3:]):
            assert _get(client, library[0], ref=bad).status_code == 400, bad

    def test_the_route_is_not_in_the_public_schema(self, client):
        assert "/patrons/me/recommendations" not in client.get("/openapi.json").json()["paths"]


class TestWhatComesBack:
    def test_a_patron_with_five_ratings_gets_the_rest_of_their_group(self, client, library):
        sid, ids = library
        r = _get(client, sid, limit=2)
        assert r.status_code == 200
        body = r.json()
        assert body["method"] == "full" and body["ratings_used"] == 5
        assert [w["id"] for w in body["results"]] == ids[5:7]
        assert body["results"][0]["biblionumber"] == "105"
        assert "score" in body["results"][0]

    def test_rated_works_are_never_returned(self, client, library):
        sid, ids = library
        got = {w["id"] for w in _get(client, sid, limit=50).json()["results"]}
        assert not got & set(ids[:5])

    def test_an_unknown_patron_gets_the_most_rated_works_one_edition_each(self, client, library):
        sid, ids = library
        body = _get(client, sid, ref="f" * 32, limit=3).json()
        assert body["method"] == "none" and body["ratings_used"] == 0
        assert [w["id"] for w in body["results"]] == [ids[10], ids[0], ids[1]]

    def test_the_answer_is_marked_private(self, client, library):
        r = _get(client, library[0])
        assert r.headers["cache-control"] == "no-store, private"

    def test_a_library_without_factors_says_so(self, client, library):
        sid, _ = library
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("DELETE FROM work_factors")
        assert _get(client, sid).status_code == 503

    def test_a_refit_is_picked_up_without_a_restart(self, client, library):
        sid, ids = library
        assert _get(client, sid, limit=1).json()["results"][0]["id"] == ids[5]
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("UPDATE work_factors SET raw_vector = ARRAY[1.0, 0.0]::real[], "
                         "trained_at = now() + interval '1 minute' WHERE work_id = %s",
                         (ids[6],))
            conn.execute("UPDATE work_factors SET raw_vector = ARRAY[0.0, 1.0]::real[] "
                         "WHERE work_id = %s", (ids[5],))
        assert _get(client, sid, limit=1).json()["results"][0]["id"] == ids[6]


class TestShowMore:
    """Lists are paged: page two is what a longer page one would hold."""

    def test_pages_join_into_the_longer_list(self, client, library):
        sid, _ = library
        whole = [w["id"] for w in _get(client, sid, limit=6).json()["results"]]
        one = _get(client, sid, limit=3).json()
        two = _get(client, sid, limit=3, offset=3).json()
        assert [w["id"] for w in one["results"] + two["results"]] == whole
        assert one["has_more"] is True and one["offset"] == 0 and two["offset"] == 3

    def test_the_last_page_says_so(self, client, library):
        sid, _ = library
        # 12 records, 5 rated, Catching Fire in two editions: 6 books left.
        last = _get(client, sid, limit=4, offset=4).json()
        assert len(last["results"]) == 2 and last["has_more"] is False
        assert _get(client, sid, limit=4, offset=8).json()["results"] == []

    def test_no_further_than_list_max(self, client, library, monkeypatch):
        from bookrs.api import main
        sid, _ = library
        monkeypatch.setattr(main, "LIST_MAX", 4)
        assert _get(client, sid, limit=2, offset=2).json()["has_more"] is False

    def test_the_popular_list_pages_the_same_way(self, client, library):
        sid, _ = library
        whole = [w["id"] for w in client.get("/works/popular",
                                             params={"source_id": sid, "limit": 4}).json()["results"]]
        two = client.get("/works/popular",
                         params={"source_id": sid, "limit": 2, "offset": 2}).json()
        assert [w["id"] for w in two["results"]] == whole[2:] and two["has_more"] is True


class TestOneRecordPerWork:
    """A translation is the book it translates: never listed beside it."""

    def _translate(self, ids, of, title, factor, near):
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            sid = conn.execute("SELECT source_id FROM works WHERE id = %s", (ids[of],)).fetchone()[0]
            author = conn.execute("SELECT authors FROM works WHERE id = %s", (ids[of],)).fetchone()[0]
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                "items_hash) VALUES (%s, '999', %s, %s, 'c', 'i') RETURNING id",
                (sid, title, author)).fetchone()[0]
            conn.execute("INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                         "factoriser_version, n_patrons) VALUES (%s, %s, %s, 2, 2, 50)",
                         (wid, factor, factor))
            for w, v in ((ids[of], [1.0, 0.0, 0.0]), (wid, near)):
                conn.execute("INSERT INTO embeddings (work_id, vector, dimensions, model, "
                             "embedder_version, source_hash) VALUES (%s, %s, 3, 't', 1, 'c') "
                             "ON CONFLICT (work_id) DO UPDATE SET vector = EXCLUDED.vector",
                             (w, v))
        vectors.CATALOGUE = vectors.CatalogueVectors()
        return wid

    def test_a_recommended_books_translation_is_not_listed_beside_it(self, client, library):
        sid, ids = library
        # Between A6 and A7 in taste, and almost A6 in text: A6 in Spanish.
        wid = self._translate(ids, 5, "A6 en español", [1.0, 0.27], [0.98, 0.2, 0.0])
        got = [w["id"] for w in _get(client, sid, limit=3).json()["results"]]
        assert wid not in got and got[:2] == [ids[5], ids[6]]

    def test_not_the_same_work_when_the_texts_differ(self, client, library):
        sid, ids = library
        # Same author, but another book entirely: kept.
        wid = self._translate(ids, 5, "Another A6 book", [1.0, 0.27], [0.0, 1.0, 0.0])
        assert wid in [w["id"] for w in _get(client, sid, limit=3).json()["results"]]

    def test_the_rule_on_a_list(self):
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        page = [W(id=1, title="The Devil in the White City", authors=["Erik Larson"]),
                W(id=2, title="O Demónio na Cidade Branca", authors=["Erik Larson"]),
                W(id=3, title="Thunderstruck", authors=["Erik Larson"]),
                W(id=4, title="Dead Wake", authors=["Erik Larson"])]
        near = {frozenset({1, 2}): 0.9}
        cos = lambda a, b: near.get(frozenset({a.id, b.id}), 0.5)
        # Translations go; the author's other books all stay (no cap here).
        assert [w.id for w in _one_per_work(page, cos)] == [1, 3, 4]

    def test_text_joins_only_a_clear_match(self):
        # Two unnumbered Latvian Harry Potters (#4 and #6), each about as
        # close to a listed volume as to the other: neither is hidden.
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        page = [W(id=1, title="Harry Potter und der Orden des Phönix (Harry Potter, #5)",
                  authors=["J.K. Rowling"]),
                W(id=2, title="Harijs Poters un Uguns biķeris", authors=["J.K. Rowling"]),
                W(id=3, title="Harijs Poters un Jauktasiņu princis", authors=["J.K. Rowling"])]
        near = {frozenset({1, 2}): 0.90, frozenset({1, 3}): 0.92, frozenset({2, 3}): 0.89}
        cos = lambda a, b: near[frozenset({a.id, b.id})]
        assert [w.id for w in _one_per_work(page, cos)] == [1, 2, 3]

    def test_each_book_shows_its_most_rated_edition_in_its_place(self):
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        irish = W(id=1, title="Harry Potter agus an Órchloch (Harry Potter, #1)",
                  authors=["J.K. Rowling"], score=0.815)
        other = W(id=2, title="Ilvermorny School of Witchcraft and Wizardry",
                  authors=["J.K. Rowling"], score=0.80)
        english = W(id=3, title="Harry Potter and the Philosopher's Stone (Harry Potter, #1)",
                    authors=["J.K. Rowling"], score=0.773)
        got = _one_per_work([irish, other, english], lambda a, b: 0.6,
                            counts={1: 0, 2: 10, 3: 5603})
        assert [(w.id, w.score) for w in got] == [(3, 0.815), (2, 0.80)]
        assert english.score == 0.773            # the record itself untouched

    def test_a_record_is_compared_with_every_edition_already_taken(self):
        # "- Encuadernado" is the Spanish #4 less its number: the same work
        # as #4 though #4 was first taken in Turkish.
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        page = [W(id=1, title="Harry Potter ve Ateş Kadehi (Harry Potter, #4)",
                  authors=["J.K. Rowling"]),
                W(id=2, title="Harry Potter y el Caliz de Fuego (Harry Potter, #4)",
                  authors=["J.K. Rowling"]),
                W(id=3, title="Harry Potter y El Caliz de Fuego - Encuadernado",
                  authors=["J.K. Rowling"])]
        assert [w.id for w in _one_per_work(page, lambda a, b: 0.9)] == [1]

    def test_the_most_rated_edition_is_found_beyond_the_list(self, library):
        from bookrs.api.main import _best_editions, _summaries
        sid, _ = library
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            def work(title, n):
                wid = conn.execute(
                    "INSERT INTO works (source_id, source_record_id, title, authors, "
                    "content_hash, items_hash) VALUES (%s, %s, %s, '{J.K. Rowling}', 'c', 'i') "
                    "RETURNING id", (sid, f"hp{n}", title)).fetchone()[0]
                conn.execute("INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                             "factoriser_version, n_patrons) VALUES (%s, '{1,0}', '{1,0}', 2, 2, %s)",
                             (wid, n))
                return wid
            danish = work("Harry Potter og Hemmelighedernes Kammer (Harry Potter, #2)", 0)
            english = work("Harry Potter and the Chamber of Secrets (Harry Potter, #2)", 169469)
            work("Harry Potter and the Goblet of Fire (Harry Potter, #4)", 164380)
            [found] = _summaries(conn, [danish], {danish: 0.818})
            [shown] = _best_editions(conn, [found], lambda a, b: None)
            assert (shown.id, shown.score) == (english, 0.818)
            # Not an edition of a book the reader rated.
            [rated] = _summaries(conn, [english])
            assert _best_editions(conn, [found], lambda a, b: None, seen=[rated])[0].id == danish

    def test_one_book_under_two_first_authors_is_listed_once(self):
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        page = [W(id=1, title="The Whites", authors=["Harry Brandt", "Richard Price"]),
                W(id=2, title="Murder City", authors=["Michael Lesy"]),
                W(id=3, title="The Whites", authors=["Richard Price"])]
        assert [w.id for w in _one_per_work(page, lambda a, b: 0.888)] == [1, 2]
        page[0] = W(id=1, title="The Whites", authors=["Harry Brandt"])
        assert [w.id for w in _one_per_work(page, lambda a, b: 0.888)] == [1, 2, 3]

    def test_no_edition_of_a_book_already_seen(self):
        from types import SimpleNamespace as W
        from bookrs.api.main import _one_per_work
        rated = W(id=9, title="Harry Potter and the Goblet of Fire (Harry Potter, #4)",
                  authors=["J.K. Rowling"])
        page = [W(id=1, title="Harry Potter ve Ateş Kadehi (Harry Potter, #4)",
                  authors=["J.K. Rowling"]),
                W(id=2, title="Harry Potter ve Sırlar Odası (Harry Potter, #2)",
                  authors=["J.K. Rowling"])]
        assert [w.id for w in _one_per_work(page, lambda a, b: 0.9, seen=[rated])] == [2]

    def test_no_translation_of_a_rated_book_is_recommended(self, client, library):
        sid, ids = library
        # A5, which the patron rated, in Spanish: close to A6 in taste.
        wid = self._translate(ids, 4, "A5 en español", [1.0, 0.27], [0.98, 0.2, 0.0])
        got = [w["id"] for w in _get(client, sid, limit=5).json()["results"]]
        assert wid not in got and ids[5] in got

    def test_the_most_rated_edition_is_the_one_recommended(self, client, library):
        sid, ids = library
        wid = self._translate(ids, 5, "A6 en español", [1.0, 0.28], [0.98, 0.2, 0.0])
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("UPDATE work_factors SET n_patrons = 500 WHERE work_id = %s", (wid,))
        got = _get(client, sid, limit=3).json()["results"]
        # A6 scored best; its place goes to the edition rated more.
        assert [w["id"] for w in got][:2] == [wid, ids[6]]


class TestPopular:
    """What a visitor sees: public, the same for everyone."""

    def test_most_rated_first_one_edition_each_no_token_needed(self, client, library, monkeypatch):
        sid, ids = library
        monkeypatch.delenv("BOOKRS_SERVICE_TOKEN")
        r = client.get("/works/popular", params={"source_id": sid, "limit": 3})
        assert r.status_code == 200
        assert [w["id"] for w in r.json()["results"]] == [ids[10], ids[0], ids[1]]

    def test_it_is_not_mistaken_for_a_work_id(self, client, library):
        assert client.get("/works/popular", params={"source_id": library[0]}).status_code == 200

    def test_a_library_without_factors_says_so(self, client, library):
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("DELETE FROM work_factors")
        assert client.get("/works/popular", params={"source_id": library[0]}).status_code == 503


class _FakeEncoder:
    """Every query means [1, 0, 0]: what is under test is the order."""

    def encode(self, texts):
        return np.array([[1.0, 0.0, 0.0]] * len(texts), dtype=np.float32)


@pytest.fixture
def searchable(library, client, monkeypatch):
    """The library above, with meaning vectors.

    By meaning alone the B books win (cosine .85, .84) over A6 and A7
    (.80, .78); every other book is far. The patron rated A1-A5, so
    taste favours group A.
    """
    sid, ids = library
    near = {ids[7]: [0.85, 0.53, 0.0], ids[8]: [0.84, 0.54, 0.0],
            ids[5]: [0.80, 0.60, 0.0], ids[6]: [0.78, 0.62, 0.0]}
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        for w in ids:
            conn.execute(
                "INSERT INTO embeddings (work_id, vector, dimensions, model, "
                "embedder_version, source_hash) VALUES (%s, %s, 3, 'test', 1, 'c')",
                (w, near.get(w, [0.0, 0.0, 1.0])))
    from bookrs.api import main
    monkeypatch.setattr(main, "_get_encoder", lambda: _FakeEncoder())
    vectors.CATALOGUE = vectors.CatalogueVectors()
    return sid, ids


def _search(client, sid, ref=REF, token=TOKEN, **params):
    headers = {"X-BookRS-Token": token} if token else {}
    if ref:
        headers["X-BookRS-Patron"] = ref
    return client.get("/patrons/me/search", params={"q": "anything", "source_id": sid, **params},
                      headers=headers)


class TestPersonalSearch:
    def test_plain_search_puts_the_closest_meaning_first(self, client, searchable):
        sid, ids = searchable
        r = client.get("/search/semantic", params={"q": "anything", "source_id": sid, "limit": 4})
        assert [w["id"] for w in r.json()["results"]] == [ids[7], ids[8], ids[5], ids[6]]

    def test_the_patrons_taste_reorders_what_the_words_found(self, client, searchable):
        sid, ids = searchable
        body = _search(client, sid, limit=4).json()
        assert body["method"] == "full" and body["ratings_used"] == 5
        got = [w["id"] for w in body["results"]]
        # A6 and A7 rise above both B books; between the two B books,
        # almost tied on meaning, taste decides too.
        assert got[:2] == [ids[5], ids[6]] and set(got[2:]) == {ids[7], ids[8]}

    def test_each_result_keeps_its_closeness_in_meaning(self, client, searchable):
        sid, ids = searchable
        first = _search(client, sid, limit=1).json()["results"][0]
        assert first["id"] == ids[5] and first["score"] == pytest.approx(0.80, abs=1e-4)

    def test_a_patron_with_no_ratings_gets_the_plain_order_said_as_such(self, client, searchable):
        sid, ids = searchable
        body = _search(client, sid, ref="e" * 32, limit=4).json()
        assert body["method"] == "none" and body["ratings_used"] == 0
        assert [w["id"] for w in body["results"]] == [ids[7], ids[8], ids[5], ids[6]]

    def test_most_read_first_orders_the_close_matches_by_readers(self, client, searchable):
        # By meaning: B1 .85, B2 .84, A6 .80, A7 .78; rated by 93, 92, 95, 94.
        sid, ids = searchable
        r = client.get("/search/semantic", params={"q": "anything", "source_id": sid,
                                                   "limit": 10, "sort": "popular"}).json()
        assert r["sort"] == "popular"
        assert [w["id"] for w in r["results"]] == [ids[5], ids[6], ids[7], ids[8]]
        assert [w["readers"] for w in r["results"]] == [95, 94, 93, 92]
        plain = client.get("/search/semantic", params={"q": "anything", "source_id": sid,
                                                       "limit": 4}).json()
        assert plain["sort"] == "meaning" and "readers" not in plain["results"][0]

    def test_with_nothing_close_most_read_falls_back_to_meaning(self, client, searchable,
                                                                 monkeypatch):
        from bookrs.api import main
        sid, ids = searchable
        monkeypatch.setattr(main, "PERSONAL_SEARCH_MIN_MATCH", 0.9)
        r = client.get("/search/semantic", params={"q": "anything", "source_id": sid,
                                                   "limit": 4, "sort": "popular"}).json()
        assert r["sort"] == "meaning"
        assert [w["id"] for w in r["results"]] == [ids[7], ids[8], ids[5], ids[6]]

    def test_a_patrons_most_read_first_leaves_taste_out(self, client, searchable):
        sid, ids = searchable
        body = _search(client, sid, limit=10, sort="popular").json()
        assert body["sort"] == "popular" and body["reordered"] is False
        assert [w["id"] for w in body["results"]] == [ids[5], ids[6], ids[7], ids[8]]
        assert body["results"][0]["readers"] == 95

    def test_a_search_is_paged_down_to_its_floor(self, client, searchable):
        sid, ids = searchable
        params = {"q": "anything", "source_id": sid, "limit": 2, "min_score": 0.35}
        one = client.get("/search/semantic", params=params).json()
        two = client.get("/search/semantic", params={**params, "offset": 2}).json()
        assert [w["id"] for w in one["results"]] == [ids[7], ids[8]] and one["has_more"]
        assert [w["id"] for w in two["results"]] == [ids[5], ids[6]] and not two["has_more"]

    def test_a_patrons_search_is_paged_in_their_order(self, client, searchable):
        sid, ids = searchable
        one = _search(client, sid, limit=2, min_score=0.35).json()
        two = _search(client, sid, limit=2, offset=2, min_score=0.35).json()
        assert [w["id"] for w in one["results"]] == [ids[5], ids[6]] and one["has_more"]
        assert {w["id"] for w in two["results"]} == {ids[7], ids[8]} and not two["has_more"]
        assert two["offset"] == 2

    def test_an_unknown_sort_is_refused(self, client, searchable):
        sid, _ = searchable
        assert client.get("/search/semantic", params={"q": "anything", "source_id": sid,
                                                      "sort": "newest"}).status_code == 422

    def test_rated_books_can_be_left_out(self, client, searchable):
        # A5, which the patron rated, is the closest of all by meaning.
        sid, ids = searchable
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("UPDATE embeddings SET vector = ARRAY[0.86, 0.51, 0.0]::real[] "
                         "WHERE work_id = %s", (ids[4],))
        vectors.CATALOGUE = vectors.CatalogueVectors()
        assert ids[4] in [w["id"] for w in _search(client, sid, limit=5).json()["results"]]
        got = [w["id"] for w in _search(client, sid, limit=5, exclude_rated=True).json()["results"]]
        assert ids[4] not in got and set(got[:4]) == {ids[5], ids[6], ids[7], ids[8]}

    def test_taste_never_brings_in_a_book_the_words_did_not_find(self, client, searchable, monkeypatch):
        from bookrs.api import main
        sid, ids = searchable
        monkeypatch.setattr(main, "PERSONAL_SEARCH_POOL", 2)
        got = [w["id"] for w in _search(client, sid, limit=10).json()["results"]]
        assert sorted(got) == sorted([ids[7], ids[8]])

    def test_a_close_match_is_reordered_and_says_so(self, client, searchable):
        sid, _ = searchable
        assert _search(client, sid, limit=4).json()["reordered"] is True

    def test_words_that_found_no_close_match_keep_the_meaning_order(
            self, client, searchable, monkeypatch):
        """Below the bar every candidate is about as far from the words
        as the next, and taste alone would choose the order: a failed
        search turned into a recommendation list ("the art of coding"
        once put a patron's favourite romance first). The plain order is
        kept, and said to be kept; the method still says who asked."""
        from bookrs.api import main
        sid, ids = searchable
        monkeypatch.setattr(main, "PERSONAL_SEARCH_MIN_MATCH", 0.9)  # best here: 0.85
        body = _search(client, sid, limit=4).json()
        assert body["reordered"] is False and body["method"] == "full"
        assert [w["id"] for w in body["results"]] == [ids[7], ids[8], ids[5], ids[6]]

    def test_a_patron_with_no_ratings_is_not_reordered(self, client, searchable):
        sid, _ = searchable
        assert _search(client, sid, ref="e" * 32, limit=4).json()["reordered"] is False

    def test_taste_stops_at_the_opacs_own_bar_for_a_close_match(self):
        """The page calls a match close at data-min-score. Were the two
        bars apart, a page could show a list ordered by the patron's
        ratings under "no book is a close match"."""
        from pathlib import Path

        from bookrs.api import main
        widget = (Path(main.__file__).parent / "static" / "widget.js").read_text(encoding="utf-8")
        assert 'getAttribute("data-min-score") || "0.55"' in widget
        assert main.PERSONAL_SEARCH_MIN_MATCH == 0.55

    def test_a_translation_is_found_once_with_its_original(self, client, searchable):
        sid, ids = searchable
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
                "items_hash) VALUES (%s, '998', 'B1 traducido', %s, 'c', 'i') RETURNING id",
                (sid, ["Author B1"])).fetchone()[0]
            conn.execute("INSERT INTO embeddings (work_id, vector, dimensions, model, "
                         "embedder_version, source_hash) VALUES (%s, %s, 3, 't', 1, 'c')",
                         (wid, [0.849, 0.531, 0.0]))
        vectors.CATALOGUE = vectors.CatalogueVectors()
        for r in (client.get("/search/semantic", params={"q": "anything", "source_id": sid, "limit": 4}),
                  _search(client, sid, limit=4)):
            assert r.status_code == 200, r.text
            got = [w["id"] for w in r.json()["results"]]
            assert ids[7] in got and wid not in got

    def test_it_is_refused_like_every_patron_route(self, client, searchable):
        sid, _ = searchable
        assert _search(client, sid, token="guess").status_code == 401
        assert _search(client, sid, ref="12345").status_code == 400
        assert _search(client, sid).headers["cache-control"] == "no-store, private"

    def test_an_empty_index_answers_without_loading_the_encoder(self, client, library, monkeypatch):
        from bookrs.api import main
        sid, _ = library
        def boom():
            raise AssertionError("encoder loaded for an empty index")
        monkeypatch.setattr(main, "_get_encoder", boom)
        vectors.CATALOGUE = vectors.CatalogueVectors()
        body = _search(client, sid).json()
        assert body["results"] == [] and body["method"] == "full"


def _because(client, sid, ref=REF, token=TOKEN, **params):
    headers = {"X-BookRS-Token": token} if token else {}
    if ref:
        headers["X-BookRS-Patron"] = ref
    return client.get("/patrons/me/because", params={"source_id": sid, **params},
                      headers=headers)


@pytest.fixture
def liked(searchable):
    """The searchable library, with when and how the patron rated.

    Newest first: A1 (2 stars: not liked), A5 (5), A4 (5), then A2, A3.
    By meaning A5's neighbours are B3 and the two Catching Fire records
    (A1-A4 too, but rated); A4 is moved next to A6, A7, B1, B2.
    """
    sid, ids = searchable
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        for j, ago in ((0, 0), (4, 1), (3, 2), (1, 3), (2, 4)):
            conn.execute("UPDATE ratings SET rated_at = now() - make_interval(days => %s) "
                         "WHERE work_id = %s", (ago, ids[j]))
        conn.execute("UPDATE ratings SET rating = 2 WHERE work_id = %s", (ids[0],))
        conn.execute("UPDATE embeddings SET vector = ARRAY[0.82, 0.57, 0.0]::real[] "
                     "WHERE work_id = %s", (ids[3],))
    vectors.CATALOGUE = vectors.CatalogueVectors()
    return sid, ids


class TestBecauseYouRated:
    def test_a_row_for_the_newest_liked_book(self, client, liked):
        sid, ids = liked
        body = _because(client, sid, limit=2).json()
        assert body["ratings_used"] == 5 and body["liked"] == 4
        (row,) = body["rows"]
        # A1 is newer but got 2 stars: the row is for A5.
        assert row["anchor"]["id"] == ids[4] and row["anchor"]["rating"] == 5
        # Its two closest: B3 and one Catching Fire (one edition), A1-A4
        # being rated.
        got = [w["title"] for w in row["results"]]
        assert sorted(got) == ["B3", "Catching Fire"]

    def test_rated_books_never_appear(self, client, liked):
        sid, ids = liked
        for row in _because(client, sid, anchors=3, limit=24).json()["rows"]:
            assert not {w["id"] for w in row["results"]} & set(ids[:5])

    def test_a_second_row_shows_only_books_the_first_did_not(self, client, liked):
        sid, ids = liked
        rows = _because(client, sid, anchors=2, limit=2).json()["rows"]
        assert [r["anchor"]["id"] for r in rows] == [ids[4], ids[3]]
        first = {w["id"] for w in rows[0]["results"]}
        second = {w["id"] for w in rows[1]["results"]}
        assert second and not first & second
        assert second <= {ids[5], ids[6], ids[7], ids[8]}

    def test_the_anchors_other_editions_are_not_similar_books(self, client, liked):
        """A translation of A5 (same author, text almost the same) is A5,
        not a book like it."""
        sid, ids = liked
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("UPDATE works SET title = 'A5 en traduction', authors = %s "
                         "WHERE id = %s", (["Author A5"], ids[9]))
        body = _because(client, sid, limit=2).json()
        assert ids[9] not in {w["id"] for w in body["rows"][0]["results"]}

    def test_limit(self, client, liked):
        sid, _ = liked
        assert len(_because(client, sid, limit=1).json()["rows"][0]["results"]) == 1

    def test_no_liked_book_no_rows(self, client, liked):
        sid, ids = liked
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            conn.execute("UPDATE ratings SET rating = 3")
        body = _because(client, sid).json()
        assert body["rows"] == [] and body["liked"] == 0 and body["ratings_used"] == 5

    def test_an_unknown_patron_gets_no_rows(self, client, liked):
        body = _because(client, liked[0], ref="f" * 32).json()
        assert body == {"ratings_used": 0, "liked": 0, "rows": []}

    def test_it_is_refused_like_every_patron_route(self, client, liked):
        sid, _ = liked
        assert _because(client, sid, token="guess").status_code == 401
        assert _because(client, sid, ref="12345").status_code == 400
        assert _because(client, sid).headers["cache-control"] == "no-store, private"
        assert "/patrons/me/because" not in client.get("/openapi.json").json()["paths"]


class TestWarmStart:
    """The first search after a restart must not pay for loading the
    catalogue vectors, the factor space and the encoder: the Koha plugin
    waits ten seconds, and on 25 Nov the first patron search after a
    restart came back without results while the next one was fine."""

    def _start(self, monkeypatch, encoder):
        from bookrs.api import main
        monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
        monkeypatch.setenv("BOOKRS_SERVICE_TOKEN", TOKEN)
        monkeypatch.setattr(main, "_get_encoder", encoder)
        vectors.CATALOGUE = vectors.CatalogueVectors()
        main._spaces = main._SpaceCache()
        return main

    def _index(self, ids):
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            for w in ids:
                conn.execute(
                    "INSERT INTO embeddings (work_id, vector, dimensions, model, "
                    "embedder_version, source_hash) VALUES (%s, %s, 3, 'test', 1, 'c')",
                    (w, [1.0, 0.0, 0.0]))

    def test_the_caches_are_full_before_anyone_asks(self, library, monkeypatch):
        sid, ids = library
        self._index(ids)
        loaded = []
        main = self._start(monkeypatch, lambda: loaded.append("encoder"))
        with TestClient(main.app):
            main.app.state.warm.join(timeout=10)
            assert loaded == ["encoder"]
            assert len(vectors.CATALOGUE.snapshot) == len(ids)
            assert sid in main._spaces._spaces

    def test_an_empty_index_does_not_load_the_encoder(self, library, monkeypatch):
        loaded = []
        main = self._start(monkeypatch, lambda: loaded.append("encoder"))
        with TestClient(main.app):
            main.app.state.warm.join(timeout=10)
            assert loaded == []

    def test_the_timings_reach_the_console(self, library, monkeypatch):
        """Uvicorn configures only its own loggers. Without a handler of
        the service's own, every INFO line -- the warm-up's timings
        among them -- was dropped (26 Nov)."""
        import logging
        main = self._start(monkeypatch, lambda: None)
        with TestClient(main.app):
            main.app.state.warm.join(timeout=10)
            ours = logging.getLogger("bookrs.api")
            assert ours.isEnabledFor(logging.INFO)
            assert logging.getLogger("bookrs").handlers

    def test_a_failed_warm_up_leaves_the_service_answering(self, library, monkeypatch):
        """No model files, say: the warm-up stops, the service does not,
        and the encoder is left to load on first use as before."""
        sid, ids = library
        self._index(ids)

        def missing():
            raise FileNotFoundError("tokenizer.json")
        main = self._start(monkeypatch, missing)
        with TestClient(main.app) as c:
            main.app.state.warm.join(timeout=10)
            assert c.get("/works/popular", params={"source_id": sid}).status_code == 200
            assert _get(c, sid).status_code == 200



class TestLiveRatings:
    """A rating given in Koha since the last read, sent by the plugin with
    the request (X-BookRS-Recent), counts at once and is never stored."""

    def _get(self, client, sid, recent, path="/patrons/me/recommendations", **params):
        import time
        return client.get(path, params={"source_id": sid, **params}, headers={
            "X-BookRS-Token": TOKEN, "X-BookRS-Patron": REF,
            "X-BookRS-Recent": recent.replace("NOW", str(int(time.time())))})

    def test_a_new_rating_counts_at_once(self, client, library):
        sid, ids = library
        d = self._get(client, sid, "105:5:NOW", limit=5).json()
        assert d["ratings_used"] == 6
        assert ids[5] not in [w["id"] for w in d["results"]]
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            assert conn.execute("SELECT count(*) FROM ratings WHERE patron_ref = %s",
                                (REF,)).fetchone()[0] == 5      # nothing stored

    def test_a_changed_rating_counts_as_changed(self, client, library):
        sid, _ = library
        d = self._get(client, sid, "100:2:NOW", path="/patrons/me/because").json()
        assert d["ratings_used"] == 5 and d["liked"] == 4

    def test_the_newest_liked_rating_comes_first(self, client, library):
        from bookrs.api.main import _patron_ratings
        sid, ids = library
        import time
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            mine = _patron_ratings(conn, sid, REF, f"106:4:{int(time.time()) + 5}")
        assert mine[-1] == (ids[6], 4, False)

    def test_anything_else_in_the_header_is_left_out(self, client, library):
        sid, _ = library
        for odd in ("105:9:NOW", "abc", "105;5;NOW", "999999:5:NOW", ""):
            assert self._get(client, sid, odd, limit=5).json()["ratings_used"] == 5


def test_the_header_is_read_strictly():
    from bookrs.api.main import _parse_recent
    assert _parse_recent("12:5:1700000000, 13:1:1700000001,x,14:6:1") == [
        ("12", 5, 1700000000.0), ("13", 1, 1700000001.0)]
    assert _parse_recent(None) == [] and len(_parse_recent(",".join(["1:5:1"] * 500))) == 200
