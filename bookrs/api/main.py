"""Public API.

Read-only, and reads only BookRS-Platform's own database. It never
contacts the library's ILS: catalogue data arrives through the
ingestion service, which a library schedules on its own host, and
availability here is as fresh as the last sync.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import asynccontextmanager

import copy
import hmac
import re
import unicodedata

import psycopg
from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from psycopg_pool import ConnectionPool

from fastapi.responses import FileResponse

from bookrs.api import queries, vectors
from bookrs.db.migrations import apply_migrations

_STATIC = os.path.join(os.path.dirname(__file__), "static")

log = logging.getLogger("bookrs.api")

pool: ConnectionPool | None = None


def _show_info_logs() -> None:
    """Send this service's own INFO lines to the console.

    Uvicorn sets up its own loggers and nothing else, so without this
    every log.info here -- migrations applied, the warm-up's timings,
    the encoder loaded -- was dropped, and only warnings reached
    `docker compose logs api` (found 26 Nov, when the warm-up's timings
    did not appear). Only the "bookrs" loggers are touched, once.
    """
    ours = logging.getLogger("bookrs")
    if not ours.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
        ours.addHandler(handler)
    if ours.level == logging.NOTSET:
        ours.setLevel(logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    _show_info_logs()
    pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=8,
                          open=True)

    # Migrations run here as well as in the harvest CLI, because upgrade
    # order is not something a library should have to know. Pulling a
    # new version restarts this service immediately; the next harvest
    # may be hours away, and until it ran the API would be querying
    # columns that do not exist yet.
    #
    # This does not contradict the read-only integration principle,
    # which is about never writing to the *library's ILS*. This database
    # is ours.
    #
    # Concurrent starts are safe: the ledger's primary key means a
    # second process attempting the same version fails its insert and
    # rolls back that migration alone.
    with pool.connection() as conn:
        if applied := apply_migrations(conn):
            log.info("applied schema migrations: %s",
                     ", ".join(str(v) for v in applied))

    # A full reload of the vectors, when one is needed, runs on its own
    # connection in the background while the vectors held keep answering.
    vectors.CATALOGUE.connect = pool.connection

    # In the background: the service answers at once, and a request that
    # arrives while the caches fill mostly waits for the same load rather
    # than starting its own.
    warm = threading.Thread(target=_warm_caches, name="bookrs-warm", daemon=True)
    warm.start()
    app.state.warm = warm
    stop = threading.Event()
    keep = threading.Thread(target=_keep_fresh, args=(stop,), name="bookrs-fresh", daemon=True)
    keep.start()

    yield
    stop.set()
    vectors.CATALOGUE.connect = None
    warm.join(timeout=10)
    keep.join(timeout=10)
    pool.close()


def _keep_fresh(stop: threading.Event) -> None:
    """After a refit, load the new factor space and readers' vectors in
    the background, so no patron waits for them: on 29 Nov the first
    "Readers like you" after a refit took 7.6 s, the next 0.13 s. Looks
    every BOOKRS_CACHE_PROBE_SECONDS, for the libraries already loaded;
    while it loads, a request needing the same waits for it rather than
    loading twice, and the vectors held before keep answering nothing
    else in between (a space and readers from two fits never mix)."""
    while not stop.wait(vectors.probe_seconds()):
        try:
            with pool.connection() as conn:
                for source_id in list(_spaces._spaces):
                    if _spaces.get(conn, source_id) is not None:
                        _readers.get(conn, source_id)
        except Exception:
            log.exception("background refresh failed; requests load what they need")


def _warm_caches() -> None:
    """Load at startup what the first search would otherwise load while a
    patron waits.

    A search needs every catalogue vector in memory, the query encoder
    and the asking library's factor space; a record page needs the same
    vectors and the factors. Each loads on first use. On 25 Nov the first
    patron search after a restart came back without results, most likely
    because the Koha plugin waits ten seconds for this service and that
    first use took longer; the next search was fine. Loaded here, the
    first search is as quick as the rest, and the log says what each part
    took. A failure is logged and changes nothing else: whatever was not
    loaded here loads on first use, as before.
    """
    started = time.monotonic()
    try:
        with pool.connection() as conn:
            step = time.monotonic()
            held = vectors.CATALOGUE.get(conn)
            log.info("warm: %d catalogue vectors in %.1fs",
                     len(held), time.monotonic() - step)

            step = time.monotonic()
            sources = [r[0] for r in conn.execute(
                "SELECT DISTINCT w.source_id FROM work_factors f "
                "JOIN works w ON w.id = f.work_id").fetchall()]
            for source_id in sources:
                _spaces.get(conn, source_id)
            log.info("warm: factor spaces for %d sources in %.1fs",
                     len(sources), time.monotonic() - step)

            step = time.monotonic()
            for source_id in sources:
                _readers.get(conn, source_id)
            log.info("warm: readers' vectors in %.1fs", time.monotonic() - step)

            step = time.monotonic()
            for source_id in sources:
                _genre_list(conn, source_id)
            log.info("warm: genres in %.1fs", time.monotonic() - step)

            step = time.monotonic()
            queries.FACTORS.get(conn)
            log.info("warm: similar-books factors in %.1fs", time.monotonic() - step)

        if len(held):                       # an empty index never needs it
            step = time.monotonic()
            _get_encoder()
            log.info("warm: query encoder in %.1fs", time.monotonic() - step)
    except Exception:
        log.exception("warm-up stopped; whatever it did not load loads on first use")
    else:
        log.info("warm-up done in %.1fs", time.monotonic() - started)


app = FastAPI(
    title="BookRS-Platform",
    description="Recommendations for a library's own catalogue.",
    version="0.1.0",
    lifespan=lifespan,
)


# The widget runs on the library's OPAC, which is a different origin
# from this service, so the browser will not call it without these
# headers. Origins are configured rather than wildcarded: a library
# should allow its own catalogue, not every site on the internet.
#
# BOOKRS_ALLOWED_ORIGINS is a comma-separated list. The default is empty,
# which blocks cross-origin calls entirely -- a deployment that has not
# been configured should fail closed.
_origins = [o.strip() for o in
            os.environ.get("BOOKRS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_credentials=False,   # nothing here is per-patron
        allow_methods=["GET"],     # the API is read-only
        allow_headers=["*"],
    )


def _summary(work: queries.WorkSummary) -> dict:
    # biblionumber is the bare suffix of the OAI identifier
    # ("KOHA-OAI-TEST:42" -> "42"), which is what an OPAC URL uses. Both
    # are returned: the full identifier is unambiguous, the bare number
    # is what a widget needs to build a link.
    _, _, biblionumber = work.source_record_id.rpartition(":")
    return {
        "id": work.id,
        "source_record_id": work.source_record_id,
        "biblionumber": biblionumber or work.source_record_id,
        "title": work.title,
        "authors": work.authors,
        "publisher": work.publisher,
        "publication_year": work.publication_year,
        "languages": work.languages,
        "subjects": work.subjects,
        "isbns": work.isbns,
        "source": {"id": work.source_id, "name": work.source_name},
        **({"availability": {
            "total": work.copies_total,
            "available": work.copies_available,
            "is_available": work.is_available,
        }} if work.has_holdings else {}),
        **({"score": round(work.score, 4)} if work.score is not None else {}),
    }


@app.get("/sources")
def sources() -> dict:
    """Per-source harvest and coverage figures.

    /health reports totals, which on a deployment harvesting one library
    is the same thing. Where several sources share a database it is not,
    and a librarian asking whether their catalogue harvested wants their
    own row rather than the sum.
    """
    with pool.connection() as conn:
        return {"sources": queries.source_breakdown(conn)}


@app.get("/console", include_in_schema=False)
def console() -> FileResponse:
    """An operations view of this service.

    Not a patron interface and deliberately not linked from one: a
    library's catalogue keeps its own search and its own display, and
    this service adds a recommendation panel to it and nothing else.
    This page exists so that the person running the service can see
    what it harvested, what it embedded and what it returns, which
    otherwise requires a terminal.
    """
    return FileResponse(os.path.join(_STATIC, "console.html"),
                        media_type="text/html")


@app.get("/widget.js", include_in_schema=False)
def widget() -> FileResponse:
    """The OPAC widget.

    Served from here rather than asking a library to host it, so an
    upgrade to this service upgrades the widget too. Cached for an hour:
    long enough to matter under catalogue traffic, short enough that a
    fix reaches patrons the same day.
    """
    return FileResponse(
        os.path.join(_STATIC, "widget.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/health")
def health() -> dict:
    """Liveness plus a summary of what is loaded.

    A library's monitoring needs more than 'the process is up' -- an
    empty catalogue or a missing embedding run are the failures worth
    catching, and both are visible here.

    Cost, measured on the 436-work corpus: 0.32 ms for the query, 3 ms
    end to end. Two of the three counts are index-only scans (works via
    works_source_idx, embeddings via its primary key), so they scale
    with index size rather than row width. The third, on items, is a
    sequential scan -- no index exists that the planner can count from.

    That is the one that grows: perhaps 700,000 rows on the 300,000-work
    catalogue the README extrapolates to, on an endpoint that is
    unauthenticated and is exactly what monitoring polls. Left alone
    deliberately. An index added so a health check can count faster
    costs write throughput on every item row during a harvest, to fix a
    query no real deployment has yet measured as slow. Revisit with a
    pilot, not before.
    """
    with pool.connection() as conn:
        works, items, embedded = conn.execute(
            "SELECT (SELECT count(*) FROM works WHERE deleted_at IS NULL),"
            "       (SELECT count(*) FROM items),"
            "       (SELECT count(*) FROM embeddings)"
        ).fetchone()
        last = conn.execute("SELECT max(last_harvest) FROM sources").fetchone()[0]
        # Reported because a refit that silently stops is the failure a
        # library would not otherwise notice. Recommendations keep being
        # served from increasingly stale factors, plausibly and wrongly,
        # with nothing in the output to indicate the model has not been
        # refitted since the catalogue doubled.
        factors, trained = conn.execute(
            "SELECT count(*), max(trained_at) FROM work_factors"
        ).fetchone()
        # The built-in scheduler's last run of each job (bookrs/schedule.py):
        # whether reading Koha and refitting still happen, and when next.
        runs = conn.execute(_JOB_RUNS).fetchall()
    held = vectors.CATALOGUE.snapshot
    return {
        "status": "ok",
        "works": works,
        "items": items,
        "embeddings": embedded,
        "unembedded": works - embedded,
        # The embeddings this process holds to search and compare with
        # (bookrs/api/vectors.py): they catch up with "embeddings" within
        # BOOKRS_CACHE_PROBE_SECONDS of a request. null until first loaded.
        "vectors_held": len(held) if held is not None else None,
        "vectors_reloading": vectors.CATALOGUE.reloading,
        "last_harvest": last.isoformat() if last else None,
        "factorised_works": factors,
        "last_factorised": trained.isoformat() if trained else None,
        "jobs": [_job_status(*r) for r in runs],
    }


# Each job's last run, and whether a run of it is going now: a run holds
# the job's advisory lock (bookrs/schedule.py, ``holding``) and the lock
# goes with the run, so a granted lock is a run in progress, while a run
# with no outcome and no lock is one that was killed before it could say.
# pg_locks shows a two-key advisory lock as classid (the first key, as an
# unsigned 32-bit number), objid (the second) and objsubid 2.
_JOB_RUNS = """
    SELECT r.job, r.source_id, r.every, r.started_at, r.finished_at, r.ok, r.detail,
           EXISTS (SELECT 1 FROM pg_locks l
                   WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2
                     AND l.classid::bigint = (hashtext('bookrs.schedule.' || r.job)::bigint
                                              & 4294967295)
                     AND l.objid::bigint = COALESCE(r.source_id, 0)) AS running
    FROM (SELECT DISTINCT ON (job, source_id) job, source_id, every,
                 started_at, finished_at, ok, detail
          FROM job_runs ORDER BY job, source_id, started_at DESC) r
