"""The Koha plugin's API route, against the real BookRS-Platform API.

Runs koha-plugin/t/controller.pl, which stands in for Koha's REST layer
and drives the plugin's real controller. The platform it calls is this
repository's API, started here against the test database, with ratings
stored under the reference Python computes. A patron whose ratings come
back therefore proves the Perl hash and the Python hash agree -- the
one thing that, if wrong, would fail silently: every patron would look
like a stranger and get the most-rated list.

Skipped where Perl's Mojolicious is not installed. The test image has
it (docker/test.Dockerfile), as Koha's own image does; see the plugin
section of the README for running it there.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("uvicorn")

from bookrs.ingestion.patrons import patron_reference

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "koha-plugin" / "t" / "controller.pl"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TOKEN, SECRET, BORROWER = "koha-and-bookrs-only", "the-patron-secret", 4242


def _perl_ready() -> bool:
    if not shutil.which("perl"):
        return False
    return subprocess.run(["perl", "-MMojolicious", "-MModern::Perl", "-e", "1"],
                          capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _perl_ready(), reason="Perl Mojolicious not installed")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def results():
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
        ids = [conn.execute(
            "INSERT INTO works (source_id, source_record_id, title, authors, content_hash, "
            "items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
            (sid, str(500 + j), f"Book {j}", [f"Author {j}"])).fetchone()[0]
            for j in range(10)]
        for j, w in enumerate(ids):
            v = [1.0, 0.05 * j] if j < 6 else [0.05 * j, 1.0]
            conn.execute(
                "INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                "factoriser_version, n_patrons) VALUES (%s, %s, %s, 2, 2, %s)",
                (w, v, v, 100 - j))
        ref = patron_reference(BORROWER, SECRET)
        for w in ids[6:]:          # this patron reads group B only
            conn.execute("INSERT INTO ratings (source_id, patron_ref, work_id, rating) "
                         "VALUES (%s, %s, %s, 5)", (sid, ref, w))
        conn.commit()

    port = _free_port()
    env = {**os.environ, "DATABASE_URL": TEST_DATABASE_URL, "BOOKRS_SERVICE_TOKEN": TOKEN}
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "bookrs.api.main:app", "--port", str(port),
         "--log-level", "warning"], cwd=ROOT, env=env)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        out = subprocess.run(
            ["perl", str(SCRIPT)], capture_output=True, text=True, timeout=120,
            env={**os.environ, "BOOKRS_TEST_API": f"http://127.0.0.1:{port}/",
                 "BOOKRS_TEST_TOKEN": TOKEN, "BOOKRS_TEST_SECRET": SECRET,
                 "BOOKRS_TEST_SOURCE": str(sid), "BOOKRS_TEST_BORROWER": str(BORROWER),
                 # A rating given in Koha since the last read: book 500, 5 stars.
                 "BOOKRS_TEST_LIVE": f"500:5:{int(time.time()) + 5}"})
    finally:
        server.terminate()
        server.wait(10)
    assert out.returncode == 0, out.stderr
    return {r["name"]: r for r in map(json.loads, out.stdout.splitlines())}, ids


def test_nobody_logged_in_is_refused(results):
    r = results[0]["anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_a_patron_gets_their_own_recommendations(results):
    r, ids = results[0]["patron"], results[1]
    assert r["status"] == 200, r
    assert r["body"]["method"] == "few" and r["body"]["ratings_used"] == 4
    got = [w["id"] for w in r["body"]["results"]]
    assert not set(got) & set(ids[6:])
    assert r["cache_control"] == "no-store, private"


def test_the_perl_and_python_hashes_agree(results):
    """A wrong hash would make the patron a stranger: method 'none'."""
    assert results[0]["patron"]["body"]["method"] != "none"
    assert results[0]["routes"]["reference"] == patron_reference(1234, "s3cret")


def test_limit_is_passed_and_clamped(results):
    assert len(results[0]["limit"]["body"]["results"]) == 2
    assert results[0]["limit_out_of_range"]["status"] == 200
    assert len(results[0]["limit_out_of_range"]["body"]["results"]) == 6


def test_a_patron_with_no_ratings_gets_the_most_rated_list(results):
    r = results[0]["stranger"]
    assert r["status"] == 200 and r["body"]["method"] == "none"


def test_a_different_secret_finds_nobody(results):
    assert results[0]["wrong_secret"]["body"]["method"] == "none"


def test_not_configured_is_503(results):
    r = results[0]["unconfigured"]
    assert r["status"] == 503 and "not configured" in r["body"]["error"]


def test_a_wrong_token_is_a_502_that_reveals_nothing(results):
    r = results[0]["wrong_token"]
    assert r["status"] == 502 and "token" not in r["body"]["error"].lower()


def test_an_unreachable_platform_is_a_502(results):
    assert results[0]["platform_down"]["status"] == 502


def test_the_route_is_registered_where_koha_will_look(results):
    r = results[0]["routes"]
    assert r["namespace"] == "bookrs" and r["resolves"] == 1


def test_the_page_is_told_about_the_patron_route_only_when_it_can_answer(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-route"] == "/api/v1/contrib/bookrs/recommendations"
    assert "data-patron-route" not in off


def test_the_page_links_are_passed_through(results):
    on = results[0]["opac_js_configured"]["attrs"]
    assert on["data-for-you-url"] == "/cgi-bin/koha/opac-page.pl?page_id=1"
    assert on["data-semantic-url"] == "/cgi-bin/koha/opac-page.pl?page_id=2"
    assert on["src"] == "http://bookrs.test/widget.js"


def test_no_secret_ever_reaches_the_page(results):
    on = results[0]["opac_js_configured"]["attrs"]
    values = " ".join(on.values())
    assert TOKEN not in values and SECRET not in values


def test_search_needs_a_logged_in_patron(results):
    r = results[0]["search_anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_search_passes_the_words_and_the_patron_through(results):
    """The platform echoes the words; the method shows it found the
    patron's ratings through the Perl hash."""
    r = results[0]["search_patron"]
    assert r["status"] == 200, r
    assert r["body"]["query"] == "a boy who is a wizard"
    assert r["body"]["method"] == "few" and r["body"]["ratings_used"] == 4
    assert r["cache_control"] == "no-store, private"


