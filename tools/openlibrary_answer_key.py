#!/usr/bin/env python3
"""The entity-resolution answer key, by Koha record number.

Reads data/openlibrary/selected.parquet and ucsd_links.parquet, and
Koha's biblioitems.url (read-only) to find which Koha record is which
Open Library edition (856$u https://openlibrary.org/books/OL…M) and which
is which UCSD book (https://www.goodreads.com/book/show/<id>). Writes
data/openlibrary/answer_key.csv: one row per Koha record that the key
speaks about, with the Open Library work it belongs to.

    biblionumber, side (ol | ucsd), work_key, lang, edition_key, ucsd_book_id

An Open Library record belongs to its edition's work. A UCSD record
belongs to every chosen Open Library work one of whose editions has its
ISBN (tools/openlibrary_candidates.py made those links); the scorer
joins works that share a UCSD book. The platform never reads this file:
bookrs/evaluation/entity.py scores the platform's same-book decisions
against it.

    docker compose --profile fixture run --rm fixture \\
        python tools/openlibrary_answer_key.py
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pandas as pd

OL_PREFIX = "https://openlibrary.org/books/"
GOODREADS_PREFIX = "https://www.goodreads.com/book/show/"
COLUMNS = ["biblionumber", "side", "work_key", "lang", "edition_key", "ucsd_book_id"]


def build_key(selected: pd.DataFrame, links: pd.DataFrame,
              ol_records: dict[str, int], ucsd_records: dict[str, list[int]]) -> pd.DataFrame:
    """The answer key. ``ol_records``: Open Library edition id (OL…M) ->
    Koha record; ``ucsd_records``: Goodreads id -> Koha records. Chosen
    editions no longer in Koha (deleted there) are left out."""
    rows = []
    chosen_works = set()
    for e in selected.itertuples():
        bn = ol_records.get(str(e.edition_key).rsplit("/", 1)[-1])
        if bn is None:
            continue
        chosen_works.add(e.work_key)
        rows.append((bn, "ol", e.work_key, e.lang, e.edition_key, ""))
    for link in links.itertuples():
        if link.work_key not in chosen_works:
            continue
        for bn in ucsd_records.get(str(link.ucsd_book_id), ()):
            rows.append((bn, "ucsd", link.work_key, "", "", str(link.ucsd_book_id)))
    key = pd.DataFrame(rows, columns=COLUMNS).drop_duplicates()
    return key.sort_values(["work_key", "side", "biblionumber"]).reset_index(drop=True)


def _koha_records(url: str, goodreads_ids: list[str]) -> tuple[dict, dict]:
    import pymysql
    from urllib.parse import unquote, urlparse

    u = urlparse(url)
    conn = pymysql.connect(host=u.hostname, port=u.port or 3306,
                           user=unquote(u.username or ""), password=unquote(u.password or ""),
                           database=u.path.lstrip("/"), charset="utf8mb4")
    ol, ucsd = {}, {}
    with conn.cursor() as cur:
        cur.execute("SELECT biblionumber, url FROM biblioitems WHERE url LIKE %s", (OL_PREFIX + "%",))
        for bn, link in cur.fetchall():
            ol[link[len(OL_PREFIX):].strip().rstrip("/")] = int(bn)
        for i in range(0, len(goodreads_ids), 1000):
            part = [GOODREADS_PREFIX + g for g in goodreads_ids[i:i + 1000]]
            cur.execute("SELECT biblionumber, url FROM biblioitems WHERE url IN ("
                        + ",".join(["%s"] * len(part)) + ")", part)
            for bn, link in cur.fetchall():
                ucsd.setdefault(link[len(GOODREADS_PREFIX):].strip(), []).append(int(bn))
    conn.close()
    return ol, ucsd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default="data/openlibrary")
    ap.add_argument("--url", default=os.environ.get("KOHA_DB_URL", ""))
    a = ap.parse_args(argv)
    if not a.url:
        ap.error("KOHA_DB_URL must be set, or --url given")
    d = Path(a.dir)
    selected = pd.read_parquet(d / "selected.parquet", columns=["edition_key", "work_key", "lang"])
    links = pd.read_parquet(d / "ucsd_links.parquet")
    links = links[links["work_key"].isin(set(selected["work_key"]))]
    ol, ucsd = _koha_records(a.url, sorted(set(links["ucsd_book_id"].astype(str))))
    key = build_key(selected, links, ol, ucsd)
    key.to_csv(d / "answer_key.csv", index=False)
    n_ol = int((key["side"] == "ol").sum())
    print(f"{n_ol:,} Open Library records of {len(selected):,} chosen found in Koha; "
          f"{int((key['side'] == 'ucsd').sum()):,} UCSD records linked by ISBN; "
          f"{key['work_key'].nunique():,} works -> {d / 'answer_key.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