"""


def _job_status(job, source_id, every, started, finished, ok, detail,
                running=False) -> dict:
    from bookrs.schedule import next_due, parse_every

    try:
        cadence = parse_every(every)
    except ValueError:
        cadence = None
    due = next_due((started, ok), cadence) if cadence else None
    return {
        "job": job,
        "source_id": source_id,
        "every": every,
        "last_started": started.isoformat(),
        "last_finished": finished.isoformat() if finished else None,
        # None while a run is still going ("running"), or when its process
        # was killed before it could record how it went.
        "ok": ok,
        "running": bool(running),
        "detail": detail,
        "next_due": due.isoformat() if due else None,
    }


# Declared before /works/{work_id}: that path matches any segment, so a
# later declaration would never be reached.
#: How deep a list of recommendations can be paged ("Show more"). Past a
#: couple of hundred, a ranked list is no longer telling a reader
#: anything the catalogue's own browsing would not.
LIST_MAX = 200


def _page(books, offset: int, limit: int) -> tuple[list, bool]:
    """One page of a ranked list made one longer than ``offset + limit``,
    and whether another page follows. The list is made whole each time
    and sliced, so page two is exactly what a longer first page would
    have held."""
    page = books[offset:offset + limit]
    return page, len(books) > offset + limit and offset + limit < LIST_MAX


@app.get("/works/popular")
def popular_works(
    source_id: int = Query(..., ge=1),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
) -> dict:
    """The works most readers of this library chose, one edition each.

    What the OPAC shows someone who is not logged in, or who has rated
    nothing yet. Public: it is the same for every caller and says
    nothing about anyone. Paged with ``offset``; ``has_more`` says
    whether a next page exists (up to LIST_MAX books).
    """
    with pool.connection() as conn:
        space = _spaces.get(conn, source_id)
        if space is None:
            raise HTTPException(
                status_code=503,
                detail="No recommendation model for this library yet.")
        books, _ = _ranked_books(conn, space, [], min(offset + limit, LIST_MAX))
        page, more = _page(books, offset, limit)
        page = _best_editions(conn, page)
    return {"offset": offset, "has_more": more,
            # How many readers chose each book is the order, not a score
            # a page should show.
            "results": [{k: v for k, v in _summary(w).items() if k != "score"} for w in page]}


@app.get("/works/highly-rated")
def highly_rated_works(
    source_id: int = Query(..., ge=1),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
) -> dict:
    """Highly rated in this library: the thesis's "Trending" section
    (``bookrs.recommend.highly_rated``). The best 200 books by mean
    rating x log(1 + ratings), one per author, of which a different 100
    are shown every ten minutes, best first. The same for everyone in a
    window; public, like /works/popular.
    """
    from bookrs.recommend import highly_rated as hr

    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT h.work_id, h.mean_rating, h.n_ratings, h.score FROM highly_rated h "
            "JOIN works w ON w.id = h.work_id "
            "WHERE h.source_id = %s AND w.deleted_at IS NULL", (source_id,)).fetchall()
        if not rows:
            raise HTTPException(
                status_code=503,
                detail="No highly rated books for this library yet: they are built at the refit.")
        pool_ = sorted((hr.Entry(int(a), float(b), int(c), float(d)) for a, b, c, d in rows),
                       key=lambda e: (-e.score, e.work_id))
        shown = hr.rotation(pool_, hr.window_of(time.time()))
        by_id = {w.id: w for w in _summaries(conn, [e.work_id for e in shown])}
        books = [by_id[e.work_id] for e in shown if e.work_id in by_id]
        page, more = _page(books, offset, limit)
        stats = {e.work_id: e for e in shown}
        # The rating shown is the pooled record's; a book shown as another
        # of its editions keeps its place (``_best_editions``).
        rated = [stats[w.id] for w in page]
        page = _best_editions(conn, page)
    out = []
    for w, e in zip(page, rated):
        item = {k: v for k, v in _summary(w).items() if k != "score"}
        item["mean_rating"] = round(e.mean_rating, 2)
        item["n_ratings"] = e.n_ratings
        out.append(item)
    return {"offset": offset, "has_more": more, "window_seconds": hr.WINDOW, "results": out}


# --------------------------------------------------------------------
# Genres: the library's own, from Koha's collection code (items.ccode),
# where the UCSD fixture put each book's Goodreads genre. One genre per
# book there; a library whose items carry several gets the book under
# each. The names are shown as Koha has them: these codes have no
# display names in Koha's CCODE list, so the OPAC itself shows them raw.

GENRES_TTL = 600.0                      # seconds a library's genre list is kept
_genres: dict[int, tuple[float, list]] = {}


def _genre_list(conn, source_id: int) -> list[dict]:
    """The library's genres, largest first, each with how many books it
    holds and how many of those readers have rated (have factors)."""
    held = _genres.get(source_id)
    if held is not None and time.monotonic() - held[0] < GENRES_TTL:
        return held[1]
    rows = conn.execute(
        "SELECT i.collection, count(DISTINCT i.work_id), count(DISTINCT f.work_id) "
        "FROM items i JOIN works w ON w.id = i.work_id "
        "LEFT JOIN work_factors f ON f.work_id = i.work_id "
        "WHERE w.source_id = %s AND w.deleted_at IS NULL "
        "AND i.collection IS NOT NULL AND i.collection <> '' "
        "GROUP BY i.collection ORDER BY 2 DESC, 1", (source_id,)).fetchall()
    out = [{"name": g, "books": int(n), "rated_books": int(r)} for g, n, r in rows]
    _genres[source_id] = (time.monotonic(), out)
    return out


def _genre_books(conn, source_id: int, genre: str, want: int, seen=()) -> list:
    """Up to ``want + 1`` books of one genre, most-rated first (the readers
    who rated each, from the last refit), one record per book and none
    an edition of a book in ``seen``; read deeper while editions were
    dropped, as the recommendations are."""
    depth = want + 1 + 20
    cosine = _catalogue_cosine(conn)
    for _ in range(4):
        rows = conn.execute(
            "SELECT f.work_id, f.n_patrons FROM work_factors f "
            "JOIN works w ON w.id = f.work_id "
            "WHERE w.source_id = %s AND w.deleted_at IS NULL AND EXISTS ("
            "  SELECT 1 FROM items i WHERE i.work_id = f.work_id AND i.collection = %s) "
            "ORDER BY f.n_patrons DESC, f.work_id LIMIT %s",
            (source_id, genre, depth)).fetchall()
        found = _summaries(conn, [r[0] for r in rows])
        own = {w.id for w in seen}
        books = _one_per_work([w for w in found if w.id not in own], cosine, seen=seen)
        if len(books) > want or len(rows) < depth:
            break
        depth *= 2
    return books[:want + 1]


@app.get("/genres")
def genres(source_id: int = Query(..., ge=1)) -> dict:
    """The library's genres, largest first. Public."""
    with pool.connection() as conn:
        return {"genres": _genre_list(conn, source_id)}


@app.get("/genres/popular")
def genre_popular(
    source_id: int = Query(..., ge=1),
    genre: str = Query(..., min_length=1, max_length=80),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
) -> dict:
    """The books of one genre most readers rated, one edition each, paged.
    Public, like /works/popular: the same for everyone."""
    with pool.connection() as conn:
        books = _genre_books(conn, source_id, genre, min(offset + limit, LIST_MAX))
        page, more = _page(books, offset, limit)
        page = _best_editions(conn, page)
    return {"genre": genre, "offset": offset, "has_more": more,
            "results": [{k: v for k, v in _summary(w).items() if k != "score"} for w in page]}


@app.get("/works/{work_id}")
def get_work(work_id: int) -> dict:
    """One work by its internal id.

    The id is the platform's own, assigned at ingestion. A caller
    holding the library's own identifier wants /works/by-record-id
    instead.
    """
    with pool.connection() as conn:
        work = queries.get_work(conn, work_id)
    if work is None:
        raise HTTPException(status_code=404, detail="No such work")
    return _summary(work)


# Extra results asked of the ranker so that dropping editions still
# leaves a full panel. The UCSD catalogue has 17 books in two editions
# among 2,000 records; ten spare places cover far more than a panel of
# six ever meets.
SIMILAR_EDITION_SLACK = 10
# How far down a similar-books list is read when editions and
# translations of the page's own book crowd its top. 50 is what this read
# always delivered (it was 120, but the ranker returned at most its pool
# of 50 until step 89b): pages whose panel fills here cost what they did.
SIMILAR_DEEP = 50
# Further windows, read only while the panel is still short. A book with
# hundreds of editions, translations and companions by one author (Harry
# Potter) can fill the first places with records that the per-author
# limit and the edition grouping then remove, leaving two books. Each
# step is read only if the one before left the panel short, and the
# larger ones cost more (3,000 records about 2 s), so the steps are
# small first. Measured 30 Dec: both Harry Potter pages fill at 120
# (Chamber of Secrets 2 -> 6 books, 0.19 s); 600 and 3,000 are for a
# page that 120 still leaves short.
SIMILAR_DEEPER = (120, 600, 3000)


