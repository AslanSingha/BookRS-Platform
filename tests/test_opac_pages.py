"""The OPAC pages a patron sees, through the real widget.js.

Each test builds a Koha page in opac_harness.js, answers the widget's
requests, and checks what was rendered and what was asked. The rules
under test are about honesty and privacy as much as layout:

* the patron's list is asked of Koha, same origin, with the session --
  never of the BookRS API, and never carrying an identifier;
* "Recommended for you" is said only over a list made from the
  patron's own ratings, and the note says how many;
* a visitor is invited to log in only when logging in would help.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).parent / "opac_harness.js"
ROUTE = "/api/v1/contrib/bookrs/recommendations"
API = "http://bookrs.test"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")


def run(path="/", search="", page=(), routes=None, clicks=(), **attributes):
    attrs = {"data-api": API, "data-source-id": "54",
             **{"data-" + k.replace("_", "-"): v for k, v in attributes.items()}}
    payload = json.dumps({"path": path, "search": search, "page": list(page),
                          "routes": routes or {}, "attributes": attrs, "clicks": list(clicks)})
    out = subprocess.run(["node", str(HARNESS), payload], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def books(*titles, score=None):
    out = [{"title": t, "authors": [f"Author of {t}"], "biblionumber": str(50000 + i),
            "availability": {"total": 1, "available": 1, "is_available": True}}
           for i, t in enumerate(titles)]
    if score is not None:
        for i, b in enumerate(out):
            b["score"] = round(score - 0.01 * i, 4)
    return out


def personal(method="full", n=40, titles=("Mine A", "Mine B")):
    return {"status": 200, "body": {"method": method, "ratings_used": n,
                                    "explanation": "...", "results": books(*titles)}}


POPULAR = {f"{API}/works/popular": {"status": 200, "body": {"results": books("Pop A", "Pop B")}}}
MAIN_COLUMN = [{"tag": "div", "class": "maincontent", "name": "main"},
               {"tag": "p", "text": "Library news", "parent": "main", "id": "news"}]


def find(node, cls=None, tag=None, id=None):
    out = []
    if ((cls is None or cls in node.get("class", "").split()) and
            (tag is None or node["tag"] == tag) and (id is None or node.get("id") == id)):
        out.append(node)
    for c in node.get("children", []):
        out += find(c, cls, tag, id)
    return out


def text(node):
    return node.get("text", "") + "".join(text(c) for c in node.get("children", []))


def titles(node):
    return [text(a) for a in find(node, cls="bookrs-title")]


class TestHomepage:
    def test_a_logged_in_patron_sees_their_list_at_the_top(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE,
                  routes={ROUTE: personal(), **POPULAR})
        main = find(out["body"], cls="maincontent")[0]
        assert main["children"][0]["class"] == "bookrs-panel"      # above the news
        panel = main["children"][0]
        assert text(find(panel, cls="bookrs-heading")[0]) == "Recommended for you"
        assert text(find(panel, cls="bookrs-note")[0]) == "Based on your 40 ratings."
        assert titles(panel) == ["Mine A", "Mine B"]

    def test_the_patrons_list_is_asked_of_koha_with_the_session_only(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, routes={ROUTE: personal(), **POPULAR})
        asked = [r for r in out["requests"] if ROUTE in r["url"]]
        assert asked and all(r["url"].startswith(ROUTE) for r in asked)   # same origin
        assert asked[0]["credentials"] == "same-origin"
        assert not any("popular" in r["url"] for r in out["requests"])
        bookrs = [r for r in out["requests"] if r["url"].startswith(API)]
        assert all(r["credentials"] == "omit" for r in bookrs)

    def test_a_visitor_sees_the_librarys_popular_books(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE,
                  routes={ROUTE: {"status": 401, "body": {"error": "Log in"}}, **POPULAR})
        panel = find(out["body"], cls="bookrs-panel")[0]
        assert text(find(panel, cls="bookrs-heading")[0]) == "Popular in this library"
        assert titles(panel) == ["Pop A", "Pop B"]
        assert any(r["url"] == f"{API}/works/popular?limit=6&source_id=54" for r in out["requests"])

    def test_without_the_patron_route_koha_is_never_asked(self):
        out = run(page=MAIN_COLUMN, routes=POPULAR)
        assert not any(ROUTE in r["url"] for r in out["requests"])
        assert text(find(out["body"], cls="bookrs-heading")[0]) == "Popular in this library"

    def test_a_failing_patron_route_falls_back_to_popular(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE,
                  routes={ROUTE: {"status": 502, "body": {}}, **POPULAR})
        assert text(find(out["body"], cls="bookrs-heading")[0]) == "Popular in this library"

    def test_a_placeholder_decides_where_the_panel_goes(self):
        page = MAIN_COLUMN + [{"tag": "div", "id": "bookrs-home", "text": "Loading...",
                               "parent": "main"}]
        out = run(page=page, patron_route=ROUTE, routes={ROUTE: personal(), **POPULAR})
        holder = find(out["body"], id="bookrs-home")[0]
        assert not find(holder, tag="#text") and holder["children"][0]["class"] == "bookrs-panel"
        assert find(out["body"], cls="maincontent")[0]["children"][0]["id"] == "news"

    def test_the_homepage_list_pages_in_place_with_no_second_link(self):
        # One way to see more on the homepage: Show more. The full page is
        # in the account menu (TestAccountMenu).
        first = {"status": 200, "body": {"method": "full", "ratings_used": 40, "has_more": True,
                                         "results": books("Mine A", "Mine B")}}
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, for_you_url="/cgi-bin/koha/opac-page.pl?page_id=1",
                  routes={ROUTE: first, **POPULAR})
        assert not find(out["body"], cls="bookrs-more")
        assert find(out["body"], cls="bookrs-show-more")

    def test_opac_main_pl_is_the_homepage_too(self):
        out = run(path="/cgi-bin/koha/opac-main.pl", page=MAIN_COLUMN, routes=POPULAR)
        assert find(out["body"], cls="bookrs-panel")

    def test_nothing_is_shown_when_the_service_is_down(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE,
                  routes={ROUTE: {"network_error": True}, f"{API}/works/popular": {"network_error": True}})
        assert not find(out["body"], cls="bookrs-panel")


BECAUSE = "/api/v1/contrib/bookrs/because"


def because(*rows):
    return {"status": 200, "body": {"ratings_used": 40, "liked": 30, "rows": [
        {"anchor": {"title": anchor, "rating": stars, "biblionumber": "1"},
         "results": books(*titles)} for anchor, stars, titles in rows]}}


class TestBecauseYouRated:
    ROWS = because(("The Hobbit", 5, ("Like Hobbit A", "Like Hobbit B")),
                   ("Dune", 4, ("Like Dune A",)))

    def test_rows_follow_the_patrons_list(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: self.ROWS, **POPULAR})
        main = find(out["body"], cls="maincontent")[0]
        heads = [text(find(p, cls="bookrs-heading")[0]) for p in main["children"][:3]]
        assert heads == ["Recommended for you", "Because you rated The Hobbit",
                         "Because you rated Dune"]
        assert main["children"][3]["id"] == "news"                  # all above the news
        hobbit = main["children"][1]
        assert titles(hobbit) == ["Like Hobbit A", "Like Hobbit B"]
        assert text(find(hobbit, cls="bookrs-note")[0]) == (
            "You gave it 5 stars. These books are close to it in subject.")
        assert text(find(hobbit, cls="bookrs-credit")[0]) == "Chosen from your ratings in this library"

    def test_asked_of_koha_with_the_session_for_two_rows(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: self.ROWS, **POPULAR})
        asked = [r for r in out["requests"] if BECAUSE in r["url"]]
        assert [r["url"] for r in asked] == [BECAUSE + "?limit=24&anchors=2"]
        assert asked[0]["credentials"] == "same-origin"

    def test_one_row_by_default_on_the_latest_liked_book(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE,
                  routes={ROUTE: personal(), BECAUSE: because(("The Hobbit", 5, ("Like Hobbit A",))),
                          **POPULAR})
        assert [r["url"] for r in out["requests"] if BECAUSE in r["url"]] == [
            BECAUSE + "?limit=24&anchors=1"]
        assert len(find(out["body"], cls="bookrs-because")) == 1

    def test_a_visitor_or_an_unrated_patron_is_never_asked(self):
        for main_route in ({"status": 401, "body": {}}, personal("none", 0)):
            out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                      routes={ROUTE: main_route, BECAUSE: self.ROWS, **POPULAR})
            assert not any(BECAUSE in r["url"] for r in out["requests"])
            assert len(find(out["body"], cls="bookrs-panel")) == 1

    def test_a_failure_leaves_the_patrons_list_alone(self):
        for failing in ({"status": 502, "body": {}}, {"network_error": True}):
            out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                      routes={ROUTE: personal(), BECAUSE: failing, **POPULAR})
            panels = find(out["body"], cls="bookrs-panel")
            assert [text(find(p, cls="bookrs-heading")[0]) for p in panels] == ["Recommended for you"]

    def test_a_row_without_books_is_not_shown(self):
        rows = because(("Empty", 5, ()), ("Dune", 4, ("Like Dune A",)))
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: rows, **POPULAR})
        heads = [text(find(p, cls="bookrs-heading")[0])
                 for p in find(out["body"], cls="bookrs-panel")]
        assert heads == ["Recommended for you", "Because you rated Dune"]

    def test_without_the_route_nothing_is_asked(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, routes={ROUTE: personal(), **POPULAR})
        assert not any(BECAUSE in r["url"] for r in out["requests"])

    def test_inside_a_placeholder_too(self):
        page = MAIN_COLUMN + [{"tag": "div", "id": "bookrs-home", "parent": "main"}]
        out = run(page=page, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: self.ROWS, **POPULAR})
        holder = find(out["body"], id="bookrs-home")[0]
        assert [c["class"] for c in holder["children"]] == [
            "bookrs-panel", "bookrs-panel bookrs-because", "bookrs-panel bookrs-because"]


class TestHomepageUnrated:
    def test_an_unrated_patron_sees_popular_books_said_as_such(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, for_you_url="/x",
                  routes={ROUTE: personal("none", 0), **POPULAR})
        panel = find(out["body"], cls="bookrs-panel")[0]
        assert text(find(panel, cls="bookrs-heading")[0]) == "Popular in this library"
        assert text(find(panel, cls="bookrs-credit")[0]) == "Suggestions from this library's own catalogue"
        assert not find(panel, cls="bookrs-more")


class TestNotes:
    @pytest.mark.parametrize("method,n,expected", [
        ("full", 40, "Based on your 40 ratings."),
        ("few", 1, "Based on your 1 rating so far."),
        ("few", 3, "Based on your 3 ratings so far."),
        ("none", 0, "You have not rated any books yet"),
    ])
    def test_the_note_says_what_the_list_stands_on(self, method, n, expected):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, routes={ROUTE: personal(method, n), **POPULAR})
        assert text(find(out["body"], cls="bookrs-note")[0]).startswith(expected)


FOR_YOU = [{"tag": "div", "id": "bookrs-for-you", "text": "Loading recommendations..."}]


class TestForYouPage:
    def test_a_patron_sees_up_to_24_of_their_own(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", search="?page_id=1", page=FOR_YOU,
                  patron_route=ROUTE, routes={ROUTE: personal(), **POPULAR})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert not find(holder, tag="#text")                       # placeholder text replaced
        assert titles(holder) == ["Mine A", "Mine B"]
        assert out["requests"][0]["url"] == ROUTE + "?limit=24"

    def test_the_page_title_is_not_repeated_over_the_patrons_list(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                  routes={ROUTE: personal(), **POPULAR})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert not find(holder, cls="bookrs-heading")
        assert text(find(holder, cls="bookrs-credit")[0]) == "Chosen from your ratings in this library"

    def test_a_patron_with_no_ratings_is_not_told_the_list_is_theirs(self):
        """Logged in, nothing rated: Koha sends the popular list. Neither
        the heading nor the credit may claim it was chosen for them."""
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                  routes={ROUTE: personal("none", 0, ("Pop A", "Pop B")), **POPULAR})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert text(find(holder, cls="bookrs-heading")[0]) == "Popular in this library"
        assert text(find(holder, cls="bookrs-note")[0]).startswith("You have not rated any books yet")
        assert text(find(holder, cls="bookrs-credit")[0]) == "Suggestions from this library's own catalogue"
        assert "Log in" not in text(holder)

    def test_a_visitor_is_invited_to_log_in_and_shown_popular_books(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                  routes={ROUTE: {"status": 401, "body": {}}, **POPULAR})
        holder = find(out["body"], id="bookrs-for-you")[0]
        invite = holder["children"][0]
        assert find(invite, tag="a")[0]["href"] == "/cgi-bin/koha/opac-user.pl"
        assert "Log in to see books chosen for you" in text(invite)
        assert titles(holder) == ["Pop A", "Pop B"]

    def test_no_login_invitation_when_logging_in_would_not_help(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, routes=POPULAR)
        assert "Log in" not in text(find(out["body"], id="bookrs-for-you")[0])

    def test_a_failure_is_said_plainly(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                  routes={ROUTE: {"status": 502, "body": {}},
                          f"{API}/works/popular": {"status": 503, "body": {}}})
        assert text(find(out["body"], id="bookrs-for-you")[0]) == \
            "Recommendations are not available right now."


def page_of(*titles, start, more):
    """A page of a longer list: its own record numbers, and whether more follow."""
    return {"status": 200, "body": {"method": "full", "ratings_used": 40, "explanation": "...",
                                    "has_more": more, "results": [
        {"title": t, "authors": [f"Author of {t}"], "biblionumber": str(start + i)}
        for i, t in enumerate(titles)]}}


class TestShowMore:
    FIRST = page_of("Mine A", "Mine B", start=1, more=True)

    def _run(self, routes, clicks=("bookrs-show-more",), **kw):
        return run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                   clicks=list(clicks), routes={**routes, **POPULAR}, **kw)

    def test_a_list_with_more_offers_to_show_more(self):
        out = self._run({ROUTE: self.FIRST}, clicks=())
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert text(find(holder, cls="bookrs-show-more")[0]) == "Show more"
        assert text(find(holder, cls="bookrs-count")[0]) == "Showing 2 books."

    def test_show_more_adds_the_next_page_to_the_same_list(self):
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": page_of("Mine C", start=3, more=True)})
        holder = find(out["body"], id="bookrs-for-you")[0]
        lists = find(holder, cls="bookrs-list")
        assert len(lists) == 1 and titles(lists[0]) == ["Mine A", "Mine B", "Mine C"]
        assert text(find(holder, cls="bookrs-count")[0]) == "Showing 3 books."
        asked = [r for r in out["requests"] if "offset=2" in r["url"]]
        assert asked and asked[0]["credentials"] == "same-origin"     # through Koha
        assert text(find(holder, cls="bookrs-show-more")[0]) == "Show more"

    def test_the_last_page_takes_the_button_away(self):
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": page_of("Mine C", start=3, more=False)})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert not find(holder, cls="bookrs-show-more")
        assert titles(holder) == ["Mine A", "Mine B", "Mine C"]

    def test_a_list_without_more_has_no_button(self):
        out = self._run({ROUTE: page_of("Mine A", start=1, more=False)}, clicks=())
        assert not find(out["body"], cls="bookrs-show-more")

    def test_a_book_already_shown_is_not_added_twice(self):
        again = {"status": 200, "body": {"method": "full", "ratings_used": 40, "has_more": True,
                 "results": [{"title": "Mine B", "authors": [], "biblionumber": "2"},
                             {"title": "Mine C", "authors": [], "biblionumber": "3"}]}}
        out = self._run({ROUTE: self.FIRST, ROUTE + "?limit=24&offset=2": again})
        assert titles(find(out["body"], id="bookrs-for-you")[0]) == ["Mine A", "Mine B", "Mine C"]

    def test_a_failure_offers_to_try_again(self):
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": {"status": 502, "body": {}}})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert text(find(holder, cls="bookrs-show-more")[0]) == "Could not load more. Try again"
        assert titles(holder) == ["Mine A", "Mine B"]

    def test_show_less_appears_once_more_is_shown(self):
        out = self._run({ROUTE: self.FIRST}, clicks=())
        assert not find(out["body"], cls="bookrs-show-less")
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": page_of("Mine C", start=3, more=True)})
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert [text(b) for b in find(holder, cls="bookrs-buttons")[0]["children"]] == [
            "Show more", "Show less"]

    def test_show_less_goes_back_to_the_first_page(self):
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": page_of("Mine C", start=3, more=False)},
                        clicks=("bookrs-show-more", "bookrs-show-less"))
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert titles(holder) == ["Mine A", "Mine B"]
        assert text(find(holder, cls="bookrs-count")[0]) == "Showing 2 books."
        assert not find(holder, cls="bookrs-show-less")
        # The last page had taken "Show more" away; going back offers it again.
        assert text(find(holder, cls="bookrs-show-more")[0]) == "Show more"

    def test_after_show_less_show_more_asks_for_the_second_page_again(self):
        out = self._run({ROUTE: self.FIRST,
                         ROUTE + "?limit=24&offset=2": page_of("Mine C", start=3, more=False)},
                        clicks=("bookrs-show-more", "bookrs-show-less", "bookrs-show-more"))
        holder = find(out["body"], id="bookrs-for-you")[0]
        assert titles(holder) == ["Mine A", "Mine B", "Mine C"]
        assert len([r for r in out["requests"] if "offset=2" in r["url"]]) == 2

    def test_a_visitor_pages_the_popular_list(self):
        popular_more = {f"{API}/works/popular": {"status": 200, "body": {
            "has_more": True, "results": books("Pop A", "Pop B")}}}
        second = {f"{API}/works/popular?limit=24&source_id=54&offset=2": {"status": 200, "body": {
            "has_more": False, "results": [{"title": "Pop C", "authors": [], "biblionumber": "9"}]}}}
        out = run(path="/cgi-bin/koha/opac-page.pl", page=FOR_YOU, patron_route=ROUTE,
                  clicks=["bookrs-show-more"],
                  routes={ROUTE: {"status": 401, "body": {}}, **popular_more, **second})
        assert titles(find(out["body"], id="bookrs-for-you")[0]) == ["Pop A", "Pop B", "Pop C"]


SEMANTIC = [{"tag": "div", "id": "bookrs-semantic-search"}]
SEARCH = {f"{API}/search/semantic": {"status": 200,
                                     "body": {"results": books("Near A", "Near B", "Near C", score=0.8)}}}


class TestSearchByMeaningPage:
    def test_without_a_query_it_offers_the_form_and_asks_nothing(self):
        out = run(path="/cgi-bin/koha/opac-page.pl", search="?page_id=2", page=SEMANTIC)
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        form = find(holder, tag="form")[0]
        assert form["attrs"] == {"method": "get", "action": "/cgi-bin/koha/opac-page.pl"}
        hidden = [c["attrs"] for c in form["children"] if c["attrs"].get("type") == "hidden"]
        assert hidden == [{"type": "hidden", "name": "page_id", "value": "2"}]
        assert find(form, cls="bookrs-search-input")[0]["attrs"]["name"] == "bq"
        assert not out["requests"]

    def test_a_query_is_searched_by_meaning_and_listed(self):
        out = run(path="/cgi-bin/koha/opac-page.pl",
                  search="?page_id=2&bq=a+boy+wizard+at+school", page=SEMANTIC, routes=SEARCH)
        assert out["requests"][0]["url"] == (f"{API}/search/semantic?q=a%20boy%20wizard%20at%20school"
                                             "&limit=24&min_score=0.35&source_id=54")
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert titles(holder) == ["Near A", "Near B", "Near C"]
        status = find(holder, cls="bookrs-note")[0]
        assert text(status) == ("The 3 books in this catalogue closest in meaning to "
                                "“a boy wizard at school”, best match first.")
        assert find(holder, cls="bookrs-search-input")[0]["attrs"]["value"] == "a boy wizard at school"
        hidden = [c["attrs"]["name"] for c in find(holder, tag="input") if c["attrs"].get("type") == "hidden"]
        assert hidden == ["page_id"]                               # bq is not duplicated

    def test_a_weak_best_match_is_not_called_close(self):
        """A title the catalogue does not hold still gets a ranked list;
        the page must not call it close."""
        out = run(path="/x", search="?bq=the+art+of+war+by+sun+tzu", page=SEMANTIC,
                  routes={f"{API}/search/semantic": {"status": 200,
                          "body": {"results": books("War and Peace", "The Winds of War", score=0.45)}}})
        status = text(find(out["body"], cls="bookrs-note")[0])
        assert status == ("No book in this catalogue is a close match for "
                          "“the art of war by sun tzu”. These are the nearest it has, "
                          "best match first.")
        assert titles(find(out["body"], id="bookrs-semantic-search")[0]) == ["War and Peace", "The Winds of War"]

    def test_the_bar_for_close_is_the_record_pages_own(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, min_score="0.4",
                  routes={f"{API}/search/semantic": {"status": 200,
                          "body": {"results": books("A", score=0.45)}}})
        assert text(find(out["body"], cls="bookrs-note")[0]).startswith("The 1 book in this catalogue")

    def test_nothing_close_is_said_plainly(self):
        out = run(path="/x", search="?bq=zzzz", page=SEMANTIC,
                  routes={f"{API}/search/semantic": {"status": 200, "body": {"results": []}}})
        assert text(find(out["body"], cls="bookrs-note")[0]) == \
            "Nothing in this catalogue is close in meaning to “zzzz”."

    def test_a_failure_is_said_plainly(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC,
                  routes={f"{API}/search/semantic": {"status": 500, "body": {}}})
        assert text(find(out["body"], cls="bookrs-note")[0]) == \
            "Search by meaning is not available right now."

    def test_the_page_never_asks_for_the_patrons_list(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_route=ROUTE, routes=SEARCH)
        assert not any(ROUTE in r["url"] for r in out["requests"])


SEARCH_ROUTE = "/api/v1/contrib/bookrs/search"


def mine_search(method="full", n=40, titles=("Taste A", "Taste B"), scores=(0.70, 0.80)):
    results = books(*titles)
    for b, sc in zip(results, scores):
        b["score"] = sc
    return {"status": 200, "body": {"query": "q", "method": method, "ratings_used": n,
                                    "count": len(results), "results": results}}


class TestPersonalSearchPage:
    def test_a_patrons_search_is_asked_of_koha_with_the_session(self):
        out = run(path="/x", search="?bq=wizard+school", page=SEMANTIC,
                  patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: mine_search(), **SEARCH})
        first = out["requests"][0]
        assert first["url"] == SEARCH_ROUTE + "?q=wizard%20school&limit=24&min_score=0.35"
        assert first["credentials"] == "same-origin"
        assert not any("/search/semantic" in r["url"] for r in out["requests"])

    def test_the_patrons_order_is_kept_and_said(self):
        out = run(path="/x", search="?bq=wizard+school", page=SEMANTIC,
                  patron_search_route=SEARCH_ROUTE, routes={SEARCH_ROUTE: mine_search(), **SEARCH})
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert titles(holder) == ["Taste A", "Taste B"]
        notes = [text(n) for n in find(holder, cls="bookrs-note")]
        assert notes[0] == "The 2 books in this catalogue closest in meaning to “wizard school”."
        assert notes[1] == ("Ordered by meaning and by your 40 ratings: "
                            "books like the ones you have rated move up.")

    def test_closeness_is_judged_on_the_best_score_not_the_first(self):
        """Taste can put a weaker match first; the page must not then
        call the whole list weak."""
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: mine_search(scores=(0.40, 0.80))})
        assert not text(find(out["body"], cls="bookrs-note")[0]).startswith("No book")

    def test_a_weak_personal_search_does_not_say_best_match_first(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: mine_search(scores=(0.40, 0.45))})
        status = text(find(out["body"], cls="bookrs-note")[0])
        assert status == "No book in this catalogue is a close match for “wizards”. These are the nearest it has."

    def test_a_search_taste_did_not_reorder_is_not_called_theirs(self):
        """Words that found no close match come back in plain meaning
        order (reordered false). The page then says "best match first",
        as for anyone else, and not that the order is the patron's."""
        answer = mine_search(titles=("Writing A", "Writing B"), scores=(0.45, 0.40))
        answer["body"]["reordered"] = False
        out = run(path="/x", search="?bq=the+art+of+coding", page=SEMANTIC,
                  patron_search_route=SEARCH_ROUTE, routes={SEARCH_ROUTE: answer})
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        notes = [text(n) for n in find(holder, cls="bookrs-note")]
        assert not any("Ordered by" in n for n in notes)
        assert notes[0] == ("No book in this catalogue is a close match for “the art of "
                            "coding”. These are the nearest it has, best match first.")
        assert titles(holder) == ["Writing A", "Writing B"]

    def test_a_search_taste_did_reorder_is_said_to_be_theirs(self):
        answer = mine_search()
        answer["body"]["reordered"] = True
        out = run(path="/x", search="?bq=wizard+school", page=SEMANTIC,
                  patron_search_route=SEARCH_ROUTE, routes={SEARCH_ROUTE: answer})
        notes = [text(n) for n in find(find(out["body"], id="bookrs-semantic-search")[0],
                                        cls="bookrs-note")]
        assert notes[1] == ("Ordered by meaning and by your 40 ratings: "
                            "books like the ones you have rated move up.")

    def test_books_below_the_page_floor_are_dropped_on_both_paths(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: mine_search(titles=("Near", "Far"), scores=(0.80, 0.10))})
        assert titles(find(out["body"], id="bookrs-semantic-search")[0]) == ["Near"]

    def test_a_patron_with_no_ratings_is_not_told_the_order_is_theirs(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: mine_search(method="none", n=0, scores=(0.8, 0.7))})
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert not any("Ordered by" in text(n) for n in find(holder, cls="bookrs-note"))
        assert text(find(holder, cls="bookrs-note")[0]).endswith("best match first.")

    def test_a_visitor_gets_the_plain_search(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: {"status": 401, "body": {}}, **SEARCH})
        assert any("/search/semantic" in r["url"] for r in out["requests"])
        assert titles(find(out["body"], id="bookrs-semantic-search")[0]) == ["Near A", "Near B", "Near C"]

    def test_a_failing_personal_search_falls_back_to_the_plain_one(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  routes={SEARCH_ROUTE: {"status": 502, "body": {}}, **SEARCH})
        assert titles(find(out["body"], id="bookrs-semantic-search")[0]) == ["Near A", "Near B", "Near C"]


