/*
 * BookRS-Platform OPAC widget.
 *
 * Added to a library's catalogue through Koha's OPACUserJS system
 * preference, which injects script into every OPAC page. That avoids
 * patching templates or forking a theme, so the widget survives a Koha
 * upgrade.
 *
 *   <script src="https://bookrs.library.example/widget.js"
 *           data-api="https://bookrs.library.example"
 *           data-source-id="1"></script>
 *
 * Fails silently. A recommendation panel that does not appear is a
 * disappointment; a JavaScript error on a library's catalogue page is a
 * support ticket.
 */
(function () {
  "use strict";

  if (window.__bookrsLoaded) { return; }
  window.__bookrsLoaded = true;

  var script = document.currentScript;
  if (!script) { return; }

  var API = (script.getAttribute("data-api") || "").replace(/\/$/, "");
  var SOURCE_ID = script.getAttribute("data-source-id") || "";
  var LIMIT = parseInt(script.getAttribute("data-limit") || "6", 10);
  /* Three headings, because the panel is not always making the same
   * claim. "Readers also borrowed" is a statement about this library's
   * patrons; when no result carries circulation evidence it is simply
   * false, and a patron cannot tell. The same is true when the evidence
   * is star ratings: the factors are then learned from what readers
   * rated, and the heading says so. The semantic heading is true in
   * every case, so it is the default, and either claim about readers is
   * earned rather than assumed.
   *
   * An explicit data-heading always wins: a library that has chosen its
   * own wording knows its own catalogue. */
  var HEADING = script.getAttribute("data-heading");
  /* Where a record page keeps its id, and how to link to one. The
   * defaults are Koha's OPAC; the attributes exist for an OPAC whose
   * pages are laid out differently. */
  var RECORD_PARAM = script.getAttribute("data-record-param") || "biblionumber";
  var RECORD_PREFIX = script.getAttribute("data-record-prefix") || "";
  var RECORD_URL = script.getAttribute("data-record-url")
                || "/cgi-bin/koha/opac-detail.pl?biblionumber={id}";
  var MOUNT = script.getAttribute("data-mount");
  /* Zero-result rescue on the search results page. A query the
   * catalogue's own search cannot match -- natural language, a typo,
   * a concept rather than a title -- is answered by meaning instead of
   * left at "No results found". Never shown when the catalogue did
   * find something: that page belongs to the library's own ranking. */
  var SEARCH_PATH = script.getAttribute("data-search-path") || "opac-search.pl";
  var SEARCH_PARAM = script.getAttribute("data-search-param") || "q";
  var NORESULTS_SEL = script.getAttribute("data-noresults") || "#numresults";
  var RESULTS_SEL = script.getAttribute("data-results") || "#userresults";
  var MIN_SCORE = parseFloat(script.getAttribute("data-min-score") || "0.55");
  /* A catalogue that searches by POST has no query in the URL. It does
   * re-fill the search box with the term, so the page still carries it;
   * this selector says where to read it. Koha does not need it. */
  var QUERY_INPUT = script.getAttribute("data-query-input") || "";
  var HEADING_RESCUE = script.getAttribute("data-heading-rescue") || "Closest by meaning";
  var HEADING_RELATED = script.getAttribute("data-heading-related") || "Also related in meaning";
  var HEADING_CONTENT = "Related in this catalogue";
  /* What readers did is what the factors were learned from, which the
   * API reports with each answer (collaborative_signal). An answer that
   * does not name it -- an older API, or factors from a refit that did
   * not record it -- earns neither claim. */
  var READERS = {
    loans: { heading: "Readers also borrowed", marker: "Borrowed together" },
    ratings: { heading: "Readers who rated this also rated", marker: "Readers rated both" }
  };
  function readers(evidence) {
    return evidence === "loans" || evidence === "ratings" ? READERS[evidence] : null;
  }
  /* Pages for one patron, and pages that stand on their own.
   *
   * data-patron-route is set by the Koha plugin only when it can
   * answer. It is Koha's own address, same origin as this page, so the
   * patron's session goes with the request and Koha -- not this script
   * -- decides who is asking. Nothing here ever holds a patron id.
   *
   * The two page URLs are Koha pages a librarian created, each holding
   * a placeholder this script fills; set, they are linked from the
   * account menu and the search results. */
  var PATRON_ROUTE = script.getAttribute("data-patron-route") || "";
  /* Same rules: Koha's address, the patron's session, set by the
   * plugin only when it can answer. */
  var PATRON_SEARCH_ROUTE = script.getAttribute("data-patron-search-route") || "";
  /* Same rules again: books like the ones the patron rated highly, a
   * row for each of their most recently liked books. */
  var PATRON_BECAUSE_ROUTE = script.getAttribute("data-patron-because-route") || "";
  /* One row, on the book the patron most recently gave 4 or 5 stars; a
   * library may ask for up to three. */
  var BECAUSE_ROWS = parseInt(script.getAttribute("data-because-rows") || "1", 10);
  /* Same rules again: books liked by the readers whose ratings are
   * closest to the patron's. */
  var PATRON_READERS_ROUTE = script.getAttribute("data-patron-readers-route") || "";
  /* Same rules again: popular in a genre, less the patron's own books,
   * opening on their favourite genre. */
  var PATRON_GENRE_ROUTE = script.getAttribute("data-patron-genre-route") || "";
  /* Same rules again: books close in meaning to the patron's latest
   * catalogue searches, which Koha keeps and the patron can clear. */
  var PATRON_SEARCHED_ROUTE = script.getAttribute("data-patron-searched-route") || "";
  var SEARCHED_ROWS = parseInt(script.getAttribute("data-searched-rows") || "1", 10);
  var FOR_YOU_URL = script.getAttribute("data-for-you-url") || "";
  var SEMANTIC_URL = script.getAttribute("data-semantic-url") || "";
  /* Lower than data-min-score on purpose: there the suggestions are
   * unasked for and must be close; here the patron asked for a search
   * and expects a list, ranked best first. */
  var PAGE_MIN_SCORE = parseFloat(script.getAttribute("data-page-min-score") || "0.35");
  var LOGIN_URL = "/cgi-bin/koha/opac-user.pl";
  var FOR_YOU_LIMIT = 24;
  /* How deep "Show more" goes: the platform pages a list no further. */
  var LIST_MAX = 200;
  if (!API) { return; }

  /* Koha detail pages carry the record id in the query string. Other
   * pages have no biblionumber, so the widget simply does nothing. */
  function biblionumber() {
    var re = new RegExp("[?&]" + RECORD_PARAM + "=(\\d+)");
    var match = window.location.search.match(re);
    return match ? match[1] : null;
  }

  function request(path) {
    return fetch(API + path, { credentials: "omit" }).then(function (r) {
      if (!r.ok) { throw new Error("HTTP " + r.status); }
      return r.json();
    });
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined) { node.textContent = text; }
    return node;
  }

  /* evidence: what the collaborative factors were learned from, on the
   * record page's own panel; absent everywhere else. */
  function card(work, evidence) {
    var item = element("li", "bookrs-item");

    var link = element("a", "bookrs-title", work.title || "Untitled");
    link.href = RECORD_URL.replace("{id}", encodeURIComponent(work.biblionumber));
    item.appendChild(link);

    if (work.authors && work.authors.length) {
      item.appendChild(element("span", "bookrs-author", work.authors[0]));
    }

    /* Marked only where readers' evidence actually backs this result,
     * and in the words of that evidence. Absent on the rest, which is
     * most of them on a sparse catalogue. */
    var backed = work.signal === "hybrid" ? readers(evidence) : null;
    if (backed) {
      item.appendChild(element("span", "bookrs-signal", backed.marker));
    }
    /* How many of the readers like this patron liked it: the one fact
     * "Readers like you also liked" stands on. */
    if (work.liked_by) {
      item.appendChild(element("span", "bookrs-signal",
        "Liked by " + work.liked_by + " readers like you"));
    }
    /* On a search ordered "most read first": what the order stands on. */
    if (typeof work.readers === "number") {
      item.appendChild(element("span", "bookrs-signal",
        work.readers === 0 ? "Not rated here yet"
          : "Rated by " + work.readers + (work.readers === 1 ? " reader" : " readers") + " here"));
    }

    /* Availability comes from the last catalogue sync, not a live
     * check, so it is described as "on the shelf" rather than promised
     * as current. */
    /* Absent, not zero. A source that carries no item fields says
     * nothing about holdings, and rendering
     * that as "No copies" asserts something the library never
     * published. Zero copies from a source that does publish holdings
     * is a real catalogue-only record and still shown. */
    if (work.availability) {
      var availability = work.availability;
      item.appendChild(element(
        "span",
        "bookrs-status " + (availability.is_available ? "in" : "out"),
        availability.total === 0
          ? "No copies"
          : availability.is_available
            ? availability.available + " of " + availability.total + " on the shelf"
            : "All copies on loan"
      ));
    }
    return item;
  }

  /* A claim about readers holds only if every result shown carries
   * collaborative evidence of its own, and only in the words of that
   * evidence. A mixed panel gets the semantic heading and marks the
   * individual results that readers' evidence backs -- overclaiming on
   * behalf of a library's patrons is worse than underclaiming. */
  function heading(results, evidence) {
    if (HEADING) { return HEADING; }
    /* The length check is unreachable from render(), which returns
     * early on an empty list. It stays because [].every() is true, so
     * any future caller reaching heading() directly with no results
     * would get a claim about readers -- the strongest statement, from
     * the weakest evidence. */
    var all = results.length > 0 && results.every(function (work) {
      return work.signal === "hybrid";
    });
    var backed = all ? readers(evidence) : null;
    return backed ? backed.heading : HEADING_CONTENT;
  }

  function render(results, evidence) {
    if (!results.length) { return; }

    var panel = element("div", "bookrs-panel");
    panel.appendChild(element("h3", "bookrs-heading", heading(results, evidence)));
    var list = element("ul", "bookrs-list");
    results.forEach(function (work) { list.appendChild(card(work, evidence)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", "Suggestions from this library's own catalogue"));

    /* Several insertion points, because OPAC themes differ and a
     * library may have customised theirs. The last is the page body,
     * which always exists. */
    var host = (MOUNT && document.querySelector(MOUNT))
            || document.getElementById("bookrs-recommendations")
            || document.querySelector(".content_set, #catalogue_detail_biblio, .maincontent")
            || document.querySelector("#main, main")
            || document.body;
    host.appendChild(panel);
  }

  var styled = false;
  function style() {
    if (styled) { return; }
    styled = true;
    var css = document.createElement("style");
    css.textContent = [
      ".bookrs-panel{margin:1.5em 0;padding:1em 0;border-top:1px solid #ddd}",
      ".bookrs-heading{margin:0 0 .75em;font-size:1.05em}",
      ".bookrs-signal{display:block;font-size:.8em;opacity:.7}",
      ".bookrs-list{list-style:none;margin:0;padding:0;display:grid;",
      "  grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:.75em}",
      ".bookrs-item{padding:.6em .7em;border:1px solid #e3e3e3;border-radius:4px;",
      "  display:flex;flex-direction:column;gap:.2em}",
      ".bookrs-title{font-weight:600;text-decoration:none;line-height:1.3}",
      ".bookrs-author{font-size:.87em;color:#555}",
      ".bookrs-status{font-size:.8em}",
      ".bookrs-status.in{color:#1a7f37}",
      ".bookrs-status.out{color:#8a6d00}",
      ".bookrs-credit{margin:.8em 0 0;font-size:.78em;color:#777}",
      ".bookrs-note{margin:0 0 .75em;font-size:.9em;color:#444}",
      ".bookrs-search{display:flex;gap:.5em;margin:0 0 1em;flex-wrap:wrap}",
      ".bookrs-search-input{flex:1 1 18em;padding:.45em .6em;font-size:1em}",
      ".bookrs-sort{padding:.4em .5em;font-size:.95em}",
      ".bookrs-offer{margin:.5em 0;font-size:.95em}",
      ".bookrs-count{margin:.8em 0 .3em;font-size:.85em;color:#555}",
      ".bookrs-buttons{display:flex;gap:.5em;flex-wrap:wrap}",
      ".bookrs-show-more,.bookrs-show-less{padding:.45em 1.2em;font-size:.95em;cursor:pointer}",
      ".bookrs-genre-bar{display:flex;flex-wrap:wrap;gap:.4em;margin:0 0 .9em}",
      ".bookrs-genre{padding:.3em .8em;font-size:.88em;border:1px solid #ccc;border-radius:1em;",
      "  background:#fff;cursor:pointer}",
      ".bookrs-genre[aria-pressed=true]{background:#333;color:#fff;border-color:#333}"
    ].join("");
    document.head.appendChild(css);
  }

  /* Every value of the search parameter, joined; Koha's advanced search
   * repeats q. CCL index prefixes ("kw,wrdl:") and quotes are stripped
   * because they are instructions to Zebra, not meaning. */
  function searchQuery() {
    var out = [];
    var re = new RegExp("[?&]" + SEARCH_PARAM + "=([^&]*)", "g");
    var m;
    while ((m = re.exec(window.location.search)) !== null) {
      var v = decodeURIComponent(m[1].replace(/\+/g, " "));
      v = v.replace(/\b[a-z-]+(,[a-z-]+)*[:=]/gi, " ").replace(/["']/g, " ")
           .replace(/\s+/g, " ").trim();
      if (v) { out.push(v); }
    }
    if (!out.length && QUERY_INPUT) {
      var field = document.querySelector(QUERY_INPUT);
      if (field && field.value) { out.push(field.value.trim()); }
    }
    return out.join(" ");
  }

  function isSearchPage() {
    if (window.location.pathname.indexOf(SEARCH_PATH) === -1) { return false; }
    /* A POST-search catalogue serves its results page from the same
     * path as its home page, so the path alone is not enough: require
     * the query itself, wherever this deployment carries it. */
    return !!searchQuery();
  }

  function hadNoResults() {
    if (!document.querySelector(RESULTS_SEL)) { return true; }
    var h = document.querySelector(NORESULTS_SEL);
    return !!(h && /no results/i.test(h.textContent));
  }

  function minScore() {
    var m = window.location.search.match(/[?&]bookrs_min=([0-9.]+)/);
    return m ? parseFloat(m[1]) : MIN_SCORE;
  }

  function renderRescue(query, results) {
    if (!results.length) { return; }
    var panel = element("div", "bookrs-panel bookrs-rescue");
    panel.appendChild(element("h3", "bookrs-heading", HEADING_RESCUE));
    panel.appendChild(element("p", "bookrs-note",
      "Nothing matched \u201c" + query + "\u201d exactly. These are the closest in meaning:"));
    var list = element("ul", "bookrs-list");
    results.forEach(function (work) { list.appendChild(card(work)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", "Suggestions from this library's own catalogue"));
    var anchor = document.querySelector(NORESULTS_SEL);
    /* After Koha's own "No results found for that in catalog." line,
     * when it is the next element; the heading alone otherwise. */
    if (anchor && anchor.nextElementSibling && anchor.nextElementSibling.tagName === "P") {
      anchor = anchor.nextElementSibling;
    }
    if (anchor && anchor.parentNode) {
      anchor.parentNode.insertBefore(panel, anchor.nextSibling);
    } else {
      ((MOUNT && document.querySelector(MOUNT)) || document.querySelector("#main, main") || document.body)
        .appendChild(panel);
    }
  }

  /* Record ids the catalogue's own search already put on the page, so
   * the related band only ever adds and never repeats. */
  function shownRecordIds() {
    var ids = {};
    var re = new RegExp("[?&]" + RECORD_PARAM + "=(\\d+)");
    var links = document.querySelectorAll(RESULTS_SEL + " a[href*='" + RECORD_PARAM + "=']");
    for (var i = 0; i < links.length; i++) {
      var m = links[i].getAttribute("href").match(re);
      if (m) { ids[m[1]] = true; }
    }
    return ids;
  }

  function renderRelated(results) {
    if (!results.length) { return; }
    var panel = element("div", "bookrs-panel bookrs-related");
    panel.appendChild(element("h3", "bookrs-heading", HEADING_RELATED));
    var list = element("ul", "bookrs-list");
    results.forEach(function (work) { list.appendChild(card(work)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", "Suggestions from this library's own catalogue"));
    var anchor = document.querySelector(RESULTS_SEL);
    if (anchor && anchor.parentNode) {
      anchor.parentNode.insertBefore(panel, anchor.nextSibling);
    } else {
      ((MOUNT && document.querySelector(MOUNT)) || document.querySelector("#main, main") || document.body)
        .appendChild(panel);
    }
  }

  function rescue() {
    var query = searchQuery();
    if (!query || query.length < 3) { return; }
    var empty = hadNoResults();
    /* Stricter when the catalogue already answered: the band is an
     * addition to a working result list, not a rescue of a failed one. */
    var threshold = empty ? minScore() : Math.min(Math.round((minScore() + 0.05) * 100) / 100, 0.95);
    var want = empty ? LIMIT : LIMIT * 3;
    var path = "/search/semantic?q=" + encodeURIComponent(query)
             + "&limit=" + want + "&min_score=" + threshold;
    if (SOURCE_ID) { path += "&source_id=" + encodeURIComponent(SOURCE_ID); }
    request(path)
      .then(function (data) {
        var results = data.results || [];
        style();
        if (empty) { renderRescue(query, results); return; }
        var shown = shownRecordIds();
        renderRelated(results.filter(function (w) { return !shown[w.biblionumber]; }).slice(0, LIMIT));
      })
      .catch(function () { /* silent, as everywhere else */ });
  }

  function param(name) {
    var match = window.location.search.match(new RegExp("[?&]" + name + "=([^&]*)"));
    return match ? decodeURIComponent(match[1].replace(/\+/g, " ")) : "";
  }

  function clear(node) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
  }

  function link(text, href, className) {
    var a = element("a", className || "bookrs-link", text);
    a.href = href;
    return a;
  }

  /* The patron's own list, asked of Koha with the patron's session.
   * Resolves to the answer, or to null when nobody is logged in;
   * rejects when the route is off or cannot answer. */
  function mine(limit, offset) {
    if (!PATRON_ROUTE) { return Promise.reject(new Error("off")); }
    return fetch(PATRON_ROUTE + "?limit=" + limit + (offset ? "&offset=" + offset : ""), {
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    }).then(function (r) {
      if (r.status === 401) { return null; }
      if (!r.ok) { throw new Error("HTTP " + r.status); }
      return r.json();
    });
  }

  function popular(limit, offset) {
    var path = "/works/popular?limit=" + limit;
    if (SOURCE_ID) { path += "&source_id=" + encodeURIComponent(SOURCE_ID); }
    if (offset) { path += "&offset=" + offset; }
    return request(path);
  }

  /* Highly rated in this library: the thesis's "Trending" section, named
   * for what it measures (mean rating x log of how many rated it; nothing
   * about time). The same for everyone; a different selection every ten
   * minutes. */
  function highlyRated(limit, offset) {
    var path = "/works/highly-rated?limit=" + limit;
    if (SOURCE_ID) { path += "&source_id=" + encodeURIComponent(SOURCE_ID); }
    if (offset) { path += "&offset=" + offset; }
    return request(path);
  }

  function highlyRatedView(limit) {
    function page(data) {
      return { results: (data && data.results) || [], has_more: !!(data && data.has_more) };
    }
    return highlyRated(limit).then(function (data) {
      if (!data || !data.results || !data.results.length) { return null; }
      return { personal: false, reason: null, heading: "Highly rated in this library",
               note: "Books rated highly by many readers here, one per author. "
                   + "A different selection every ten minutes.",
               results: data.results, has_more: !!data.has_more,
               next: function (offset) { return highlyRated(limit, offset).then(page); } };
    }, function () { return null; });
  }

  /* Said plainly, and only what is true: how many of the patron's own
   * ratings the list stands on. */
  function personalNote(data) {
    var n = data.ratings_used || 0;
    if (data.method === "full") { return "Based on your " + n + " ratings."; }
    if (data.method === "few") {
      return "Based on your " + n + (n === 1 ? " rating" : " ratings")
           + " so far. Rate a few more books you have read and this list becomes more yours.";
    }
    return "You have not rated any books yet, so these are popular in this library. "
         + "Rate books you have read and this list will be chosen for you.";
  }

  /* reason: "anonymous" (nobody logged in) or "unavailable" (the
   * personal route is off, or could not answer). Only the first earns
   * an invitation to log in. */
  /* next(offset): the following page of the same list, from the same
   * place, for "Show more". */
  function personalOrPopular(limit) {
    function page(data) {
      return { results: (data && data.results) || [], has_more: !!(data && data.has_more) };
    }
    function fallback(reason) {
      return popular(limit).then(function (data) {
        return { personal: false, reason: reason, heading: "Popular in this library",
                 note: "", results: data.results || [], has_more: !!data.has_more,
                 next: function (offset) { return popular(limit, offset).then(page); } };
      });
    }
    return mine(limit).then(function (data) {
      if (!data) { return fallback("anonymous"); }
      /* Logged in but nothing rated: Koha sends the popular list. It is
       * not this patron's, so it is not headed or credited as theirs --
       * only the note speaks to them. */
      var own = data.method !== "none";
      return { personal: own, reason: own ? null : "unrated",
               heading: own ? "Recommended for you" : "Popular in this library",
               note: personalNote(data), results: data.results || [],
               has_more: !!data.has_more,
               next: function (offset) { return mine(limit, offset).then(page); } };
    }, function () { return fallback("unavailable"); });
  }

  function childWithClass(node, className) {
    for (var i = 0; i < node.children.length; i++) {
      if ((" " + node.children[i].className + " ").indexOf(" " + className + " ") !== -1) {
        return node.children[i];
      }
    }
    return null;
  }

  function showingText(n) {
    return "Showing " + n + (n === 1 ? " book" : " books") + ".";
  }

  /* "Show more" under a list that has a next page: each press adds the
   * next page to the same list, in place, until there is no more or
   * LIST_MAX books are shown. A book already on the page is not added
   * twice (a rating given meanwhile can shift the list). Once more than
   * the first page is shown, "Show less" puts the list back to its first
   * page and scrolls to its top. view.end(shown), when given, makes the
   * note shown once the list has no more: why it ends there. */
  function showMore(panel, view) {
    var list = childWithClass(panel, "bookrs-list");
    var credit = childWithClass(panel, "bookrs-credit");
    var first = view.results.length;
    var seen, shown, asked;
    var end = null;
    function reset() {
      seen = {};
      view.results.forEach(function (w) { seen[w.biblionumber] = true; });
      shown = first;
      asked = first;
    }
    reset();
    var count = element("p", "bookrs-count", showingText(shown));
    var buttons = element("div", "bookrs-buttons");
    var more = element("button", "bookrs-show-more", "Show more");
    more.setAttribute("type", "button");
    var less = element("button", "bookrs-show-less", "Show less");
    less.setAttribute("type", "button");
    buttons.appendChild(more);
    panel.insertBefore(count, credit);
    panel.insertBefore(buttons, credit);
    function hasLess(on) {
      if (on && less.parentNode !== buttons) { buttons.appendChild(less); }
      if (!on && less.parentNode === buttons) { buttons.removeChild(less); }
    }
    function hasMore(on) {
      if (on && more.parentNode !== buttons) { buttons.insertBefore(more, buttons.firstChild || null); }
      if (!on && more.parentNode === buttons) { buttons.removeChild(more); }
    }
    more.addEventListener("click", function () {
      more.disabled = true;
      more.textContent = "Loading\u2026";
      view.next(asked).then(function (page) {
        asked += page.results.length;
        page.results.forEach(function (work) {
          if (seen[work.biblionumber]) { return; }
          seen[work.biblionumber] = true;
          list.appendChild(card(work));
          shown += 1;
        });
        count.textContent = showingText(shown);
        more.disabled = false;
        more.textContent = "Show more";
        var further = !!page.has_more && !!page.results.length && asked < LIST_MAX;
        hasMore(further);
        hasLess(shown > first);
        /* At the end of a list that says why it ends there. */
        if (!further && view.end && !end) {
          end = view.end(shown);
          panel.insertBefore(end, credit);
        }
      }, function () {
        more.disabled = false;
        more.textContent = "Could not load more. Try again";
      });
    });
    less.addEventListener("click", function () {
      while (list.children.length > first) { list.removeChild(list.children[list.children.length - 1]); }
      if (end) { panel.removeChild(end); end = null; }
      reset();
      count.textContent = showingText(shown);
      hasLess(false);
      hasMore(true);
      if (panel.scrollIntoView) { panel.scrollIntoView({ block: "start", behavior: "smooth" }); }
    });
  }

  /* A note that a list ends here, with a way on where there is one. */
  function endNote(text, linkText, href) {
    var p = element("p", "bookrs-note bookrs-end", text);
    if (linkText && href) {
      p.appendChild(element("span", "", " "));
      p.appendChild(link(linkText, href));
    }
    return p;
  }

  function searchHref(query) {
    if (!SEMANTIC_URL) { return ""; }
    return SEMANTIC_URL + (query ? (SEMANTIC_URL.indexOf("?") === -1 ? "?" : "&")
                                   + "bq=" + encodeURIComponent(query) : "");
  }

  /* A row's books fetched at once (up to FOR_YOU_LIMIT), shown LIMIT at a
   * time: the first LIMIT, and a view whose next() hands over the rest
   * a page at a time, for "Show more". */
  function heldView(all) {
    return { results: all.slice(0, LIMIT), has_more: all.length > LIMIT,
             next: function (offset) {
               return Promise.resolve({ results: all.slice(offset, offset + LIMIT),
                                        has_more: offset + LIMIT < all.length });
             } };
  }

  function listPanel(view, credit, noHeading) {
    var panel = element("div", "bookrs-panel");
    if (!noHeading) { panel.appendChild(element("h3", "bookrs-heading", view.heading)); }
    if (view.note) { panel.appendChild(element("p", "bookrs-note", view.note)); }
    var list = element("ul", "bookrs-list");
    view.results.forEach(function (work) { list.appendChild(card(work)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", credit || (view.personal
      ? "Chosen from your ratings in this library"
      : "Suggestions from this library's own catalogue")));
    return panel;
  }

  /* Rows of books like ones the patron rated highly, asked of Koha with
   * the patron's session. Resolves to the rows, or to none on any
   * failure: the homepage stands without them. */
  function becauseRows(limit) {
    if (!PATRON_BECAUSE_ROUTE || !(BECAUSE_ROWS > 0)) { return Promise.resolve([]); }
    return fetch(PATRON_BECAUSE_ROUTE + "?limit=" + FOR_YOU_LIMIT + "&anchors=" + BECAUSE_ROWS, {
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    }).then(function (r) {
      if (!r.ok) { return { rows: [] }; }
      return r.json();
    }).then(function (data) {
      return (data && data.rows) || [];
    }, function () { return []; });
  }

  /* Said plainly: which book the row is for, and that the patron rated
   * it -- the one fact the row stands on. */
  function becausePanel(row) {
    var panel = element("div", "bookrs-panel bookrs-because");
    panel.appendChild(element("h3", "bookrs-heading",
      "Because you rated " + (row.anchor.title || "a book")));
    var stars = row.anchor.rating;
    if (stars) {
      panel.appendChild(element("p", "bookrs-note",
        "You gave it " + stars + (stars === 1 ? " star" : " stars")
        + ". These books are close to it in subject."));
    }
    var view = heldView(row.results);
    view.end = function (n) {
      return endNote("These are the " + n + " books closest to it.",
                     "For more, search by meaning.", searchHref(""));
    };
    var list = element("ul", "bookrs-list");
    view.results.forEach(function (work) { list.appendChild(card(work)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", "Chosen from your ratings in this library"));
    if (view.has_more) { showMore(panel, view); }
    return panel;
  }

  /* Books liked by the readers closest to the patron in taste, asked of
   * Koha with the patron's session. Resolves to a view like
   * personalOrPopular's (with next() for "Show more"), or to null on any
   * failure or an empty list: the homepage stands without it. */
  function readersLikeYou(limit) {
    if (!PATRON_READERS_ROUTE) { return Promise.resolve(null); }
    function ask(offset) {
      return fetch(PATRON_READERS_ROUTE + "?limit=" + limit + (offset ? "&offset=" + offset : ""), {
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      }).then(function (r) {
        if (!r.ok) { throw new Error("HTTP " + r.status); }
        return r.json();
      });
    }
    return ask(0).then(function (data) {
      if (!data || !data.results || !data.results.length) { return null; }
      return { personal: true, heading: "Readers like you also liked",
               note: "Books rated 4 or 5 stars by the " + data.readers
                   + " readers whose ratings are closest to yours.",
               results: data.results, has_more: !!data.has_more,
               next: function (offset) {
                 return ask(offset).then(function (page) {
                   return { results: (page && page.results) || [], has_more: !!(page && page.has_more) };
                 });
               } };
    }, function () { return null; });
  }

  /* Rows of books close in meaning to the patron's latest searches,
   * asked of Koha with the patron's session. Only books at least
   * data-min-score close are kept, as for any suggestion nobody asked
   * for; a row left with none is not shown. Resolves to the rows, or to
   * none on any failure. */
  function searchedRows(limit) {
    if (!PATRON_SEARCHED_ROUTE || !(SEARCHED_ROWS > 0)) { return Promise.resolve([]); }
    return fetch(PATRON_SEARCHED_ROUTE + "?limit=" + FOR_YOU_LIMIT + "&rows=" + SEARCHED_ROWS, {
      credentials: "same-origin",
      headers: { "Accept": "application/json" }
    }).then(function (r) {
      if (!r.ok) { return { rows: [] }; }
      return r.json();
    }).then(function (data) {
      return ((data && data.rows) || []).map(function (row) {
        return { query: row.query, reordered: !!row.reordered,
                 results: (row.results || []).filter(function (w) {
                   return typeof w.score !== "number" || w.score >= MIN_SCORE;
                 }) };
      }).filter(function (row) { return row.query && row.results.length; });
    }, function () { return []; });
  }

  /* Said plainly: the words the patron searched, and whether their
   * ratings ordered the row. */
  function searchedPanel(row) {
    var panel = element("div", "bookrs-panel bookrs-searched");
    panel.appendChild(element("h3", "bookrs-heading",
      "Because you searched \u201C" + row.query + "\u201D"));
    panel.appendChild(element("p", "bookrs-note", row.reordered
      ? "Books close in meaning to your search, ordered by your ratings."
      : "Books close in meaning to your search."));
    var view = heldView(row.results);
    view.end = function (n) {
      return endNote("These are the " + n + " books closest to your search.",
                     "See more in Search by meaning.", searchHref(row.query));
    };
    var list = element("ul", "bookrs-list");
    view.results.forEach(function (work) { list.appendChild(card(work)); });
    panel.appendChild(list);
    panel.appendChild(element("p", "bookrs-credit", "Chosen from your searches in this library"));
    if (view.has_more) { showMore(panel, view); }
    return panel;
  }

  /* Genres as the library names them (Koha's collection code), with a
   * capital letter: "fantasy, paranormal" reads "Fantasy, paranormal". */
  function genreName(name) {
    return name ? name.charAt(0).toUpperCase() + name.slice(1) : name;
  }

  /* One page of a genre's most-rated books: through Koha with the
   * patron's session when `mine` (their own books left out), else from
   * the public list. */
  function genreBooks(name, limit, offset, mine) {
    if (mine) {
      var url = PATRON_GENRE_ROUTE + "?limit=" + limit + (name ? "&genre=" + encodeURIComponent(name) : "")
              + (offset ? "&offset=" + offset : "");
      return fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
        .then(function (r) {
          if (!r.ok) { throw new Error("HTTP " + r.status); }
          return r.json();
        });
    }
    var path = "/genres/popular?limit=" + limit + "&genre=" + encodeURIComponent(name);
    if (SOURCE_ID) { path += "&source_id=" + encodeURIComponent(SOURCE_ID); }
    if (offset) { path += "&offset=" + offset; }
    return request(path);
  }

  /* "Browse by genre": one button per genre readers have rated books in,
   * and under them that genre's most-rated books, with "Show more". A
   * logged-in patron's panel opens on their favourite genre (the one
   * holding most of the books they gave 4 or 5 stars) and never lists a
   * book they rated; anyone else's opens on the largest genre. Resolves
   * to the panel, or to null when there is nothing to show. */
  function genrePanel(mine) {
    if (!SOURCE_ID) { return Promise.resolve(null); }
    mine = !!(mine && PATRON_GENRE_ROUTE);
    return request("/genres?source_id=" + encodeURIComponent(SOURCE_ID)).then(function (data) {
      var genres = ((data && data.genres) || []).filter(function (g) { return g.rated_books > 0; });
      if (!genres.length) { return null; }
      var first = mine ? genreBooks(null, LIMIT, 0, true).then(null, function () { mine = false; return null; })
                       : Promise.resolve(null);
      return first.then(function (opening) {
        var favourite = opening && opening.favourite ? opening.favourite : null;
        var panel = element("div", "bookrs-panel bookrs-genres");
        panel.appendChild(element("h3", "bookrs-heading", "Browse by genre"));
        var bar = element("div", "bookrs-genre-bar");
        panel.appendChild(bar);
        var shelf = null;
        var buttons = [];

        function choose(name, ready) {
          buttons.forEach(function (b) {
            b.setAttribute("aria-pressed", b._genre === name ? "true" : "false");
          });
          var asked = ready ? Promise.resolve(ready) : genreBooks(name, LIMIT, 0, mine);
          return asked.then(function (page) {
            var next = element("div", "bookrs-genre-shelf");
            var note = favourite && favourite.name === name
              ? "Your favourite genre: you gave " + favourite.liked
                + (favourite.liked === 1 ? " book" : " books") + " in it 4 or 5 stars. "
              : "";
            note += "The books in " + genreName(name) + " most rated by readers here"
                  + (mine ? ", less the ones you rated." : ".");
            next.appendChild(element("p", "bookrs-note", note));
            var list = element("ul", "bookrs-list");
            var results = (page && page.results) || [];
            results.forEach(function (work) { list.appendChild(card(work)); });
            next.appendChild(list);
            if (!results.length) {
              next.appendChild(element("p", "bookrs-note", "No books to show in this genre yet."));
            }
            next.appendChild(element("p", "bookrs-credit", "Suggestions from this library's own catalogue"));
            if (shelf) { panel.removeChild(shelf); }
            panel.appendChild(next);
            shelf = next;
            if (page && page.has_more) {
              showMore(next, { results: results, has_more: true, next: function (offset) {
                return genreBooks(name, LIMIT, offset, mine).then(function (more) {
                  return { results: (more && more.results) || [], has_more: !!(more && more.has_more) };
                });
              } });
            }
          }, function () {
            if (shelf) { panel.removeChild(shelf); }
            shelf = element("div", "bookrs-genre-shelf");
            shelf.appendChild(element("p", "bookrs-note", "This genre could not be loaded. Try again."));
            panel.appendChild(shelf);
          });
        }

        genres.forEach(function (g, i) {
          var b = element("button", "bookrs-genre bookrs-genre-" + i, genreName(g.name));
          b.setAttribute("type", "button");
          b._genre = g.name;
          b.addEventListener("click", function () { choose(g.name); });
          buttons.push(b);
          bar.appendChild(b);
        });
        var start = favourite ? favourite.name : genres[0].name;
        return choose(start, favourite ? opening : null).then(function () { return panel; });
      });
    }).then(null, function () { return null; });
  }

  function isHomePage() {
    var path = window.location.pathname;
    return path === "/" || /\/opac-main\.pl$/.test(path);
  }

  /* Homepage: the patron's list when logged in, the library's popular
   * books otherwise. At the top of the main column, or inside
   * #bookrs-home where a library has placed one. */
  function home() {
    var placeholder = document.getElementById("bookrs-home");
    var host = placeholder || document.querySelector(".maincontent")
            || document.querySelector("#main, main") || document.body;
    personalOrPopular(LIMIT).then(function (view) {
      if (!view.results.length) { return; }
      style();
      /* "Show more" pages the list in place, as on every row below; the
       * full "Recommended for you" page stays in the account menu. */
      var panel = listPanel(view);
      if (placeholder) { clear(placeholder); placeholder.appendChild(panel); }
      else { host.insertBefore(panel, host.firstChild || null); }
      if (view.has_more && view.next) { showMore(panel, view); }
      var after = panel;
      function place(next) {
        after.parentNode.insertBefore(next, after.nextSibling);
        after = next;
      }
      /* Last of all, for everyone: browse by genre. A logged-in patron's
       * opens on their favourite genre, less their own books. */
      function genres() {
        return genrePanel(view.reason !== "anonymous" && view.reason !== "unavailable")
          .then(function (shelf) { if (shelf) { place(shelf); } });
      }
      var loggedIn = view.reason !== "anonymous" && view.reason !== "unavailable";
      var rows = Promise.resolve();
      /* "Because you rated" only over a list made from the patron's own
       * ratings: a visitor, or a patron with none, has nothing to be
       * "because" of. */
      if (view.personal) {
        rows = rows.then(function () {
          return becauseRows(LIMIT).then(function (found) {
            found.forEach(function (row) {
              if (!row || !row.anchor || !row.results || !row.results.length) { return; }
              place(becausePanel(row));
            });
          });
        });
      }
      /* Any logged-in patron may have searched, rated or not. */
      if (loggedIn) {
        rows = rows.then(function () {
          return searchedRows(LIMIT).then(function (found) {
            found.forEach(function (row) { place(searchedPanel(row)); });
          });
        });
      }
      /* Then what readers like this patron liked. */
      if (view.personal) {
        rows = rows.then(function () {
          return readersLikeYou(LIMIT).then(function (readersView) {
            if (!readersView) { return; }
            var row = listPanel(readersView);
            row.className += " bookrs-readers";
            place(row);
            if (readersView.has_more) { showMore(row, readersView); }
          });
        });
      }
      /* For everyone, before the genres: highly rated in this library. */
      rows = rows.then(function () {
        return highlyRatedView(LIMIT).then(function (ratedView) {
          if (!ratedView) { return; }
          var row = listPanel(ratedView);
          row.className += " bookrs-highly-rated";
          place(row);
          if (ratedView.has_more) { showMore(row, ratedView); }
        });
      });
      return rows.then(genres);
    }).catch(function () { /* the homepage works without us */ });
  }

  /* The "Recommended for you" page: a Koha page holding
   * <div id="bookrs-for-you"></div>. */
  function forYouPage(host) {
    personalOrPopular(FOR_YOU_LIMIT).then(function (view) {
      style();
      clear(host);
      if (!view.personal && view.reason === "anonymous") {
        var invite = element("p", "bookrs-note");
        invite.appendChild(link("Log in", LOGIN_URL));
        invite.appendChild(element("span", "", " to see books chosen for you from your own ratings. Until then, these are popular in this library."));
        host.appendChild(invite);
      }
      /* The page's own title already says "Recommended for you"; the
       * panel repeats a heading only when it says something else. */
      if (view.results.length) {
        var panel = listPanel(view, null, view.personal);
        host.appendChild(panel);
        if (view.has_more && view.next) { showMore(panel, view); }
      }
      else { host.appendChild(element("p", "bookrs-note", "There are no recommendations yet.")); }
    }).catch(function () {
      clear(host);
      host.appendChild(element("p", "bookrs-note", "Recommendations are not available right now."));
    });
  }

  /* The "Search by meaning" page: a Koha page holding
   * <div id="bookrs-semantic-search"></div>. The query travels in the
   * address (bq), so a result page can be bookmarked or shared; the
   * page's own parameters (page_id, code) are carried on the form so
   * a search returns to the same page. */
  function semanticPage(host) {
    style();
    clear(host);
    var query = param("bq").replace(/^\s+|\s+$/g, "");
    /* The order the patron chose: closest in meaning (the default), or
     * the close matches most read first. In the address, like the words. */
    var sort = param("bsort") === "popular" ? "popular" : "meaning";

    var form = element("form", "bookrs-search");
    form.setAttribute("method", "get");
    form.setAttribute("action", window.location.pathname);
    window.location.search.replace(/^\?/, "").split("&").forEach(function (pair) {
      if (!pair) { return; }
      var parts = pair.split("=");
      var name = decodeURIComponent(parts[0]);
      if (name === "bq" || name === "bsort") { return; }
      var hidden = element("input");
      hidden.setAttribute("type", "hidden");
      hidden.setAttribute("name", name);
      hidden.setAttribute("value", decodeURIComponent((parts[1] || "").replace(/\+/g, " ")));
      form.appendChild(hidden);
    });
    var input = element("input", "bookrs-search-input");
    input.setAttribute("type", "search");
    input.setAttribute("name", "bq");
    input.setAttribute("value", query);
    input.setAttribute("placeholder", "Describe the book you are looking for");
    input.setAttribute("aria-label", "Search by meaning");
    form.appendChild(input);
    var order = element("select", "bookrs-sort");
    order.setAttribute("name", "bsort");
    order.setAttribute("aria-label", "Order");
    [["meaning", "Closest in meaning"], ["popular", "Most read first"]].forEach(function (o) {
      var option = element("option", "", o[1]);
      option.setAttribute("value", o[0]);
      if (o[0] === sort) { option.setAttribute("selected", "selected"); }
      order.appendChild(option);
    });
    /* A new order for the same words: search again at once. */
    order.addEventListener("change", function () {
      if (query.length >= 3 && form.submit) { form.submit(); }
    });
    form.appendChild(order);
    var button = element("button", "bookrs-search-button", "Search by meaning");
    button.setAttribute("type", "submit");
    form.appendChild(button);
    host.appendChild(form);

    if (query.length < 3) {
      host.appendChild(element("p", "bookrs-note",
        "Describe a book in your own words -- a theme, a plot, a feeling -- and the "
        + "catalogue is searched by meaning, not by matching words."));
      return;
    }
    var status = element("p", "bookrs-note", "Searching...");
    host.appendChild(status);
    var path = "/search/semantic?q=" + encodeURIComponent(query)
             + "&limit=" + FOR_YOU_LIMIT + "&min_score=" + PAGE_MIN_SCORE;
    if (SOURCE_ID) { path += "&source_id=" + encodeURIComponent(SOURCE_ID); }
    if (sort === "popular") { path += "&sort=popular"; }

    /* A logged-in patron's search goes to Koha, which orders the same
     * books by their ratings as well as by meaning. Anyone else, or any
     * failure, gets the plain search by meaning. */
    var minePath = PATRON_SEARCH_ROUTE + "?q=" + encodeURIComponent(query) + "&limit=" + FOR_YOU_LIMIT
                 + "&min_score=" + PAGE_MIN_SCORE + (sort === "popular" ? "&sort=popular" : "");
    function askMine(offset) {
      return fetch(minePath + (offset ? "&offset=" + offset : ""), {
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      }).then(function (r) {
        if (r.status === 401) { return null; }
        if (!r.ok) { throw new Error("HTTP " + r.status); }
        return r.json();
      });
    }
    var asked = PATRON_SEARCH_ROUTE
      ? askMine(0).catch(function () { return null; })
      : Promise.resolve(null);
    /* The next pages come from where the first did. */
    var pageAt = function (offset) { return request(path + "&offset=" + offset); };

    asked.then(function (mineData) {
      if (mineData) { pageAt = askMine; return mineData; }
      return request(path).then(function (data) {
        return { method: "public", sort: data.sort, has_more: data.has_more,
                 results: data.results || [] };
      });
    }).then(function (data) {
      /* The same floor for both: the personal route returns its whole
       * candidate pool, the public one is asked for this floor. */
      var results = (data.results || []).filter(function (work) {
        return typeof work.score !== "number" || work.score >= PAGE_MIN_SCORE;
      });
      /* A ranked list always has a first place, whether or not anything
       * is near. Below the bar the catalogue search sets before offering
       * books unasked (data-min-score), the best match is not called
       * close. The best
       * is looked for across the list: a patron's order need not put
       * the closest in meaning first. */
      var best = null;
      results.forEach(function (work) {
        if (typeof work.score === "number" && (best === null || work.score > best)) { best = work.score; }
      });
      var weak = typeof best === "number" && best < minScore();
      /* The order is the patron's only if their taste changed it. The
       * platform leaves a search that found no close match in plain
       * meaning order (reordered false), and the page then says "best
       * match first" like the public search. A platform that does not
       * send the field is taken at its method, as before. */
      var theirs = (data.method === "full" || data.method === "few")
                && data.reordered !== false;
      /* A number only when the whole list is on the page: with more to
       * come, "Showing N books" under the list keeps the count. */
      function howMany(one, many) {
        if (data.has_more) { return "The " + many; }
        return "The " + results.length + " " + (results.length === 1 ? one : many);
      }
      status.textContent = !results.length
        ? "Nothing in this catalogue is close in meaning to “" + query + "”."
        : weak
          ? "No book in this catalogue is a close match for “" + query
            + "”. These are the nearest it has, best match first."
          : howMany("book", "books")
            + " in this catalogue closest in meaning to “" + query
            + "”, best match first.";
      if (!results.length) { return; }
      if (data.sort === "popular") {
        status.textContent = howMany("close match", "close matches") + " in this catalogue to \u201C"
          + query + "\u201D, most read first.";
        host.appendChild(element("p", "bookrs-note",
          "Books close in meaning to your words, ordered by how many readers here rated them."));
        theirs = false;
      } else if (sort === "popular") {
        host.appendChild(element("p", "bookrs-note",
          "Nothing is close enough in meaning to order by readers, so these are in meaning order."));
      }
      if (theirs) {
        /* No longer "best match first": the patron's taste has moved
         * books up. Say what the order is made of instead. */
        var n = data.ratings_used || 0;
        status.textContent = weak
          ? "No book in this catalogue is a close match for “" + query
            + "”. These are the nearest it has."
          : howMany("book", "books")
            + " in this catalogue closest in meaning to “" + query + "”.";
        host.appendChild(element("p", "bookrs-note",
          "Ordered by meaning and by your " + n + (n === 1 ? " rating" : " ratings")
          + ": books like the ones you have rated move up."));
      }
      var list = element("ul", "bookrs-list");
      results.forEach(function (work) { list.appendChild(card(work)); });
      host.appendChild(list);
      if (data.has_more) {
        showMore(host, { results: results, has_more: true,
          next: function (offset) {
            return pageAt(offset).then(function (page) {
              return { results: (page && page.results) || [], has_more: !!(page && page.has_more) };
            });
          },
          end: function () {
            return endNote("These are all the close matches to \u201C" + query
                           + "\u201D. For others, try describing the book differently.");
          } });
      }
    }).catch(function () {
      status.textContent = "Search by meaning is not available right now.";
    });
  }

  /* From the catalogue's own results, a way across to the same words
   * searched by meaning. */
  function offerSemantic() {
    if (!SEMANTIC_URL) { return; }
    var query = searchQuery();
    if (!query || query.length < 3) { return; }
    var anchor = document.querySelector(NORESULTS_SEL)
              || (MOUNT && document.querySelector(MOUNT)) || document.querySelector("#main, main");
    if (!anchor) { return; }
    style();
    var p = element("p", "bookrs-offer");
    p.appendChild(link("Search for “" + query + "” by meaning instead",
      SEMANTIC_URL + (SEMANTIC_URL.indexOf("?") === -1 ? "?" : "&") + "bq=" + encodeURIComponent(query)));
    anchor.appendChild(p);
  }

  /* The patron's account menu, on the pages that have one. */
  function accountLink() {
    if (!FOR_YOU_URL) { return; }
    var menu = document.querySelector("#menu ul");
    if (!menu) { return; }
    var item = element("li", "bookrs-menu-item");
    item.appendChild(link("Recommended for you", FOR_YOU_URL));
    menu.appendChild(item);
  }

  function start() {
    var forYou = document.getElementById("bookrs-for-you");
    var semantic = document.getElementById("bookrs-semantic-search");
    accountLink();
    if (forYou) { forYouPage(forYou); }
    if (semantic) { semanticPage(semantic); }
    if (forYou || semantic) { return; }
    if (isHomePage()) { home(); return; }
    if (isSearchPage()) { offerSemantic(); rescue(); return; }
    var id = biblionumber();
    if (!id) { return; }

    var query = "/works/by-record-id/" + encodeURIComponent(RECORD_PREFIX + id);
    if (SOURCE_ID) { query += "?source_id=" + encodeURIComponent(SOURCE_ID); }

    request(query)
      .then(function (work) {
        return request("/works/" + work.id + "/similar?limit=" + LIMIT);
      })
      .then(function (data) {
        style();
        render(data.results || [], data.collaborative_signal);
      })
      .catch(function () {
        /* Deliberately silent. The catalogue works without us. */
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