@app.get("/works/{work_id}/similar")
def similar(
    work_id: int,
    limit: int = Query(10, ge=1, le=50),
    exclude_title_only: bool = Query(
        False,
        description="Skip works whose embedding came from a title alone. "
                    "About a third of a typical catalogue.",
    ),
    cross_source: bool = Query(
        False,
        description="Search every harvested catalogue rather than only the "
                    "one this work came from. Off by default: a deployment "
                    "harvests one library, and a result from another has the "
                    "wrong detail-page URL.",
    ),
) -> dict:
    """Works related to this one, by content and where possible by
    what readers did: borrowing, or rating.

    Every result carries the signal that produced it. "content" means
    the semantic embedding alone; a hybrid result has been re-ordered
    by the ALS factors, and collaborative_signal says what those were
    learned from. collaborative_applied reports whether the blend ran
    at all, which on most catalogues it does not: factorisation reaches
    only the works with enough shared readers to be comparable, and the
    content order stands unchanged for the rest.

    Results are scoped to the querying work's own source. A deployment
    harvests one library, so this changes nothing there; where several
    sources share a database it prevents another library's books
    appearing under a panel that claims otherwise.

    Each book appears once, as its best-ranked edition, and an edition
    of the book the page is about never appears: the same grouping
    (title and first author) as search and the patron's lists.
    """
    with pool.connection() as conn:
        probe = queries.get_work(conn, work_id)
        if probe is None:
            raise HTTPException(status_code=404, detail="No such work")
        # Asked for more than the page shows: editions of one book are
        # separate records, and each edition dropped below makes room
        # for the next book.
        # One book, one place: the best-ranked edition of each book, and
        # no edition of the book the page is about (its other edition is
        # not a similar book, it is the same one).
        own = _canonical_key(probe)

        def distinct(found):
            return _distinct_from(
                probe, [w for w in _collapse_editions(found) if _canonical_key(w) != own])

        def read(depth):
            return queries.similar_works(conn, work_id, limit=depth,
                                         exclude_title_only=exclude_title_only,
                                         cross_source=cross_source)

        found = read(limit + SIMILAR_EDITION_SLACK)
        results = distinct(found)
        if len(found) >= limit + SIMILAR_EDITION_SLACK:
            # A much-translated book can fill the first window with its
            # own editions; look deeper rather than show a short panel,
            # and deeper again only while the panel stays short.
            for depth in (SIMILAR_DEEP, *SIMILAR_DEEPER):
                found = read(depth)
                results = distinct(found)
                if len(results) >= limit or len(found) < depth:
                    break
        results = results[:limit]
        signal = queries.FACTORS.signal(conn)
    return {
        "work_id": work_id,
        "count": len(results),
        # What the collaborative evidence is: "loans" or "ratings", as
        # the last refit recorded it, or null when it recorded nothing.
        # A page that says "Readers also borrowed" needs to know which:
        # the same factors learned from ratings make that claim false.
        "collaborative_signal": signal,
        # Two different questions, deliberately separate.
        #
        # hybrid_count is how many of these results have collaborative
        # evidence of their own. collaborative_applied is whether the
        # blend ran at all -- when it does, an imputed median shifts
        # every score, including results that carry no evidence. A
        # response can therefore show hybrid_count 0 with every score
        # blended, and reporting only the count would tell a library
        # circulation had no effect when it moved all six.
        "hybrid_count": sum(1 for w in results if w.signal == "hybrid"),
        "collaborative_applied": any(
            w.score != w.content_score for w in results
        ),
        "results": [
            _summary(w) | {
                "signal": w.signal,
                "content_score": w.content_score,
                "collaborative_score": w.collaborative_score,
            }
            for w in results
        ],
    }


@app.get("/works/by-record-id/{source_record_id:path}")
def get_work_by_record_id(
    source_record_id: str,
    source_id: int | None = Query(
        None,
        description="Required when more than one library is configured. "
                    "Record identifiers are unique within a source, not "
                    "across sources -- two Koha instances at their shipped "
                    "defaults both emit KOHA-OAI-TEST:1 for different books.",
    ),
) -> dict:
    """Resolve a library's own record identifier to a work.

    The OPAC knows a biblionumber; this service keys on the full OAI
    identifier. A bare biblionumber is accepted and matched against the
    identifier's suffix, so a widget does not need to know the archive
    prefix its library happens to use.
    """
    with pool.connection() as conn:
        work = queries.get_work_by_record_id(conn, source_record_id, source_id)
    if work is None:
        raise HTTPException(status_code=404, detail="No such record")
    return _summary(work)


@app.get("/search/exact")
def search_exact(
    q: str = Query(..., min_length=2, max_length=200),
    limit: int = Query(20, ge=1, le=100),
) -> dict:
    """Deterministic lookup by ISBN, title or author.

    Distinct from semantic search by design: a patron holding an ISBN
    wants that book, not books whose descriptions resemble it.
    """
    with pool.connection() as conn:
        results = queries.search_exact(conn, q, limit=limit)
    return {"query": q, "count": len(results),
            "results": [_summary(w) for w in results]}


# --------------------------------------------------------------------
# Semantic search (Stage 0 of the integration work).
#
# The query encoder is an ONNX Runtime export of the same model the
# embedding service uses, so a query vector lives in the same space as
# the stored work vectors. It is loaded at startup (_warm_caches), or on
# the first request if that did not happen, and kept in process: tens of
# milliseconds per query on CPU, and no PyTorch in this image.
# --------------------------------------------------------------------
import threading

import numpy as np

from bookrs.api.encoder_onnx import OnnxEncoder

_encoder: OnnxEncoder | None = None
_encoder_lock = threading.Lock()


def _get_encoder() -> OnnxEncoder:
    global _encoder
    if _encoder is None:
        with _encoder_lock:
            if _encoder is None:
                _encoder = OnnxEncoder()
                log.info("query encoder loaded from %s", _encoder.model_dir)
    return _encoder


@app.get("/search/semantic")
def search_semantic(
    q: str = Query(..., min_length=2, max_length=300),
    limit: int = Query(20, ge=1, le=100),
    source_id: int | None = Query(
        None, description="Restrict to one harvested catalogue."),
    exclude_title_only: bool = Query(
        False, description="Skip works whose embedding came from a title alone."),
    min_score: float = Query(
        0.0, ge=-1.0, le=1.0,
        description="Drop results below this cosine similarity."),
    sort: str = Query("meaning", pattern="^(meaning|popular)$",
                      description="meaning: closest first. popular: the close matches "
                                  "(the PERSONAL_SEARCH_POOL closest, at least 0.55), "
                                  "most read first."),
    offset: int = Query(0, ge=0, lt=LIST_MAX,
                        description="Books to skip: the next page, for \"Show more\"."),
) -> dict:
    """Works whose content matches the meaning of a free-text query.

    Distinct from /search/exact: that one answers "this ISBN, this
    title"; this one answers "books about this". Scores are cosine
    similarity between the query vector and each work's stored vector.
    ``sort`` in the answer is the order given: "popular" falls back to
    "meaning" when nothing is close enough to order by readers.

    Paged with ``offset``; ``has_more`` says whether a next page exists.
    A list holds at most the PERSONAL_SEARCH_POOL closest records, one per
    book: the books a patron's taste reorders (/patrons/me/search) and
    "most read first" ranks, so every page is in the order it says.
    """
    with pool.connection() as conn:
        cosine = _catalogue_cosine(conn)
        if sort == "popular":
            found = _semantic_candidates(conn, q, PERSONAL_SEARCH_POOL, source_id,
                                         exclude_title_only, min_score)
            ranked = _most_read(conn, found, cosine)
            if ranked is not None:
                page = ranked[offset:offset + limit]
                return {"query": q, "sort": "popular", "count": len(page), "offset": offset,
                        "has_more": len(ranked) > offset + limit,
                        "results": [_summary(w) | {"readers": w.readers} for w in page]}
        # Over-fetched: editions of one work score near-identically and
        # would otherwise fill the list with copies of the same book.
        found = _semantic_candidates(conn, q, max(limit * 4, PERSONAL_SEARCH_POOL), source_id,
                                     exclude_title_only, min_score)
        ordered = _one_per_work(_collapse_editions(found), cosine,
                                counts=_edition_counts(conn, found))
        page = _best_editions(conn, ordered[offset:offset + limit], cosine)
    return {"query": q, "sort": "meaning", "count": len(page), "offset": offset,
            "has_more": len(ordered) > offset + limit,
            "results": [_summary(w) for w in page]}


def _semantic_candidates(conn, q: str, k: int, source_id: int | None = None,
                         exclude_title_only: bool = False,
                         min_score: float = 0.0) -> list:
    """Up to k work summaries, best cosine first, each carrying its score.

    Shared by /search/semantic and the personal search, so the two find
    the same books for the same words and differ only in their order.
    An empty index answers before the encoder is loaded.
    """
    v = vectors.CATALOGUE.get(conn)
    if len(v) == 0 or not v.live.any():
        return []
    qv = _get_encoder().encode([q])[0]
    if len(qv) != v.dimensions:
        log.warning("the query encoder gives %d numbers and the catalogue's "
                    "vectors have %d: embed the catalogue again with this model",
                    len(qv), v.dimensions)
        return []
    scores = v.matrix @ qv
    mask = v.live.copy()            # a book withdrawn from the catalogue: never
    if source_id is not None:
        mask &= v.source_ids == source_id
    if exclude_title_only:
        mask &= ~v.title_only
    scores = np.where(mask, scores, -np.inf)

    k = min(k, int(mask.sum()))
    if k <= 0:
        return []
    top = np.argpartition(-scores, k - 1)[:k]
    top = top[np.argsort(-scores[top])]
    top = [int(i) for i in top if scores[i] >= min_score]

    ids = [int(v.ids[i]) for i in top]
    score_by_id = {int(v.ids[i]): float(scores[i]) for i in top}
    rows = conn.execute(
        queries._SELECT + " WHERE w.id = ANY(%s) AND w.deleted_at IS NULL"
        + queries._GROUP,
        (ids,),
    ).fetchall()
    found = {row[0]: queries._row_to_summary(row, score=score_by_id[row[0]])
             for row in rows}
    return [found[i] for i in ids if i in found]


_ARTICLES = ("the ", "a ", "an ", "le ", "la ", "les ", "l'", "un ", "une ", "des ")


def _canonical_key(work) -> tuple[str, str]:
    """Title + first author, normalised the way the thesis entity
    resolution does it: lowercase, punctuation out, articles off."""
    import re as _re
    t = _re.sub(r"[^\w\s]", " ", (work.title or "").lower())
    t = _re.sub(r"\s+", " ", t).strip()
    for art in _ARTICLES:
        if t.startswith(art):
            t = t[len(art):]
            break
    a = (work.authors[0] if work.authors else "").lower()
    a = _re.sub(r"[^\w\s]", " ", a)
    a = _re.sub(r"\s+", " ", a).strip()
    return t, a


def _collapse_editions(works):
    """Keep the best-scoring edition of each work; input is score-ordered."""
    seen, out = set(), []
    for w in works:
        key = _canonical_key(w)
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
    return out