class TestLinks:
    def test_search_results_link_to_the_same_words_by_meaning(self):
        page = [{"tag": "div", "id": "numresults", "text": "Your search returned 3 results."},
                {"tag": "div", "id": "userresults"}]
        out = run(path="/cgi-bin/koha/opac-search.pl", search="?q=wizard+school", page=page,
                  semantic_url="/cgi-bin/koha/opac-page.pl?page_id=2",
                  routes={f"{API}/search/semantic": {"status": 200, "body": {"results": []}}})
        offer = find(out["body"], cls="bookrs-offer")[0]
        a = find(offer, tag="a")[0]
        assert a["href"] == "/cgi-bin/koha/opac-page.pl?page_id=2&bq=wizard%20school"
        assert text(a) == "Search for “wizard school” by meaning instead"

    def test_the_account_menu_gains_a_link(self):
        page = [{"tag": "div", "id": "menu", "name": "menu"},
                {"tag": "ul", "parent": "menu", "name": "list"},
                {"tag": "li", "parent": "list", "text": "Summary"}]
        out = run(path="/cgi-bin/koha/opac-user.pl", page=page, for_you_url="/for-you")
        items = find(out["body"], tag="li")
        assert [text(i) for i in items] == ["Summary", "Recommended for you"]
        assert find(items[1], tag="a")[0]["href"] == "/for-you"

    def test_no_menu_link_without_a_page_to_link_to(self):
        page = [{"tag": "div", "id": "menu", "name": "menu"}, {"tag": "ul", "parent": "menu"}]
        out = run(path="/cgi-bin/koha/opac-user.pl", page=page)
        assert not find(out["body"], tag="li")

    def test_record_pages_are_unchanged(self):
        out = run(path="/cgi-bin/koha/opac-detail.pl", search="?biblionumber=7",
                  routes={f"{API}/works/by-record-id/7": {"status": 200, "body": {"id": 3}},
                          f"{API}/works/3/similar": {"status": 200, "body": {"results": books("Sim")}}})
        assert [r["url"] for r in out["requests"]] == [
            f"{API}/works/by-record-id/7?source_id=54", f"{API}/works/3/similar?limit=6"]
        assert titles(out["body"]) == ["Sim"]


