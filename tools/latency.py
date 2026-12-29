"""How long the API takes to answer, route by route.

Calls each route the OPAC uses, one request at a time, after two
warm-up calls, and prints the median, the 95th percentile and the
slowest of ``--repeat`` answers, in milliseconds, with the HTTP status.
The patron routes are called as Koha calls them (the service token and a
patron's hash), for two real readers of the library: one with about 20
ratings and one with about 200.

Run inside the platform's network, where the API is ``http://api:8000``:

    docker compose run --rm -T -v "$PWD/tools:/app/tools:ro" api \\
        python tools/latency.py --source-id 54

Reads the platform's database for a book, a genre and the two readers;
sends only GET requests; changes nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

QUERIES = ("a boy who discovers he is a wizard", "a detective story in old london",
           "une histoire d'amour pendant la guerre")


def call(url: str, headers: dict) -> tuple[float, int]:
    req = urllib.request.Request(url, headers=headers)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        e.read()
        status = e.code
    return (time.perf_counter() - t0) * 1000.0, status


def measure(url: str, headers: dict, repeat: int) -> dict:
    for _ in range(2):
        call(url, headers)
    times, statuses = [], set()
    for _ in range(repeat):
        ms, status = call(url, headers)
        times.append(ms)
        statuses.add(status)
    times.sort()
    p95 = times[min(len(times) - 1, int(round(0.95 * (len(times) - 1))))]
    return {"median": statistics.median(times), "p95": p95, "max": times[-1],
            "status": "/".join(str(s) for s in sorted(statuses))}


def readers(conn, source_id: int) -> list[tuple[str, int]]:
    """Two real readers: about 20 ratings and about 200."""
    out = []
    for lo, hi in ((18, 22), (180, 220)):
        row = conn.execute(
            "SELECT patron_ref, n_ratings FROM patron_factors WHERE source_id = %s "
            "AND n_ratings BETWEEN %s AND %s ORDER BY patron_ref LIMIT 1",
            (source_id, lo, hi)).fetchone()
        if row:
            out.append((row[0], int(row[1])))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--url", default="http://api:8000")
    ap.add_argument("--repeat", type=int, default=30)
    ap.add_argument("--json", default=None)
    a = ap.parse_args(argv)

    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        book = conn.execute(
            "SELECT f.work_id FROM work_factors f JOIN works w ON w.id = f.work_id "
            "WHERE w.source_id = %s ORDER BY f.n_patrons DESC LIMIT 1", (a.source_id,)).fetchone()[0]
        genre = conn.execute(
            "SELECT i.collection FROM items i JOIN works w ON w.id = i.work_id "
            "WHERE w.source_id = %s AND i.collection <> '' LIMIT 1", (a.source_id,)).fetchone()[0]
        who = readers(conn, a.source_id)

    sid = a.source_id
    q = urllib.parse.quote
    public = [
        ("popular in this library", f"/works/popular?source_id={sid}&limit=6"),
        ("highly rated in this library", f"/works/highly-rated?source_id={sid}&limit=6"),
        ("popular in a genre", f"/genres/popular?source_id={sid}&genre={q(genre)}&limit=6"),
        ("similar books (record page)", f"/works/{book}/similar?limit=6"),
    ] + [(f"search by meaning: \"{t}\"", f"/search/semantic?source_id={sid}&q={q(t)}&limit=24")
         for t in QUERIES]
    patron = [
        ("recommended for you", f"/patrons/me/recommendations?source_id={sid}&limit=6"),
        ("because you rated", f"/patrons/me/because?source_id={sid}&limit=6"),
        ("readers like you", f"/patrons/me/readers-like-you?source_id={sid}&limit=6"),
        ("popular in your genre", f"/patrons/me/genre?source_id={sid}&limit=6"),
        ("search, ordered by taste", f"/patrons/me/search?source_id={sid}&q={q(QUERIES[0])}&limit=24"),
    ]
    token = os.environ.get("BOOKRS_SERVICE_TOKEN", "")

    rows = []
    for name, path in public:
        rows.append(("anyone", name, measure(a.url + path, {}, a.repeat)))
    for ref, n in who:
        headers = {"X-Bookrs-Token": token, "X-Bookrs-Patron": ref}
        for name, path in patron:
            rows.append((f"reader, {n} ratings", name, measure(a.url + path, headers, a.repeat)))

    print(f"API response times, {a.repeat} calls each after 2 warm-up calls, one at a time "
          f"(milliseconds).\n")
    print(f"{'who':<20}{'route':<58}{'median':>8}{'p95':>8}{'max':>8}  status")
    for who_, name, m in rows:
        print(f"{who_:<20}{name:<58}{m['median']:>8.0f}{m['p95']:>8.0f}{m['max']:>8.0f}  {m['status']}")
    if not token:
        print("\nBOOKRS_SERVICE_TOKEN is not set here: the patron routes answer 401/503.")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump([{"who": w, "route": n, **m} for w, n, m in rows], fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