# One book, many records. The full UCSD catalogue holds a popular book
# in many editions and translations, with titles that differ ("The Devil
# in the White City: Murder, Magic, and Madness at the Fair", "O Demónio
# na Cidade Branca"), so the exact title-and-author key above misses
# them: on 29 Nov "Because you rated The Devil in the White City" showed
# five other editions of it and one other book.
#
# Two records by the same first author are the same work when
#   * one title, less its series marker, is the other's title less its
#     subtitle ("The Devil in the White City" and "The Devil in the White
#     City: Murder, Magic, and Madness at the Fair"), or the two titles are
#     equal but for case, accents and punctuation. A shared beginning is
#     not enough: "Harry Potter: A History of Magic" is not "Harry Potter
#     and the Chamber of Secrets", nor "Dune Messiah" "Dune";
#   * both carry the same series number, "(Harry Potter, #4)" (Goodreads'
#     own way of numbering a series; "#1-7", a boxed set, is a number of
#     its own), and the same series name or, the name translated, texts
#     SAME_WORK_COSINE alike;
#   * neither has a series marker, their texts are at least
#     SAME_WORK_COSINE alike (translations: the multilingual model puts a
#     book and its translation close; measured 0.80-0.95 for Devil in the
#     White City, against 0.70-0.77 for the nearest other books) and, in a
#     list, closer by SAME_WORK_MARGIN than to any other book by that
#     author already listed.
# Text alone never joins a numbered record to an unnumbered one, and two
# different numbers are never one work. Within one series the texts do
# not tell the books apart: on 29 Nov, among 259 Rowling records, the
# unnumbered "Harry Potter a Fénixov rád" (#5) was closest to #4, "Harry
# Potter agus an Orchloch" (#1) to #2, and books that are no volume at all
# ("Guida (poco) pratica a Hogwarts", 0.918; boxed sets, 0.80-0.91) as
# close to a volume as its own translations (0.83-0.98). A translation
# then shows as a book of its own: a repeat is a lesser fault than a
# different book hidden.
SAME_WORK_COSINE = 0.80
SAME_WORK_MARGIN = 0.05
# Books by one author in one list of similar books. Two leave room for a
# sequel and keep a list from becoming one author's shelf.
SIMILAR_PER_AUTHOR = 2

_SERIES = re.compile(
    r"\(([^()#]*?),?\s*(?:#|(?:book|vol\.?|volume|tome|tomo|band|bd\.|libro|livro|deel|cilt)\s+)"
    r"\s*(\d+(?:\.\d+)?(?:\s*[-\u2013]\s*\d+(?:\.\d+)?)?)\)\s*$", re.IGNORECASE)
# Besides the Goodreads "(Name, #3)": "(the Lord of the Rings, Book 3)",
# "(Rougon-Macquart, Tome 15)". Found 28 Dec among the misses of the
# entity score as "number written another way".
# Accents dropped when comparing titles ("Órchloch", "Orchloch"); only the
# Latin combining marks, so a script whose vowels are marks keeps them.
_ACCENTS = re.compile(r"[\u0300-\u036f]")


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFD", (text or "").lower())))
    # Letters, digits and marks are kept: Python's \w leaves out the marks
    # that are vowels in Indic, Khmer and Thai ("សៀវភៅ" is one word, not "ស វភ").
    t = "".join(c if c.isspace() or (unicodedata.category(c)[0] in "LNM" and c != "_") else " "
                for c in t)
    t = re.sub(r"\s+", " ", t).strip()
    for art in _ARTICLES:
        if t.startswith(art):
            return t[len(art):]
    return t


def _name_key(name: str) -> str:
    """An author's name, its words run together (see ``_name_words``):
    "J.K. Rowling" and "J. K. Rowling", "Théophile Gautier" and
    "Theophile Gautier" are one author, in any script."""
    return "".join(_name_words(name))


def _name_words(name: str) -> list[str]:
    """The words of an author's name, lower case, Latin accents dropped.
    Letters, digits and marks make a word: Python's ``\\w`` leaves out the
    marks that are vowels in Indic scripts ("किरण" is one word, not "क" and
    "रण")."""
    t = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFD", (name or "").lower())))
    words, cur = [], []
    for c in t:
        if unicodedata.category(c)[0] in "LNM" and c != "_":
            cur.append(c)
        elif cur:
            words.append("".join(cur))
            cur = []
    if cur:
        words.append("".join(cur))
    return words


def _first_author(work) -> str:
    """The first author (see ``_name_key``)."""
    return _name_key(work.authors[0] if work.authors else "")


# A series as libraries record it (MARC 490 $a, then $v, read into
# works.series): the name, then its number in any of the ways seen in the
# catalogue on 29 Dec ("Les cròniques dels Kane #1", "Дневниците на един
# бот убиец 1", "جرائم المحقق بيتر هونكلر ؛, 1", "Emancipace a kritika,
# svazek 6", "Name ; 3"). A name with no number at its end is no number.
_RECORDED_SERIES = re.compile(
    r"^(?P<name>.*?\S)[\s,;:؛·#\-\u2013\u2014]*"
    r"(?:(?:#|no\.?|nr\.?|n[ºo°]|vol\.?|volume|tome|tomo|band|bd\.|book|libro|livro|svazek|deel|"
    r"del|cilt|kötet|t\.)\s*)?(?P<num>\d+(?:\.\d+)?)\s*$", re.IGNORECASE)


def _series(work) -> tuple[str, str] | None:
    """(series name, number): from the title's "(Name, #3)", else from the
    series the library recorded (490)."""
    m = _SERIES.search(_title(work))
    if m:
        return (_norm(m.group(1)),
                re.sub(r"\s", "", m.group(2)).replace("\u2013", "-"))
    recorded = _RECORDED_SERIES.match((getattr(work, "series", "") or "").strip())
    # A name needs a letter ("1984" is no series 1, number 984), and four
    # figures are a year ("..., 2023"), not a volume.
    if (recorded and any(c.isalpha() for c in recorded.group("name"))
            and len(recorded.group("num").split(".")[0]) < 4):
        number = recorded.group("num").lstrip("0") or "0"
        return (_norm(recorded.group("name")), number)
    return None


# A shop's listing copied in as a title, seen 29 Dec on the OPAC homepage:
# "TheIncendiary's Trail by McCreet, James ( Author ) ON Jan-01-2010,
# Paperback" beside "The Incendiary's Trail". What a seller adds is cut
# before titles are compared: "by <name> ( Author )" and all after it, a
# trailing format ("Paperback", "[Hardcover]") or bracketed date, and an
# article run into the next word ("TheIncendiary's"). The record itself is
# not changed; only the comparison sees the cut title.
_LISTING_BY = re.compile(
    r"\s+by\s+[^()\[\]]{1,80}?(?:\(\s*(?:author|editor|illustrator|translator|contributor)s?\s*\)"
    r"|\s+on\s+[a-z]{3}-\d{1,2}-\d{4}\b).*$", re.IGNORECASE)
_FORMAT = (r"(?:mass\s+market\s+paperback|paperback|hardcover|hardback|kindle\s+edition|"
           r"audio\s*cd|audiobook|board\s+book|library\s+binding)")
# A format is cut only where a listing sets it apart -- in brackets, in
# parentheses of its own, or after a comma, colon or dash: "The Art of the
# Paperback" and "... with Audio CD" are titles. "Board Book" alone at the
# end is the one format cut after a space ("Elmer Board Book").
_LISTING_TAIL = re.compile(
    r"(?:\s*\[\s*(?:" + _FORMAT + r"|[a-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{4})\s*\]"
    r"|\s*\(\s*" + _FORMAT + r"\s*\)"
    r"|\s*[,;:\-\u2013]\s*" + _FORMAT +
    r"|\s+board\s+book)\s*$", re.IGNORECASE)
_GLUED_ARTICLE = re.compile(r"^(The|An|A)(?=[A-Z][a-z])")


def _title(work) -> str:
    """The title as compared: less anything a seller's listing added."""
    title = (work.title or "").strip()
    cut = _LISTING_BY.sub("", title)
    while True:
        shorter = _LISTING_TAIL.sub("", cut)
        if shorter == cut:
            break
        cut = shorter
    if cut == title:
        return title
    cut = cut.strip(" ,;:-\u2013")
    return _GLUED_ARTICLE.sub(r"\1 ", cut) if cut else title


def _base_title(work) -> str:
    """The title less its series marker and subtitle."""
    title = _SERIES.sub("", _title(work))
    title = re.split(r":|\s[-\u2013\u2014]\s", title, maxsplit=1)[0]
    return _norm(title)


def _whole_title(work) -> str:
    """The title less its series marker only."""
    return _norm(_SERIES.sub("", _title(work)))


def _name_parts(name: str) -> tuple[str, str]:
    """(surname, first initial) of an author's name, in any script:
    "C.C. Finlay" and "Charles Coleman Finlay" give ("finlay", "c")."""
    words = _name_words(name)
    return (words[-1], words[0][0]) if len(words) >= 2 else ((words[0], "") if words else ("", ""))


def _authors_meet(a, b) -> bool:
    """Whether two records name a common author: the same name among all
    their authors (co-authors listed in another order), or the same
    surname and first initial ("Louis Profeta", "Louis M. Profeta")."""
    na = {_name_key(n) for n in (a.authors or []) if _name_key(n)}
    nb = {_name_key(n) for n in (b.authors or []) if _name_key(n)}
    if na & nb:
        return True
    pa, pb = _name_parts((a.authors or [""])[0]), _name_parts((b.authors or [""])[0])
    return bool(pa[0]) and bool(pa[1]) and pa == pb


# One book under two first authors (a pen name, co-authors in another
# order, a fuller name) and one title. Measured 29 Nov on 8,971 pairs of
# records sharing a title under different first authors: at 0.99 alike and
# above, every example was one book (64 pairs); from 0.95 to 0.99 two
# different Mussolini biographies (0.953) and a Disney Hunchback (0.970)
# sat among the same books; below, different books sharing a title, with
# The Whites under its pen name (0.888) among them.
SAME_TEXT_COSINE = 0.99


def _how_same(a, b, cosine: float | None = None) -> str | None:
    """Whether two records are one work (see above): "rule" when their
    authors, titles or series numbers say so, "text" when only their texts
    do, None when they are not."""
    how = _how_same_by_titles(a, b, cosine)
    if how == "rule" and _rule_cannot_join(a, b):
        return None
    return how


# What the title rules may not join, seen 28 Dec in the fresh hand-marked
# samples: a graphic-novel adaptation, a box set or collection, an excerpt
# or a stated part, against the work ("The Lost Hero: The Graphic Novel",
# "Wicked: The Wicked Years Vintage Collection", "Les Confessions - Livres I
# à IV", "Ruin and Rising: Chapter 1"). Kept narrow: "Essays in Criticism"
# (a Norton edition) and "Hunger Games Book 2" (a series number) are
# editions, and still join.
_SET = re.compile(r"\b(?:collection|box ?set|omnibus|cofanetto|colecci[oó]n|cole[cç][aã]o)\b|\b(?:and|y|e|et|und)\s+(?:other|otros|otras|outros|outras|"
                  r"autres|andere|altri|altre)\s", re.IGNORECASE)