READERS = "/api/v1/contrib/bookrs/readers-like-you"


def readers_page(*titles, start=900, more=False, readers=50):
    return {"status": 200, "body": {"readers": readers, "ratings_used": 40, "offset": 0,
                                    "has_more": more, "results": [
        {"title": t, "authors": [f"Author of {t}"], "biblionumber": str(start + i),
         "liked_by": 9 - i} for i, t in enumerate(titles)]}}


class TestReadersLikeYou:
    def _run(self, readers, clicks=(), **kw):
        return run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                   patron_readers_route=READERS, clicks=list(clicks),
                   routes={ROUTE: personal(), BECAUSE: TestBecauseYouRated.ROWS,
                           **readers, **POPULAR}, **kw)

    def test_last_under_the_because_rows(self):
        out = self._run({READERS: readers_page("Liked A", "Liked B")})
        main = find(out["body"], cls="maincontent")[0]
        heads = [text(find(p, cls="bookrs-heading")[0]) for p in main["children"][:4]]
        assert heads == ["Recommended for you", "Because you rated The Hobbit",
                         "Because you rated Dune", "Readers like you also liked"]
        assert main["children"][4]["id"] == "news"
        row = main["children"][3]
        assert titles(row) == ["Liked A", "Liked B"]
        assert text(find(row, cls="bookrs-note")[0]) == (
            "Books rated 4 or 5 stars by the 50 readers whose ratings are closest to yours.")
        assert [text(s) for s in find(row, cls="bookrs-signal")] == [
            "Liked by 9 readers like you", "Liked by 8 readers like you"]

    def test_asked_of_koha_with_the_session(self):
        out = self._run({READERS: readers_page("Liked A")})
        asked = [r for r in out["requests"] if READERS in r["url"]]
        assert [r["url"] for r in asked] == [READERS + "?limit=6"]
        assert asked[0]["credentials"] == "same-origin"

    def test_show_more_pages_through_koha(self):
        out = self._run({READERS: readers_page("Liked A", more=True),
                         READERS + "?limit=6&offset=1": readers_page("Liked B", start=901)},
                        clicks=("bookrs-show-more",))
        row = find(out["body"], cls="bookrs-readers")[0]
        assert titles(row) == ["Liked A", "Liked B"]
        assert not find(row, cls="bookrs-show-more")

    def test_an_empty_list_or_a_failure_shows_no_row(self):
        for answer in (readers_page(), {"status": 502, "body": {}}, {"network_error": True}):
            out = self._run({READERS: answer})
            heads = [text(find(p, cls="bookrs-heading")[0])
                     for p in find(out["body"], cls="bookrs-panel")]
            assert heads == ["Recommended for you", "Because you rated The Hobbit",
                             "Because you rated Dune"]

    def test_a_visitor_or_an_unrated_patron_is_never_asked(self):
        for main_route in ({"status": 401, "body": {}}, personal("none", 0)):
            out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_readers_route=READERS,
                      routes={ROUTE: main_route, READERS: readers_page("Liked A"), **POPULAR})
            assert not any(READERS in r["url"] for r in out["requests"])

    def test_without_the_because_rows_it_follows_the_patrons_list(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_readers_route=READERS,
                  routes={ROUTE: personal(), READERS: readers_page("Liked A"), **POPULAR})
        main = find(out["body"], cls="maincontent")[0]
        assert [text(find(p, cls="bookrs-heading")[0]) for p in main["children"][:2]] == [
            "Recommended for you", "Readers like you also liked"]