def test_most_read_first_is_passed_through_and_nothing_else(results):
    """The platform accepted sort=popular (nothing here is close, so it
    answered in meaning order); "newest" never reached it, which would
    have refused it (422, shown as 502)."""
    assert results[0]["search_popular"]["status"] == 200
    assert results[0]["search_popular"]["body"]["sort"] == "meaning"
    assert results[0]["search_odd_sort"]["status"] == 200


def test_a_search_page_and_its_floor_are_passed_through(results):
    """offset reached the platform (it answers with it); a floor that is
    not a number never did (the platform would refuse it: 422, a 502)."""
    r = results[0]["search_page_two"]
    assert r["status"] == 200 and r["body"]["offset"] == 3 and r["body"]["has_more"] is False
    assert results[0]["search_odd_floor"]["status"] == 200


def test_search_without_words_is_refused_before_the_platform_is_asked(results):
    assert results[0]["search_no_words"]["status"] == 400


def test_the_page_is_told_about_the_search_route_too(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-search-route"] == "/api/v1/contrib/bookrs/search"
    assert "data-patron-search-route" not in off


def test_because_needs_a_logged_in_patron(results):
    r = results[0]["because_anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_because_passes_the_patron_through_and_clamps_the_rows(results):
    """The platform found the patron's four ratings through the Perl hash;
    these books have no vectors, so there is nothing similar to show."""
    r = results[0]["because_patron"]
    assert r["status"] == 200, r
    assert r["body"]["ratings_used"] == 4 and r["body"]["liked"] == 4
    assert r["body"]["rows"] == []
    assert r["cache_control"] == "no-store, private"


def test_every_route_resolves(results):
    assert results[0]["routes"]["every"] == {"/recommendations": 1, "/search": 1, "/because": 1,
                                             "/readers-like-you": 1, "/genre": 1, "/searched": 1}


def test_the_page_is_told_about_the_because_route_too(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-because-route"] == "/api/v1/contrib/bookrs/because"
    assert "data-patron-because-route" not in off


def test_readers_like_you_needs_a_logged_in_patron(results):
    r = results[0]["readers_anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_readers_like_you_passes_the_patron_and_the_page_through(results):
    """The platform found the patron's four ratings through the Perl hash
    and was asked for the page clamped to 24 books from the fourth; this
    library has no readers' vectors stored, so the list is empty."""
    r = results[0]["readers_patron"]
    assert r["status"] == 200, r
    assert r["body"]["ratings_used"] == 4 and r["body"]["offset"] == 3
    assert r["body"]["results"] == []
    assert r["cache_control"] == "no-store, private"


def test_the_page_is_told_about_the_readers_route_too(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-readers-route"] == "/api/v1/contrib/bookrs/readers-like-you"
    assert "data-patron-readers-route" not in off


def test_genre_needs_a_logged_in_patron(results):
    r = results[0]["genre_anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_genre_passes_the_patron_and_the_genre_through(results):
    """The platform found the patron's four ratings through the Perl hash
    and was asked for "romance", trimmed; this library holds no genres."""
    r = results[0]["genre_patron"]
    assert r["status"] == 200, r
    assert r["body"]["ratings_used"] == 4 and r["body"]["genre"] == "romance"
    assert r["body"]["results"] == []
    assert r["cache_control"] == "no-store, private"


def test_the_page_is_told_about_the_genre_route_too(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-genre-route"] == "/api/v1/contrib/bookrs/genre"
    assert "data-patron-genre-route" not in off


def test_searched_needs_a_logged_in_patron(results):
    r = results[0]["searched_anonymous"]
    assert r["status"] == 401 and "Log in" in r["body"]["error"]


def test_searched_takes_the_latest_distinct_searches_in_plain_words(results):
    """Index names and quotes go, a repeat (any case) and a two-letter
    search are skipped, and at most two rows are asked for. The platform
    answered each (no vectors here, so no books)."""
    r = results[0]["searched_patron"]
    assert r["status"] == 200, r
    assert r["body"]["searches"] == 2
    assert [row["query"] for row in r["body"]["rows"]] == ["a boy wizard", "dune and herbert"]
    assert all(row["results"] == [] and row["reordered"] is False for row in r["body"]["rows"])
    assert r["cache_control"] == "no-store, private"


def test_searched_with_no_history_asks_nothing(results):
    r = results[0]["searched_nothing"]
    assert r["status"] == 200 and r["body"] == {"searches": 0, "rows": []}


def test_the_page_is_told_about_the_searched_route_too(results):
    on = results[0]["opac_js_configured"]["attrs"]
    off = results[0]["opac_js_not_personal"]["attrs"]
    assert on["data-patron-searched-route"] == "/api/v1/contrib/bookrs/searched"
    assert "data-patron-searched-route" not in off


def test_a_rating_not_yet_read_counts_at_once(results):
    """The plugin sent the patron's ratings of the last day from Koha; the
    platform counted the one it had not read yet (4 stored + 1)."""
    r = results[0]["live_rating"]
    assert r["status"] == 200, r
    assert r["body"]["ratings_used"] == 5
    assert results[0]["patron"]["body"]["ratings_used"] == 4


def test_show_more_pages_through_koha(results):
    """offset reaches the platform: page two is books 3-4 of the list."""
    first = [w["id"] for w in results[0]["patron"]["body"]["results"]]
    two = results[0]["page_two"]["body"]
    assert two["offset"] == 2 and [w["id"] for w in two["results"]] == first[2:4]


def test_an_offset_past_the_end_is_clamped_not_refused(results):
    r = results[0]["page_far"]
    assert r["status"] == 200 and r["body"]["offset"] == 199
    assert r["body"]["results"] == [] and r["body"]["has_more"] is False