_PART = re.compile(r"\b(?:chapter|cap[ií]tulo|kapitel|excerpt|sampler)\b|"
                   r"\blivres?\s+[ivx\d]+\s*(?:à|a|-|–)\s*[ivx\d]+\b|"
                   r"\b(?:vol(?:ume)?\.?|part|teil|tome|tomo)\s+[ivx\d]+\s+(?:of|de|von|di)\s+[ivx\d]+\b",
                   re.IGNORECASE)


def _rule_cannot_join(a, b) -> bool:
    """Whether two records the title rules join are still two books: one
    is an adaptation, a set or a part that the other is not."""
    ta, tb = _title(a), _title(b)
    return any(bool(rx.search(ta)) != bool(rx.search(tb)) for rx in (_ADAPTATION, _SET, _PART))


def _how_same_by_titles(a, b, cosine: float | None = None) -> str | None:
    """``_how_same`` before the limits on the title rules."""
    if not _first_author(a) or not _first_author(b):
        return None
    if _first_author(a) != _first_author(b):
        # Other first authors: one work only under the same whole title,
        # and only when they name a common author or their texts are the
        # same text.
        wa, wb = _whole_title(a), _whole_title(b)
        if not wa or wa != wb:
            return None
        sa, sb = _series(a), _series(b)
        if sa and sb and sa[1] != sb[1]:
            return None
        if _authors_meet(a, b) or (cosine is not None and cosine >= SAME_TEXT_COSINE):
            return "rule"
        return None
    wa, wb = _whole_title(a), _whole_title(b)
    if wa and wb and (wa == wb or wa == _base_title(b) or wb == _base_title(a)):
        return "rule"
    sa, sb = _series(a), _series(b)
    if sa and sb:
        if sa[1] != sb[1]:
            return None                     # #4 and #5: never one work
        # The same number: one work if the series is named alike, or --
        # its name translated, "(Гаррі Поттер, #4)" -- if the texts are.
        if sa[0] == sb[0] or (cosine is not None and cosine >= SAME_WORK_COSINE):
            return "rule"
        return None
    if sa or sb:
        return None                         # text never joins numbered and not
    if _text_cannot_join(a, b):
        return None
    return "text" if cosine is not None and cosine >= SAME_WORK_COSINE else None


# What text alone may not join, measured 28 Dec on two hand-marked samples
# (bookrs/evaluation/entity.py): of 68 pairs joined by text, 49 were two
# books, mostly these. A volume, part or set number one title has and the
# other lacks or holds otherwise ("Tom 8" and "Tom 9", "Don Quijote II",
# "Libros 1 - 3"; four-figure years left out: "1932", "1984"); a collection
# against a single work ("... and Other Stories", "Complete Collection");
# one work against a volume holding it with another ("Tom Sawyer & Huckleberry
# Finn"); a graphic-novel adaptation against the book; and one main title
# with two other subtitles (see _text_cannot_join).
_NUMBERS = re.compile(r"(?<![\w.])(\d{1,3})(?![\w.])|(?<!\w)(i{1,3}|iv|vi{0,3}|ix|x)$")
# A number in words or Roman numerals after a part word ("Part Three",
# "Book II", "Livro Um") is that number: "Return of the King: Part Three"
# and "Return of the King (the Lord of the Rings, Book 3)" are one book.
_PART_WORD = re.compile(
    r"\b(?:part|parte|partie|teil|deel|book|livro|libro|livre|volume|vol|tome|tomo|band)\s+"
    r"(one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|uno|dos|tres|um|dois|"
    r"tr[eê]s|un|deux|trois|eins|zwei|drei|i{1,3}|iv|vi{0,3}|ix|x)\b", re.IGNORECASE)
_WORD_NUMBER = {"one": "1", "first": "1", "uno": "1", "um": "1", "un": "1", "eins": "1", "i": "1",
                "two": "2", "second": "2", "dos": "2", "dois": "2", "deux": "2", "zwei": "2", "ii": "2",
                "three": "3", "third": "3", "tres": "3", "três": "3", "trois": "3", "drei": "3", "iii": "3",
                "four": "4", "iv": "4", "five": "5", "v": "5", "six": "6", "vi": "6", "seven": "7",
                "vii": "7", "eight": "8", "viii": "8", "nine": "9", "ix": "9", "ten": "10", "x": "10"}
_COLLECTION = re.compile(
    r"\b(?:and|y|e|et|und|og|och|en|i|ve)\s+(?:other|otros|otras|outros|outras|autres|andere|"
    r"altri|altre|andra|andre|inne|diğer)\b|\b(?:collection|collected|omnibus|"
    r"box ?set|cofanetto|colecci[oó]n|cole[cç][aã]o|obras|works|stories|tales|cuentos|"
    r"contos|racconti|erz[aä]hlungen|poems|poemas|essays|ensayos|novellas)\b", re.IGNORECASE)
# "Complete" and "Selected" alone name an edition, and so does "intégrale" /
# "integrale" ("édition intégrale": unabridged) ("Watchmen, Complete Edition",
# "Complete and Unabridged"); "complete works" is caught above by "works".
_ADAPTATION = re.compile(r"\bgraphic novel\b", re.IGNORECASE)


def _volume_numbers(work) -> frozenset:
    """The volume, part or set numbers in a title less its series marker."""
    title = _title(work)
    found = set()
    m = _SERIES.search(title)
    if m and not m.group(1).strip():
        found.add(m.group(2))              # "(Book 3)": a number with no series name
    t = _SERIES.sub("", title).lower()
    t = _PART_WORD.sub(lambda m: " " + _WORD_NUMBER[m.group(1).lower()] + " ", t)
    for m in _NUMBERS.finditer(re.sub(r"[^\w\s]", " ", t).strip()):
        n = m.group(1) or m.group(2)
        found.add(_WORD_NUMBER.get(n, n))
    return frozenset(n.lstrip("0") or "0" for n in found)


def _text_cannot_join(a, b) -> bool:
    """Whether two records, alike in text, are still two books by their
    titles (see above)."""
    if _volume_numbers(a) != _volume_numbers(b):
        return True
    ta, tb = _title(a), _title(b)
    if bool(_COLLECTION.search(ta)) != bool(_COLLECTION.search(tb)):
        return True
    if bool(_ADAPTATION.search(ta)) != bool(_ADAPTATION.search(tb)):
        return True
    wa, wb = _whole_title(a), _whole_title(b)
    for short, long_, raw in ((wa, wb, tb), (wb, wa, ta)):
        if short and long_ != short and long_.startswith(short + " "):
            rest = long_[len(short):].split()
            if rest[:2] == ["and", "related"]:
                continue                    # "... and Related Readings": an edition
            if rest and rest[0] in ("and", "y", "e", "et", "und", "og", "och", "ve"):  # not "en": Spanish "in"
                return True
            if re.search(r"[&;]", raw):
                return True
    # One main title, two other subtitles: items of one set ("VIVRE CARD:
    # BOOSTER PACK ..."), volumes under one name ("Throne of Glass : Der
    # verwundete Krieger"). An edition adds a subtitle; it does not swap one.
    sub_a, sub_b = _subtitle(a), _subtitle(b)
    if sub_a and sub_b and sub_a != sub_b and _base_title(a) == _base_title(b):
        return True
    return False


def _subtitle(work) -> str:
    """The title after its main title (":" or a spaced dash), normalised."""
    title = _SERIES.sub("", _title(work))
    parts = re.split(r":|\s[-\u2013\u2014]\s", title, maxsplit=1)
    return _norm(parts[1]) if len(parts) == 2 else ""


def _same_work(a, b, cosine: float | None = None) -> bool:
    """Whether two records by one author are one work (see above)."""
    return _how_same(a, b, cosine) is not None


def _distinct_from(page, works):
    """``works`` (best first, each with its closeness to ``page`` as
    content_score) less every edition of ``page`` and every second
    edition of one work, at most SIMILAR_PER_AUTHOR per author."""
    kept, per_author = [], {}
    for w in works:
        if _same_work(page, w, w.content_score):
            continue
        if any(_same_work(k, w) for k in kept):
            continue
        author = _first_author(w)
        if author and per_author.get(author, 0) >= SIMILAR_PER_AUTHOR:
            continue
        per_author[author] = per_author.get(author, 0) + 1
        kept.append(w)
    return kept


_ROWS: tuple = (None, None, None)       # (snapshot, its ids sorted, the order)


def _catalogue_cosine(conn=None):
    """cosine(a, b) of two works' texts from the vectors the API holds,
    or None where either has none. With ``conn``, vectors not loaded yet
    are loaded first."""
    held = vectors.CATALOGUE.snapshot
    if held is None and conn is not None:
        held = vectors.CATALOGUE.get(conn)
    if held is None or not len(held):
        return lambda a, b: None
    global _ROWS
    if _ROWS[0] is not held:
        order = np.argsort(held.ids, kind="stable")
        _ROWS = (held, held.ids[order], order)
    _, sorted_ids, order = _ROWS

    def row(work_id):
        at = int(np.searchsorted(sorted_ids, work_id))
        return int(order[at]) if at < len(sorted_ids) and sorted_ids[at] == work_id else None

    def cosine(a, b):
        ra, rb = row(a.id), row(b.id)
        if ra is None or rb is None:
            return None
        return float(held.matrix[ra] @ held.matrix[rb])

    return cosine


def _one_per_work(works, cosine=None, seen=(), counts=None):
    """``works`` best first, less every later record of a work already
    listed (``_same_work``: subtitle editions, translations, the same
    series number). A record is compared with every record already taken
    as that book, not only the first: "Harry Potter y El Caliz de Fuego -
    Encuadernado" is the Spanish "(Harry Potter, #4)" less its number,
    whichever edition of #4 came first. Only records by one author are
    compared, so this is cheap on a long list. No cap per author: a search
    for an author's books, or a reader who loves one author, should list
    them all.

    ``seen``: records whose works are left out altogether (the books a
    reader rated, so no other edition of them is recommended).
    ``counts``: work id -> readers who rated it. Each book then shows,
    in its place and with its score, its edition most rated here among
    those found (``_best_editions`` looks further, for a page)."""
    groups = _work_groups(works, cosine, seen)
    out = []
    for g in groups:
        first = g["members"][0]
        best = max(g["members"], key=lambda w: (counts or {}).get(w.id, 0))
        if best is not first and (counts or {}).get(best.id, 0) > (counts or {}).get(first.id, 0):
            best = copy.copy(best)
            best.score = first.score
        else:
            best = first
        out.append(best)
    return out