GENRE = "/api/v1/contrib/bookrs/genre"
GENRES = {f"{API}/genres?": {"status": 200, "body": {"genres": [
    {"name": "fiction", "books": 9, "rated_books": 5},
    {"name": "fantasy, paranormal", "books": 7, "rated_books": 4},
    {"name": "poetry", "books": 2, "rated_books": 0}]}}}


def shelf(*titles, more=False, start=700, **extra):
    return {"status": 200, "body": {"offset": 0, "has_more": more, **extra, "results": [
        {"title": t, "authors": [f"Author of {t}"], "biblionumber": str(start + i)}
        for i, t in enumerate(titles)]}}


class TestBrowseByGenre:
    PUBLIC = {f"{API}/genres/popular?limit=6&genre=fiction": shelf("Fic A", "Fic B", more=True),
              f"{API}/genres/popular?limit=6&genre=fantasy%2C%20paranormal": shelf("Fan A")}

    def _panel(self, out):
        return find(out["body"], cls="bookrs-genres")[0]

    def test_a_visitor_sees_the_largest_genre_and_a_button_for_each_rated_one(self):
        out = run(page=MAIN_COLUMN, routes={**GENRES, **self.PUBLIC, **POPULAR})
        main = find(out["body"], cls="maincontent")[0]
        heads = [text(find(p, cls="bookrs-heading")[0]) for p in main["children"][:2]]
        assert heads == ["Popular in this library", "Browse by genre"]
        panel = self._panel(out)
        buttons = find(panel, cls="bookrs-genre")
        assert [text(b) for b in buttons] == ["Fiction", "Fantasy, paranormal"]   # none for poetry
        assert [b["attrs"]["aria-pressed"] for b in buttons] == ["true", "false"]
        assert titles(panel) == ["Fic A", "Fic B"]
        assert text(find(panel, cls="bookrs-note")[0]) == (
            "The books in Fiction most rated by readers here.")
        assert find(panel, cls="bookrs-show-more")

    def test_a_button_shows_that_genre_in_place(self):
        out = run(page=MAIN_COLUMN, clicks=["bookrs-genre-1"],
                  routes={**GENRES, **self.PUBLIC, **POPULAR})
        panel = self._panel(out)
        assert titles(panel) == ["Fan A"]
        assert [b["attrs"]["aria-pressed"] for b in find(panel, cls="bookrs-genre")] == [
            "false", "true"]
        assert len(find(panel, cls="bookrs-genre-shelf")) == 1

    def test_show_more_in_a_genre(self):
        out = run(page=MAIN_COLUMN, clicks=["bookrs-show-more"], routes={
            **GENRES, **self.PUBLIC, **POPULAR,
            f"{API}/genres/popular?limit=6&genre=fiction&source_id=54&offset=2": shelf("Fic C", start=800)})
        assert titles(self._panel(out)) == ["Fic A", "Fic B", "Fic C"]

    def test_a_patron_starts_on_their_favourite_less_their_own_books(self):
        mine = shelf("Fan B", favourite={"name": "fantasy, paranormal", "liked": 3},
                     genre="fantasy, paranormal")
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_genre_route=GENRE,
                  routes={ROUTE: personal(), GENRE: mine, **GENRES, **POPULAR})
        panel = self._panel(out)
        assert titles(panel) == ["Fan B"]
        assert text(find(panel, cls="bookrs-note")[0]) == (
            "Your favourite genre: you gave 3 books in it 4 or 5 stars. "
            "The books in Fantasy, paranormal most rated by readers here, less the ones you rated.")
        asked = [r for r in out["requests"] if GENRE in r["url"]]
        assert asked[0]["url"] == GENRE + "?limit=6" and asked[0]["credentials"] == "same-origin"
        main = find(out["body"], cls="maincontent")[0]
        assert text(find(main["children"][-2], cls="bookrs-heading")[0]) == "Browse by genre"
        assert main["children"][-1]["id"] == "news"

    def test_a_patron_without_a_favourite_starts_on_the_largest(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_genre_route=GENRE,
                  routes={ROUTE: personal(), GENRE + "?limit=6&genre=fiction": shelf("Fic Z"),
                          GENRE: shelf(favourite=None, genre=None), **GENRES, **POPULAR})
        assert titles(self._panel(out)) == ["Fic Z"]

    def test_if_the_patron_route_fails_the_public_list_is_shown(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_genre_route=GENRE,
                  routes={ROUTE: personal(), GENRE: {"status": 502, "body": {}},
                          **GENRES, **self.PUBLIC, **POPULAR})
        assert titles(self._panel(out)) == ["Fic A", "Fic B"]

    def test_no_genres_no_panel(self):
        out = run(page=MAIN_COLUMN, routes={f"{API}/genres?": {"status": 200, "body": {"genres": []}},
                                            **POPULAR})
        assert not find(out["body"], cls="bookrs-genres")


SEARCHED = "/api/v1/contrib/bookrs/searched"


def searched(*rows, reordered=True):
    return {"status": 200, "body": {"searches": len(rows), "rows": [
        {"query": q, "reordered": reordered, "results": [
            {"title": t, "authors": [f"Author of {t}"], "biblionumber": str(600 + i), "score": s}
            for i, (t, s) in enumerate(found)]} for q, found in rows]}}


class TestBecauseYouSearched:
    ROWS = searched(("chinese war strategy", (("Art of War", 0.71), ("Wiles of War", 0.66),
                                               ("Far Away", 0.40))))

    def test_after_because_you_rated_before_readers_like_you(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  patron_searched_route=SEARCHED, patron_readers_route=READERS,
                  routes={ROUTE: personal(), BECAUSE: TestBecauseYouRated.ROWS,
                          SEARCHED: self.ROWS, READERS: readers_page("Liked A"), **POPULAR})
        main = find(out["body"], cls="maincontent")[0]
        heads = [text(find(p, cls="bookrs-heading")[0]) for p in main["children"][:5]]
        assert heads == ["Recommended for you", "Because you rated The Hobbit",
                         "Because you rated Dune", "Because you searched “chinese war strategy”",
                         "Readers like you also liked"]
        row = main["children"][3]
        # Below data-min-score (0.55): not shown, as no unasked suggestion is.
        assert titles(row) == ["Art of War", "Wiles of War"]
        assert text(find(row, cls="bookrs-note")[0]) == (
            "Books close in meaning to your search, ordered by your ratings.")
        assert text(find(row, cls="bookrs-credit")[0]) == "Chosen from your searches in this library"

    def test_asked_of_koha_with_the_session(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_searched_route=SEARCHED,
                  routes={ROUTE: personal(), SEARCHED: self.ROWS, **POPULAR})
        asked = [r for r in out["requests"] if SEARCHED in r["url"]]
        assert [r["url"] for r in asked] == [SEARCHED + "?limit=24&rows=1"]
        assert asked[0]["credentials"] == "same-origin"

    def test_a_patron_with_no_ratings_still_sees_their_search(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_searched_route=SEARCHED,
                  routes={ROUTE: personal("none", 0),
                          SEARCHED: searched(("poems", (("Odes", 0.6),)), reordered=False),
                          **POPULAR})
        panel = find(out["body"], cls="bookrs-searched")[0]
        assert titles(panel) == ["Odes"]
        assert text(find(panel, cls="bookrs-note")[0]) == "Books close in meaning to your search."

    def test_a_visitor_is_never_asked(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_searched_route=SEARCHED,
                  routes={ROUTE: {"status": 401, "body": {}}, SEARCHED: self.ROWS, **POPULAR})
        assert not any(SEARCHED in r["url"] for r in out["requests"])

    def test_nothing_close_or_a_failure_shows_no_row(self):
        for answer in (searched(("coding", (("Far", 0.3),))), {"status": 502, "body": {}},
                       {"network_error": True}, searched()):
            out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_searched_route=SEARCHED,
                      routes={ROUTE: personal(), SEARCHED: answer, **POPULAR})
            assert not find(out["body"], cls="bookrs-searched")