def _work_groups(works, cosine=None, seen=()):
    """The books of ``_one_per_work``: ``works`` (best first) in groups,
    one per work, each {"members": [records, first one first]}; the groups
    of ``seen`` left out. Also used by bookrs.evaluation.entity to score
    the grouping as a list makes it."""
    cosine = cosine or _catalogue_cosine()
    groups, by_author = [], {}              # group: {"members": [...], "shown": bool}
    by_title = {}                           # whole title -> groups holding it
    def file(g, w):
        title = _whole_title(w)
        if title and g not in by_title.setdefault(title, []):
            by_title[title].append(g)
    for w in seen:
        g = {"members": [w], "shown": False}
        by_author.setdefault(_first_author(w), []).append(g)
        file(g, w)
    for w in works:
        author = _first_author(w)
        mine = list(by_author.get(author, ())) if author else []
        # The same title under another first author: compared by rule
        # only (_how_same), never by text alone.
        mine += [g for g in by_title.get(_whole_title(w), ()) if g not in mine]
        near = {}
        for g in mine:
            for m in g["members"]:
                near[id(m)] = cosine(m, w)
        match = next((g for g in mine if any(
            _how_same(m, w, near[id(m)]) == "rule" for m in g["members"])), None)
        if match is None:
            texts = [(max(near[id(m)] for m in g["members"]
                          if _how_same(m, w, near[id(m)]) == "text"), g)
                     for g in mine if any(_how_same(m, w, near[id(m)]) == "text"
                                          for m in g["members"])]
            if texts:
                best, g = max(texts, key=lambda t: t[0])
                rival = max((near[id(m)] or 0.0 for h in mine if h is not g
                             for m in h["members"]), default=None)
                if rival is None or best - rival >= SAME_WORK_MARGIN:
                    match = g
        if match is not None:
            match["members"].append(w)
            file(match, w)
            continue
        g = {"members": [w], "shown": True}
        by_author.setdefault(author, []).append(g)
        file(g, w)
        groups.append(g)
    return groups


def _edition_counts(conn, works) -> dict:
    """Work id -> readers who rated it, from the last refit."""
    ids = [w.id for w in works]
    if not ids:
        return {}
    return dict(conn.execute(
        "SELECT work_id, n_patrons FROM work_factors WHERE work_id = ANY(%s)",
        (ids,)).fetchall())


# Editions looked at per author when choosing the one a page shows: the
# most rated first, so the best is near the top whatever the author's
# output.
EDITIONS_PER_AUTHOR = 500


def _best_editions(conn, books, cosine=None, seen=()):
    """Each book as its edition most rated in this library, looked for
    among all its author's records, by rule: the same whole title or the
    same series number (``_how_same``), never by text alone. A list's own
    candidates may not hold it: "Harry Potter boy wizard Hogwarts" found
    the Danish Chamber of Secrets but not the English (169,469 ratings).
    Each keeps its place and score. Not an edition of a book in ``seen``
    (a reader's rated books). For one page of a list: one query per
    author on it."""
    from types import SimpleNamespace
    if not books:
        return books
    cosine = cosine or _catalogue_cosine(conn)
    own = _edition_counts(conn, books)
    by_author, out = {}, []
    for b in books:
        if not b.authors:
            out.append(b)
            continue
        key = (b.authors[0], b.source_id)
        if key not in by_author:
            by_author[key] = [SimpleNamespace(id=r[0], title=r[1], authors=r[2], n=r[3])
                              for r in conn.execute(
                "SELECT w.id, w.title, w.authors, f.n_patrons FROM works w "
                "JOIN work_factors f ON f.work_id = w.id "
                "WHERE w.authors @> ARRAY[%s] AND w.source_id = %s AND w.deleted_at IS NULL "
                "ORDER BY f.n_patrons DESC, w.id LIMIT %s",
                (b.authors[0], b.source_id, EDITIONS_PER_AUTHOR)).fetchall()]
        swap = None
        for e in by_author[key]:
            if e.n <= own.get(b.id, 0):
                break
            if e.id != b.id and _how_same(b, e, cosine(b, e)) == "rule" and not any(
                    _how_same(r, e, cosine(r, e)) == "rule" for r in seen):
                swap = e.id
                break
        if swap is None:
            out.append(b)
            continue
        found = _summaries(conn, [swap])
        if not found:
            out.append(b)
            continue
        found[0].score = b.score
        out.append(found[0])
    return out


def _most_read(conn, found, cosine, seen=()) -> list | None:
    """``found`` (closest in meaning first, each with its score) as "most
    read first": the close matches only, at least
    PERSONAL_SEARCH_MIN_MATCH in meaning, one record per book and each
    its most-rated edition, ordered by how many readers here rated that
    edition (``readers``), ties by meaning. None when nothing is close
    enough: then there is no set of matches to order by readers, and the
    caller keeps the meaning order.

    A choice the patron makes on the page: "the famous Chinese war
    strategy" finds The Art of War 49th by meaning (0.74, the 24th is
    0.76), because a text model cannot know which book is famous; among
    the close matches, readers can."""
    close = [w for w in found if w.score is not None and w.score >= PERSONAL_SEARCH_MIN_MATCH]
    if not close:
        return None
    books = _one_per_work(_collapse_editions(close), cosine, seen=seen,
                          counts=_edition_counts(conn, close))
    books = _best_editions(conn, books, cosine, seen=seen)
    readers = _edition_counts(conn, books)
    for w in books:
        w.readers = int(readers.get(w.id, 0))
    return sorted(books, key=lambda w: (-w.readers, -w.score))


def _summaries(conn, ids, scores=None) -> list:
    """Work summaries for these ids, in this order, the withdrawn left out."""
    if not ids:
        return []
    rows = conn.execute(
        queries._SELECT + " WHERE w.id = ANY(%s) AND w.deleted_at IS NULL" + queries._GROUP,
        (list(ids),)).fetchall()
    found = {row[0]: queries._row_to_summary(
        row, score=(scores or {}).get(row[0])) for row in rows}
    return [found[i] for i in ids if i in found]


def _ranked_books(conn, space, ratings, want: int):
    """Up to ``want + 1`` recommendations, one record per work, best first,
    and the method; the extra one says whether another page follows.
    recommend() already keeps one record per exact title and author; the
    rest (translations, subtitle editions, editions of rated books) are
    dropped here, reading deeper while too many were."""
    from bookrs.recommend.personal import recommend

    depth = want + 1 + 20
    cosine = _catalogue_cosine(conn)
    # Every edition of a book the reader rated is left out, not only the
    # record they rated: "Harry Potter ve Ateş Kadehi" is no news to a
    # reader who rated "Harry Potter and the Goblet of Fire".
    rated = _summaries(conn, [int(r[0]) for r in ratings])
    for _ in range(4):
        recs, method = recommend(space, ratings, depth)
        found = _summaries(conn, [r.work_id for r in recs],
                           {r.work_id: r.score for r in recs})
        books = _one_per_work(found, cosine, seen=rated,
                              counts=_edition_counts(conn, found))
        if len(books) > want or len(recs) < depth:
            break
        depth *= 2
    return books[:want + 1], method


# --------------------------------------------------------------------
# Recommendations for one patron.
#
# Every route above answers the same way to any caller. This one does
# not, so it is not public, and the browser never calls it.
#
# The library's Koha calls it, server to server, from the BookRS plugin
# (koha-plugin/.../Widget/Controller.pm). Koha has already decided who
# is logged in -- from the patron's own OPAC session, by its own rules --
# and sends two things:
#
#   X-BookRS-Token   a secret shared by Koha and this service only, so
#                    nothing else can ask
#   X-BookRS-Patron  the patron's reference: the keyed hash of their
#                    borrower number, made in Koha with the same secret
#                    the ratings were read with
#
# The borrower number itself never reaches this service, and no
# browser ever holds a patron reference: what the browser receives from
# Koha is a list of books.
#
# Off unless BOOKRS_SERVICE_TOKEN is set. A deployment that has not
# configured it answers 503 rather than serving anyone.
# --------------------------------------------------------------------

_PATRON_REF = re.compile(r"[0-9a-f]{32}")


class _SpaceCache:
    """Each library's factor space, rebuilt only after a refit.

    Building it reads every work's factors, which is cheap for 2,000
    works and not for the 142,000 the full UCSD catalogue has ratings
    for; a patron's request should not pay that.
    Whether a refit happened is asked at most once every
    BOOKRS_CACHE_PROBE_SECONDS. A refit rewrites every library's rows,
    so one look covers them all.
    """

    def __init__(self, probe_every: float | None = None) -> None:
        self.probe_every = (vectors.probe_seconds() if probe_every is None
                            else probe_every)
        self._spaces: dict[int, tuple[tuple, object]] = {}
        self._stamp: tuple | None = None
        self._looked_at = float("-inf")

    def get(self, conn: psycopg.Connection, source_id: int):
        from bookrs.recommend.personal import load_space

        now = time.monotonic()
        if self._stamp is None or now - self._looked_at >= self.probe_every:
            self._stamp = tuple(conn.execute(
                "SELECT count(*), max(trained_at) FROM work_factors").fetchone())
            self._looked_at = now
        stamp = self._stamp
        if not stamp[0]:
            return None
        cached = self._spaces.get(source_id)
        if cached is None or cached[0] != stamp:
            try:
                space = load_space(conn, source_id)
            except ValueError:          # none for this library, or from before migration 4
                space = None
            self._spaces[source_id] = (stamp, space)
        return self._spaces[source_id][1]


_spaces = _SpaceCache()


# --------------------------------------------------------------------
# A patron's own ratings, as they are now.
#
# The platform's copy of the ratings is refreshed by the scheduled read,
# every 10 minutes (BOOKRS_READ_EVERY): a rating given in between is in
# Koha but not here yet. The Koha plugin therefore sends, with every
# request for one patron, that patron's ratings of the last day, read in
# Koha by Koha's own code (X-BookRS-Recent: "biblionumber:stars:unixtime"
# joined by commas, newest first). They are laid over the stored copy for
# this request only and never stored: the read stores them, as before,
# for the refit and for other patrons' "Readers like you". A rating
# removed in Koha is seen at the next full read, as before.

RECENT_MAX = 200
_RECENT = re.compile(r"^(\d{1,12}):([1-5]):(\d{1,12})$")


def _parse_recent(header: str | None) -> list[tuple[str, int, float]]:
    """(biblionumber, stars, unix time) from X-BookRS-Recent; anything
    not in that form is left out."""
    out = []
    for part in (header or "").split(",")[:RECENT_MAX]:
        m = _RECENT.match(part.strip())
        if m:
            out.append((m.group(1), int(m.group(2)), float(m.group(3))))
    return out