class TestMostReadFirst:
    POPULAR_SEARCH = {f"{API}/search/semantic": {"status": 200, "body": {"sort": "popular", "results": [
        {"title": "Art of War", "authors": ["Sun Tzu"], "biblionumber": "1", "score": 0.74, "readers": 812},
        {"title": "Wiles of War", "authors": ["X"], "biblionumber": "2", "score": 0.84, "readers": 3},
        {"title": "New Book", "authors": ["Y"], "biblionumber": "3", "score": 0.80, "readers": 0}]}}}

    def test_the_order_is_a_choice_on_the_form_closest_by_default(self):
        out = run(path="/x", search="?page_id=8&bq=wizards", page=SEMANTIC, routes=SEARCH)
        select = find(out["body"], cls="bookrs-sort")[0]
        assert select["attrs"]["name"] == "bsort"
        options = [(o["attrs"]["value"], text(o), o["attrs"].get("selected")) for o in select["children"]]
        assert options == [("meaning", "Closest in meaning", "selected"),
                           ("popular", "Most read first", None)]
        assert "sort=" not in out["requests"][0]["url"]

    def test_most_read_first_is_asked_said_and_shown(self):
        out = run(path="/x", search="?page_id=8&bq=chinese+war+strategy&bsort=popular",
                  page=SEMANTIC, routes=self.POPULAR_SEARCH)
        assert out["requests"][0]["url"].endswith("&source_id=54&sort=popular")
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert titles(holder) == ["Art of War", "Wiles of War", "New Book"]
        notes = [text(n) for n in find(holder, cls="bookrs-note")]
        assert notes == ["The 3 close matches in this catalogue to “chinese war strategy”, "
                         "most read first.",
                         "Books close in meaning to your words, ordered by how many readers here rated them."]
        assert [text(s) for s in find(holder, cls="bookrs-signal")] == [
            "Rated by 812 readers here", "Rated by 3 readers here", "Not rated here yet"]
        selected = [o["attrs"]["value"] for o in find(holder, cls="bookrs-sort")[0]["children"]
                    if o["attrs"].get("selected")]
        assert selected == ["popular"]
        hidden = [c["attrs"]["name"] for c in find(holder, tag="input") if c["attrs"].get("type") == "hidden"]
        assert hidden == ["page_id"]                     # bsort is the select, not repeated

    def test_a_patrons_most_read_first_goes_through_koha(self):
        mine = {"status": 200, "body": {"method": "full", "ratings_used": 5, "reordered": False,
                                        "sort": "popular", "results": [
            {"title": "Art of War", "authors": [], "biblionumber": "1", "score": 0.74, "readers": 812}]}}
        out = run(path="/x", search="?bq=chinese+war&bsort=popular", page=SEMANTIC,
                  patron_search_route=SEARCH_ROUTE, routes={SEARCH_ROUTE: mine})
        assert out["requests"][0]["url"] == SEARCH_ROUTE + "?q=chinese%20war&limit=24&min_score=0.35&sort=popular"
        notes = [text(n) for n in find(out["body"], cls="bookrs-note")]
        assert not any("your 5 ratings" in n for n in notes)

    def test_when_nothing_is_close_it_says_the_order_is_meaning(self):
        out = run(path="/x", search="?bq=zzzz&bsort=popular", page=SEMANTIC,
                  routes={f"{API}/search/semantic": {"status": 200, "body": {
                      "sort": "meaning", "results": books("Far A", score=0.5)}}})
        notes = [text(n) for n in find(out["body"], cls="bookrs-note")]
        assert notes[-1] == ("Nothing is close enough in meaning to order by readers, "
                             "so these are in meaning order.")



class TestShowMoreOnTheHomepage:
    EIGHT = because(("The Hobbit", 5, tuple(f"Like Hobbit {c}" for c in "ABCDEFGH")))

    def test_a_row_shows_six_and_offers_the_rest(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: self.EIGHT, **POPULAR})
        row = find(out["body"], cls="bookrs-because")[0]
        assert titles(row) == [f"Like Hobbit {c}" for c in "ABCDEF"]
        assert text(find(row, cls="bookrs-count")[0]) == "Showing 6 books."
        assert text(find(row, cls="bookrs-show-more")[0]) == "Show more"

    def test_show_more_then_less_in_a_row_asks_nothing_more(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  clicks=["bookrs-show-more"],
                  routes={ROUTE: personal(), BECAUSE: self.EIGHT, **POPULAR})
        row = find(out["body"], cls="bookrs-because")[0]
        assert titles(row) == [f"Like Hobbit {c}" for c in "ABCDEFGH"]
        assert not find(row, cls="bookrs-show-more")
        assert text(find(row, cls="bookrs-show-less")[0]) == "Show less"
        assert len([r for r in out["requests"] if BECAUSE in r["url"]]) == 1
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  clicks=["bookrs-show-more", "bookrs-show-less"],
                  routes={ROUTE: personal(), BECAUSE: self.EIGHT, **POPULAR})
        assert titles(find(out["body"], cls="bookrs-because")[0]) == [
            f"Like Hobbit {c}" for c in "ABCDEF"]

    def test_a_row_of_six_or_fewer_has_no_button(self):
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE, because_rows="2",
                  routes={ROUTE: personal(), BECAUSE: TestBecauseYouRated.ROWS, **POPULAR})
        assert not find(find(out["body"], cls="bookrs-because")[0], cls="bookrs-show-more")

    def test_the_patrons_list_on_the_homepage_pages_too(self):
        first = {"status": 200, "body": {"method": "full", "ratings_used": 40, "has_more": True,
                                         "results": books("Mine A", "Mine B")}}
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, clicks=["bookrs-show-more"],
                  routes={ROUTE: first, ROUTE + "?limit=6&offset=2": page_of("Mine C", start=9, more=False),
                          **POPULAR})
        panel = find(out["body"], cls="maincontent")[0]["children"][0]
        assert titles(panel) == ["Mine A", "Mine B", "Mine C"]
        assert text(find(panel, cls="bookrs-show-less")[0]) == "Show less"

    def test_a_visitors_popular_list_pages_too(self):
        out = run(page=MAIN_COLUMN, routes={f"{API}/works/popular": {"status": 200, "body": {
            "has_more": True, "results": books("Pop A", "Pop B")}}})
        panel = find(out["body"], cls="maincontent")[0]["children"][0]
        assert text(find(panel, cls="bookrs-show-more")[0]) == "Show more"