def _patron_ratings(conn, source_id: int, patron: str, recent: str | None = None
                    ) -> list[tuple[int, int, bool]]:
    """(work_id, stars, reviewed) for this patron, oldest first: the stored
    ratings with the ones Koha sent laid over them (a new rating added, a
    changed one changed and dated now)."""
    rows = conn.execute(
        "SELECT work_id, rating, reviewed, extract(epoch FROM rated_at) FROM ratings "
        "WHERE source_id = %s AND patron_ref = %s", (source_id, patron)).fetchall()
    by_work = {int(w): (int(r), bool(d), float(t)) for w, r, d, t in rows}
    live = _parse_recent(recent)
    if live:
        ids = dict(conn.execute(
            "SELECT source_record_id, id FROM works WHERE source_id = %s "
            "AND source_record_id = ANY(%s) AND deleted_at IS NULL",
            (source_id, [b for b, _, _ in live])).fetchall())
        for biblionumber, stars, when in live:
            work = ids.get(biblionumber)
            if work is None:
                continue
            before = by_work.get(int(work))
            if before is None or before[0] != stars or when > before[2]:
                by_work[int(work)] = (stars, before[1] if before else False,
                                      max(when, before[2]) if before else when)
    ordered = sorted(by_work.items(), key=lambda kv: (kv[1][2], kv[0]))
    return [(w, r, d) for w, (r, d, _) in ordered]


def _authorise_patron(token: str | None, patron: str | None) -> None:
    """The checks every per-patron route makes before reading anything."""
    expected = os.environ.get("BOOKRS_SERVICE_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503,
                            detail="Personal recommendations are not enabled here.")
    if not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Not authorised.")
    if not patron or not _PATRON_REF.fullmatch(patron):
        raise HTTPException(status_code=400,
                            detail="X-BookRS-Patron must be a patron reference.")


@app.get("/patrons/me/recommendations", include_in_schema=False)
def patron_recommendations(
    response: Response,
    source_id: int = Query(..., ge=1),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
    x_bookrs_token: str | None = Header(None),
    x_bookrs_patron: str | None = Header(None),
    x_bookrs_recent: str | None = Header(None),
) -> dict:
    """What one patron should read next, from their ratings in the library.

    Called by Koha, not by a browser; see the comment above. Paged with
    ``offset`` ("Show more"); ``has_more`` says whether a next page
    exists, up to LIST_MAX books.
    """
    from bookrs.recommend.personal import METHODS

    _authorise_patron(x_bookrs_token, x_bookrs_patron)
    # A list made for one person: no shared cache may keep it.
    response.headers["Cache-Control"] = "no-store, private"

    with pool.connection() as conn:
        space = _spaces.get(conn, source_id)
        if space is None:
            raise HTTPException(
                status_code=503,
                detail="No recommendation model for this library yet.")
        ratings = _patron_ratings(conn, source_id, x_bookrs_patron, x_bookrs_recent)
        books, method = _ranked_books(conn, space, ratings, min(offset + limit, LIST_MAX))
        page, more = _page(books, offset, limit)
        page = _best_editions(conn, page, seen=_summaries(conn, [int(r[0]) for r in ratings]))

    results = []
    for work in page:
        summary = _summary(work)
        summary["score"] = round(work.score, 4) if work.score is not None else None
        results.append(summary)
    return {
        "method": method,
        "explanation": METHODS[method],
        "ratings_used": len(ratings),
        "offset": offset,
        "has_more": more,
        "results": results,
    }


# "Because you rated": books like ones this patron recently liked.
#
# Liked is 4 or 5 stars, as in the evaluation. Up to this many rows; a
# homepage asks for one or two.
BECAUSE_LIKED = 4
BECAUSE_MAX_ROWS = 3


@app.get("/patrons/me/because", include_in_schema=False)
def patron_because(
    response: Response,
    source_id: int = Query(..., ge=1),
    limit: int = Query(6, ge=1, le=24),
    anchors: int = Query(1, ge=1, le=BECAUSE_MAX_ROWS),
    x_bookrs_token: str | None = Header(None),
    x_bookrs_patron: str | None = Header(None),
    x_bookrs_recent: str | None = Header(None),
) -> dict:
    """Books like the ones this patron rated highly, most recent first.

    Each row is anchored on one book the patron gave BECAUSE_LIKED stars
    or more, newest rating first, one row per book (an edition counts as
    the book). Its results are the record page's similar books for that
    book (queries.similar_works: closest by meaning, reordered by what
    readers rated where both books have factors), less every book the
    patron has rated, in any edition, and every book an earlier row
    already shows. Editions and translations of the anchor, and of any
    book the patron rated, count as that book (``_same_work``), and a row
    holds at most SIMILAR_PER_AUTHOR books by one author. A liked book
    with no similar books left (no vector,
    or every neighbour already rated or shown) gives no row; the next
    liked book is tried.

    A patron with no liked book gets no rows; the page then shows none.
    """
    from types import SimpleNamespace

    _authorise_patron(x_bookrs_token, x_bookrs_patron)
    response.headers["Cache-Control"] = "no-store, private"

    rows = []
    with pool.connection() as conn:
        mine = _patron_ratings(conn, source_id, x_bookrs_patron, x_bookrs_recent)
        about = {int(w): (t, a) for w, t, a in conn.execute(
            "SELECT id, title, authors FROM works WHERE id = ANY(%s) AND deleted_at IS NULL",
            ([w for w, _, _ in mine],)).fetchall()}
        # Newest first.
        rated = [(w, r) + about[w] for w, r, _ in reversed(mine) if w in about]
        # Never recommended: every book the patron rated, in any edition.
        rated_works = [SimpleNamespace(title=t, authors=a) for _, _, t, a in rated]
        shown = {_canonical_key(w) for w in rated_works}
        anchored: set[tuple[str, str]] = set()
        for work_id, stars, title, authors in rated:
            if len(rows) == anchors:
                break
            if stars < BECAUSE_LIKED:
                continue
            key = _canonical_key(SimpleNamespace(title=title, authors=authors))
            if key in anchored:
                continue
            anchored.add(key)
            anchor = queries.get_work(conn, work_id)
            if anchor is None:
                continue
            found = queries.similar_works(
                conn, work_id, limit=min(max(limit + SIMILAR_EDITION_SLACK + len(shown),
                                             SIMILAR_DEEP), 200))
            picked = []
            for w in _distinct_from(anchor, _collapse_editions(found)):
                if _canonical_key(w) in shown or any(_same_work(r, w) for r in rated_works):
                    continue
                picked.append(w)
                if len(picked) == limit:
                    break
            if not picked:
                continue
            shown.update(_canonical_key(w) for w in picked)
            rows.append({"anchor": _summary(anchor) | {"rating": int(stars)},
                         "results": [_summary(w) | {"signal": w.signal} for w in picked]})
    return {
        "ratings_used": len(rated),
        "liked": sum(1 for _, stars, _, _ in rated if stars >= BECAUSE_LIKED),
        "rows": rows,
    }


# "Readers like you also liked": the READERS_LIKE_YOU readers whose taste
# vectors are closest to the patron's, and the books they rated
# READERS_LIKED stars or more. A book needs READERS_AGREE of them: one
# reader's liking is that reader's, not a pattern.
READERS_LIKE_YOU = 50
READERS_LIKED = 4
READERS_AGREE = 2
# A reader counts as one "like you" only with this many ratings: two or
# three ratings of bestsellers can sit very close to anyone's taste and
# leave nothing new to like.
READERS_MIN_RATINGS = 5


class _ReaderCache:
    """Each library's readers' vectors (patron_factors), loaded once per
    refit: 666,087 readers of 128 numbers, 341 MB, are not read per
    request. The refit writes them in the same transaction as the work
    factors, so the factor space's stamp says when to load them again."""

    def __init__(self) -> None:
        self._held: dict[int, tuple[tuple, object]] = {}
        self._lock = threading.Lock()

    def get(self, conn: psycopg.Connection, source_id: int):
        stamp = _spaces._stamp
        cached = self._held.get(source_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        with self._lock:
            cached = self._held.get(source_id)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            # Counted first and filled in place: a list of 666,087 small byte
            # strings joined afterwards would hold the vectors three times.
            n, k = conn.execute(
                "SELECT count(*), max(length(vector)) / 4 FROM patron_factors "
                "WHERE source_id = %s AND n_ratings >= %s",
                (source_id, READERS_MIN_RATINGS)).fetchone()
            held = None
            if n:
                matrix = np.zeros((n, int(k)), dtype=np.float32)
                refs = []
                with conn.transaction(), conn.cursor("bookrs_readers") as cur:
                    cur.itersize = 50_000
                    cur.execute("SELECT patron_ref, vector FROM patron_factors "
                                "WHERE source_id = %s AND n_ratings >= %s",
                                (source_id, READERS_MIN_RATINGS))
                    for i, (ref, vector) in enumerate(cur):
                        if i == n:              # rows written since the count
                            break
                        refs.append(ref)
                        matrix[i] = np.frombuffer(vector, dtype="<f4")
                matrix = matrix[:len(refs)]
                held = (np.array(refs, dtype=f"S{max(len(r) for r in refs)}"), matrix)
                log.info("readers' vectors for library %d: %d readers, k = %d",
                         source_id, len(refs), int(k))
            self._held[source_id] = (stamp, held)
            return held


_readers = _ReaderCache()


@app.get("/patrons/me/readers-like-you", include_in_schema=False)
def patron_readers_like_you(
    response: Response,
    source_id: int = Query(..., ge=1),
    limit: int = Query(6, ge=1, le=24),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
    x_bookrs_token: str | None = Header(None),
    x_bookrs_patron: str | None = Header(None),
    x_bookrs_recent: str | None = Header(None),
) -> dict:
    """Books liked by the readers whose taste is closest to this patron's.

    The patron is placed from their ratings by the whole-catalogue solve,
    the one ALS made for every reader it trained on, so the result is
    comparable with those readers' stored vectors (patron_factors). The
    READERS_LIKE_YOU closest by cosine, the patron left out, among readers
    with READERS_MIN_RATINGS ratings or more, are "readers like you". Their ratings of READERS_LIKED stars or more are counted
    per book; a book counts once at least READERS_AGREE of them liked it,
    and the list is ordered by how many did (ties: by how close they
    are). Every book the patron rated is left out, in any edition; one
    record per book; paged like the recommendations.

    ``liked_by`` on each book is that count, so a page can say "liked by
    7 of 50 readers like you". A patron with no ratings, or a library
    with no stored readers' vectors (a refit before migration 10), gets
    an empty list.
    """
    from bookrs.recommend.confidence import rating_confidence
    from bookrs.recommend.folding import place_as_trained

    _authorise_patron(x_bookrs_token, x_bookrs_patron)
    response.headers["Cache-Control"] = "no-store, private"

    with pool.connection() as conn:
        ratings = _patron_ratings(conn, source_id, x_bookrs_patron, x_bookrs_recent)
        answer = {"readers": 0, "ratings_used": len(ratings), "offset": offset,
                  "has_more": False, "results": []}
        space = _spaces.get(conn, source_id) if ratings else None
        held = _readers.get(conn, source_id) if space is not None else None
        if held is None:
            return answer
        x = place_as_trained({int(w): float(rating_confidence(r, 1.0 if d else 0.0))
                              for w, r, d in ratings}, space)
        if x is None or not np.linalg.norm(x):
            return answer
        refs, matrix = held
        closeness = matrix @ (x / np.linalg.norm(x)).astype(np.float32)
        closeness[refs == x_bookrs_patron.encode()] = -np.inf
        k = min(READERS_LIKE_YOU, int(np.isfinite(closeness).sum()))
        if k <= 0:
            return answer
        top = np.argpartition(-closeness, k - 1)[:k]
        near = {refs[i].decode(): float(closeness[i]) for i in top}

        liked: dict[int, list] = {}
        for ref, work_id in conn.execute(
                "SELECT patron_ref, work_id FROM ratings WHERE source_id = %s "
                "AND patron_ref = ANY(%s) AND rating >= %s",
                (source_id, list(near), READERS_LIKED)):
            liked.setdefault(int(work_id), []).append(near[ref])
        rated_ids = [int(w) for w, _, _ in ratings]
        own = set(rated_ids)
        ranked = sorted(((len(v), sum(v), w) for w, v in liked.items()
                         if len(v) >= READERS_AGREE and w not in own), reverse=True)
        ranked = ranked[:2 * LIST_MAX + 50]
        cosine = _catalogue_cosine(conn)
        rated = _summaries(conn, rated_ids)
        # The score carries the count, so it stays with the book through
        # the choice of edition.
        found = _summaries(conn, [w for _, _, w in ranked], {w: float(n) for n, _, w in ranked})
        books = _one_per_work(found, cosine, seen=rated)
        page, more = _page(books, offset, limit)
        page = _best_editions(conn, page, cosine, seen=rated)

    answer.update(readers=len(near), has_more=more, results=[
        {key: value for key, value in _summary(w).items() if key != "score"}
        | {"liked_by": int(w.score)} for w in page])
    return answer


# A patron's favourite genre: the one holding most of the books they
# rated GENRE_LIKED stars or more.
GENRE_LIKED = 4


@app.get("/patrons/me/genre", include_in_schema=False)
def patron_genre(
    response: Response,
    source_id: int = Query(..., ge=1),
    genre: str | None = Query(None, min_length=1, max_length=80),
    limit: int = Query(6, ge=1, le=24),
    offset: int = Query(0, ge=0, lt=LIST_MAX),
    x_bookrs_token: str | None = Header(None),
    x_bookrs_patron: str | None = Header(None),
    x_bookrs_recent: str | None = Header(None),
) -> dict:
    """Popular in a genre, for one patron: their favourite unless another
    is asked for, and none of the books they rated, in any edition.

    ``favourite`` is the genre holding most of the books the patron rated
    GENRE_LIKED stars or more (ties: the larger genre), with how many;
    null for a patron who liked none. With no ``genre`` asked and no
    favourite, the list is empty.
    """
    from collections import Counter

    _authorise_patron(x_bookrs_token, x_bookrs_patron)
    response.headers["Cache-Control"] = "no-store, private"

    with pool.connection() as conn:
        mine = _patron_ratings(conn, source_id, x_bookrs_patron, x_bookrs_recent)
        shelf = dict(conn.execute(
            "SELECT DISTINCT ON (work_id) work_id, collection FROM items "
            "WHERE work_id = ANY(%s) AND collection IS NOT NULL AND collection <> '' "
            "ORDER BY work_id", ([w for w, _, _ in mine],)).fetchall())
        rated = [(w, r, shelf.get(w)) for w, r, _ in mine]
        size = {g["name"]: g["books"] for g in _genre_list(conn, source_id)}
        liked = Counter(g for _, stars, g in rated if g and stars >= GENRE_LIKED)
        favourite = None
        if liked:
            name = max(liked, key=lambda g: (liked[g], size.get(g, 0)))
            favourite = {"name": name, "liked": liked[name]}
        chosen = genre or (favourite or {}).get("name")
        answer = {"favourite": favourite, "genre": chosen, "ratings_used": len(rated),
                  "offset": offset, "has_more": False, "results": []}
        if not chosen:
            return answer
        seen = _summaries(conn, [int(w) for w, _, _ in rated])
        books = _genre_books(conn, source_id, chosen, min(offset + limit, LIST_MAX), seen)
        page, more = _page(books, offset, limit)
        page = _best_editions(conn, page, seen=seen)
    answer.update(has_more=more, results=[
        {k: v for k, v in _summary(w).items() if k != "score"} for w in page])
    return answer


# How many of the closest books by meaning a patron's taste may reorder.
# Taste reorders what the words found; it never brings in a book the
# words did not find. The thesis put it as "query intent dominates, user
# taste re-ranks results" (BookRS-System, personalized_search).
PERSONAL_SEARCH_POOL = 100
# The thesis's weights: 0.7 meaning, 0.3 taste, each rescaled to 0-1.
PERSONAL_SEARCH_TASTE = 0.3
# Taste reorders only when the words found a close match: the cosine of
# the best candidate at least this. Below it nothing found is close, all
# the candidates sit about equally far from the words, and the rescaled
# 0.3 of taste would decide the order alone: on the UCSD catalogue, "the
# art of coding" put a patron's favourite romance first, ahead of the
# books on the craft of writing. The OPAC's own bar for a close match is
# the same (widget.js data-min-score, 0.55); a library that changes one
# should change both.
PERSONAL_SEARCH_MIN_MATCH = float(os.environ.get("BOOKRS_PERSONAL_SEARCH_MIN_MATCH", 0.55))


@app.get("/patrons/me/search", include_in_schema=False)
def patron_search(
    response: Response,
    q: str = Query(..., min_length=2, max_length=300),
    source_id: int = Query(..., ge=1),
    limit: int = Query(20, ge=1, le=50),
    exclude_rated: bool = Query(
        False, description="Leave out the books the patron rated, in any edition."),
    sort: str = Query("meaning", pattern="^(meaning|popular)$",
                      description="As /search/semantic; popular leaves taste out."),
    offset: int = Query(0, ge=0, lt=LIST_MAX,
                        description="Books to skip: the next page, for \"Show more\"."),
    min_score: float = Query(0.0, ge=-1.0, le=1.0,
                             description="Drop books less close in meaning than this."),
    x_bookrs_token: str | None = Header(None),
    x_bookrs_patron: str | None = Header(None),
    x_bookrs_recent: str | None = Header(None),
) -> dict:
    """Search by meaning, reordered by one patron's ratings.

    ``exclude_rated``: for "Because you searched", where a book the patron
    already rated is no news. A search the patron typed keeps them.

    The candidates are exactly what /search/semantic finds for the same
    words: the PERSONAL_SEARCH_POOL closest. Each is then scored

        0.7 * meaning + 0.3 * taste

    with both rescaled to 0-1 across the candidates; taste is the
    patron's scores (folding.reader_scores, as for recommendations)
    for the work. A patron with no ratings, or a library
    with no model, gets the plain meaning order and method "none".
    Words that found no close match (the best candidate below
    PERSONAL_SEARCH_MIN_MATCH) get the plain meaning order too, whatever
    the method: there is nothing for taste to reorder, only books taste
    would choose on its own. ``reordered`` says whether taste changed
    the order, so a page can say truthfully whether the order is theirs.

    Each result keeps ``score``, the cosine between the words and the
    book, so a page can still tell a close match from a distant one
    after the order has changed.
    """
    from bookrs.recommend.confidence import rating_confidence
    from bookrs.recommend.folding import reader_scores

    _authorise_patron(x_bookrs_token, x_bookrs_patron)
    response.headers["Cache-Control"] = "no-store, private"

    with pool.connection() as conn:
        found = _semantic_candidates(conn, q, PERSONAL_SEARCH_POOL, source_id)
        ratings = _patron_ratings(conn, source_id, x_bookrs_patron, x_bookrs_recent)
        space = _spaces.get(conn, source_id) if ratings else None
        counts = _edition_counts(conn, found)
        cosine = _catalogue_cosine(conn)

    scores, method = (None, "none")
    if space is not None:
        scores, method = reader_scores(
            {int(w): float(rating_confidence(r, 1.0 if d else 0.0))
             for w, r, d in ratings}, space)

    reordered = False
    close = bool(found) and max(w.score for w in found) >= PERSONAL_SEARCH_MIN_MATCH
    if scores is not None and close and sort != "popular":
        reordered = True
        meaning = np.array([w.score for w in found], dtype=np.float32)
        taste = np.full(len(found), np.nan, dtype=np.float32)
        for j, w in enumerate(found):
            row = space.index.get(w.id)
            if row is not None:
                taste[j] = float(scores[row])
        # A book with no factors (no one has rated it) gets the lowest
        # taste among the candidates: no evidence for it, none against.
        taste = np.where(np.isnan(taste), np.nanmin(taste) if np.isfinite(taste).any()
                         else 0.0, taste)

        def unit(x):
            return (x - x.min()) / (x.max() - x.min() + 1e-9)

        combined = (1 - PERSONAL_SEARCH_TASTE) * unit(meaning) \
            + PERSONAL_SEARCH_TASTE * unit(taste)
        order = np.argsort(-combined, kind="stable")
        found = [found[j] for j in order]

    seen = []
    if exclude_rated and ratings:
        with pool.connection() as conn:
            seen = _summaries(conn, [int(w) for w, _, _ in ratings])
        own = {w.id for w in seen}
        found = [w for w in found if w.id not in own]
    # The page's own floor, before paging: a page is never short because
    # the books it would hold were too far.
    found = [w for w in found if w.score is None or w.score >= min_score]
    ranked = None
    if sort == "popular":
        with pool.connection() as conn:
            ranked = _most_read(conn, found, cosine, seen)
    if ranked is not None:
        whole = ranked
        ordered = ranked[offset:offset + limit]
    else:
        whole = _one_per_work(_collapse_editions(found), cosine, seen=seen, counts=counts)
        with pool.connection() as conn:
            ordered = _best_editions(conn, whole[offset:offset + limit], cosine, seen=seen)
    return {
        "query": q,
        "sort": "popular" if ranked is not None else "meaning",
        "method": method,
        "ratings_used": len(ratings),
        # Whether the patron's taste changed the order. False for a
        # patron with no ratings and for words that found no close
        # match; the results are then in plain meaning order.
        "reordered": reordered,
        "count": len(ordered),
        "offset": offset,
        "has_more": len(whole) > offset + limit,
        "results": [_summary(w) | ({"readers": w.readers} if ranked is not None else {})
                    for w in ordered],
    }