class TestSearchShowMore:
    def _first(self, more=True):
        return {"status": 200, "body": {"sort": "meaning", "has_more": more,
                                        "results": books("Near A", "Near B", score=0.8)}}

    def test_a_search_with_more_offers_it(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC,
                  routes={f"{API}/search/semantic": self._first()})
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert text(find(holder, cls="bookrs-show-more")[0]) == "Show more"
        assert text(find(holder, cls="bookrs-count")[0]) == "Showing 2 books."

    def test_the_next_page_comes_from_the_same_search_then_it_says_it_ended(self):
        nxt = {"status": 200, "body": {"has_more": False, "results": [
            {"title": "Near C", "authors": [], "biblionumber": "77", "score": 0.7}]}}
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, clicks=["bookrs-show-more"],
                  routes={f"{API}/search/semantic": self._first(),
                          f"{API}/search/semantic?q=wizards&limit=24&min_score=0.35&source_id=54&offset=2": nxt})
        holder = find(out["body"], id="bookrs-semantic-search")[0]
        assert titles(holder) == ["Near A", "Near B", "Near C"]
        assert text(find(holder, cls="bookrs-end")[0]) == (
            "These are all the close matches to \u201cwizards\u201d. "
            "For others, try describing the book differently.")
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC,
                  clicks=["bookrs-show-more", "bookrs-show-less"],
                  routes={f"{API}/search/semantic": self._first(),
                          f"{API}/search/semantic?q=wizards&limit=24&min_score=0.35&source_id=54&offset=2": nxt})
        assert not find(out["body"], cls="bookrs-end")

    def test_a_patrons_next_page_goes_through_koha(self):
        first = {"status": 200, "body": {"method": "full", "ratings_used": 5, "reordered": True,
                                         "has_more": True, "results": books("Mine A", score=0.8)}}
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC, patron_search_route=SEARCH_ROUTE,
                  clicks=["bookrs-show-more"],
                  routes={SEARCH_ROUTE: first,
                          SEARCH_ROUTE + "?q=wizards&limit=24&min_score=0.35&offset=1":
                              {"status": 200, "body": {"has_more": False, "results": [
                                  {"title": "Mine B", "authors": [], "biblionumber": "88", "score": 0.7}]}}})
        assert titles(find(out["body"], id="bookrs-semantic-search")[0]) == ["Mine A", "Mine B"]
        later = [r for r in out["requests"] if "offset=1" in r["url"]]
        assert later and later[0]["credentials"] == "same-origin"

    def test_a_search_without_more_has_no_button(self):
        out = run(path="/x", search="?bq=wizards", page=SEMANTIC,
                  routes={f"{API}/search/semantic": self._first(more=False)})
        assert not find(out["body"], cls="bookrs-show-more")


class TestRowEndNotes:
    def test_a_because_row_says_where_it_ends_and_where_to_go(self):
        eight = because(("The Hobbit", 5, tuple(f"Like {c}" for c in "ABCDEFGH")))
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_because_route=BECAUSE,
                  semantic_url="/cgi-bin/koha/opac-page.pl?page_id=8", clicks=["bookrs-show-more"],
                  routes={ROUTE: personal(), BECAUSE: eight, **POPULAR})
        row = find(out["body"], cls="bookrs-because")[0]
        end = find(row, cls="bookrs-end")[0]
        assert text(end) == "These are the 8 books closest to it. For more, search by meaning."
        assert find(end, tag="a")[0]["href"] == "/cgi-bin/koha/opac-page.pl?page_id=8"

    def test_a_searched_row_links_to_the_same_search(self):
        rows = searched(("chinese war", tuple((f"W{c}", 0.7) for c in "ABCDEFG")))
        out = run(page=MAIN_COLUMN, patron_route=ROUTE, patron_searched_route=SEARCHED,
                  semantic_url="/cgi-bin/koha/opac-page.pl?page_id=8", clicks=["bookrs-show-more"],
                  routes={ROUTE: personal(), SEARCHED: rows, **POPULAR})
        end = find(find(out["body"], cls="bookrs-searched")[0], cls="bookrs-end")[0]
        assert find(end, tag="a")[0]["href"] == "/cgi-bin/koha/opac-page.pl?page_id=8&bq=chinese%20war"


def test_a_search_with_more_pages_gives_no_count_at_the_top():
    out = run(path="/x", search="?bq=wizards", page=SEMANTIC, routes={
        f"{API}/search/semantic": {"status": 200, "body": {
            "sort": "meaning", "has_more": True, "results": books("Near A", "Near B", score=0.8)}}})
    status = text(find(out["body"], cls="bookrs-note")[0])
    assert status == "The books in this catalogue closest in meaning to “wizards”, best match first."
    assert text(find(out["body"], cls="bookrs-count")[0]) == "Showing 2 books."
