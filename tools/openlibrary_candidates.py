"""Open Library candidates: recent books in the languages the model reads.

The UCSD catalogue stops around 2017. This finds newer books to add to the
test library (Koha): editions published 2018 or later, in one of the
languages the multilingual embedding model was trained on, with a real
description (the embedding reads it). It only reads Open Library, through
the CC0 copy on Hugging Face, and writes files under data/openlibrary/;
nothing here touches Koha. Choosing which candidates go into the library,
and writing their MARC records, are later steps.

Two answer keys for entity resolution come out of the same pass:

* every candidate keeps its Open Library work key, so editions of one work
  can be checked against the platform's same-book rules;
* ucsd_links.parquet links Open Library works to UCSD books by ISBN, so a
  new edition of a book already in the library is known to be the same
  book. Neither is ever shown to the platform: they score it, they do not
  help it decide.

Run it in the fixture service:

    docker compose --profile fixture run --rm fixture \\
        python tools/openlibrary_candidates.py
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SOURCE = "hf://datasets/open-index/open-library/data"

# The model's training languages (paraphrase-multilingual-MiniLM-L12-v2), as
# the MARC language codes Open Library uses.
LANGUAGES = {
    "alb": "Albanian", "ara": "Arabic", "arm": "Armenian", "bul": "Bulgarian",
    "bur": "Burmese", "cat": "Catalan", "chi": "Chinese", "cze": "Czech",
    "dan": "Danish", "dut": "Dutch", "eng": "English", "est": "Estonian",
    "fin": "Finnish", "fre": "French", "geo": "Georgian", "ger": "German",
    "glg": "Galician", "gre": "Greek", "guj": "Gujarati", "heb": "Hebrew",
    "hin": "Hindi", "hrv": "Croatian", "hun": "Hungarian", "ind": "Indonesian",
    "ita": "Italian", "jpn": "Japanese", "kor": "Korean", "kur": "Kurdish",
    "lav": "Latvian", "lit": "Lithuanian", "mac": "Macedonian", "mar": "Marathi",
    "may": "Malay", "mon": "Mongolian", "nob": "Norwegian", "nor": "Norwegian",
    "per": "Persian", "pol": "Polish", "por": "Portuguese", "rum": "Romanian",
    "rus": "Russian", "slo": "Slovak", "slv": "Slovenian", "spa": "Spanish",
    "srp": "Serbian", "swe": "Swedish", "tha": "Thai", "tur": "Turkish",
    "ukr": "Ukrainian", "urd": "Urdu", "vie": "Vietnamese",
}
FIRST_YEAR, LAST_YEAR = 2018, 2026
MIN_DESCRIPTION = 150   # characters; shorter is a sentence, not a description


def _quote(values) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(values))


def candidates_sql(source: str) -> str:
    """One row per candidate edition, its description taken from the
    edition or else from its work."""
    return f"""
    WITH e AS (
        SELECT key AS edition_key,
               json_extract_string(work_keys, '$[0]') AS work_key,
               title, subtitle, author_keys AS edition_author_keys,
               isbn_13, isbn_10, publishers, publish_date, series,
               translation_of, translated_from, number_of_pages,
               physical_format, by_statement,
               description AS edition_description, subjects AS edition_subjects,
               -- one language only: a record listing several is a parallel
               -- or bilingual text, and its language is not one thing
               regexp_extract(languages, '^\\["([a-z]{{3}})"\\]$', 1) AS lang,
               TRY_CAST(regexp_extract(publish_date, '(19|20)[0-9]{{2}}', 0) AS INTEGER) AS year
        FROM read_parquet('{source}/editions/*.parquet')
        WHERE languages IS NOT NULL AND publish_date IS NOT NULL
          AND title IS NOT NULL AND trim(title) <> ''
    ), recent AS (
        SELECT * FROM e
        WHERE lang IN ({_quote(LANGUAGES)}) AND year BETWEEN {FIRST_YEAR} AND {LAST_YEAR}
    ), w AS (
        SELECT key AS work_key, title AS work_title, description AS work_description,
               subjects AS work_subjects, author_keys AS work_author_keys
        FROM read_parquet('{source}/works/*.parquet')
        WHERE key IN (SELECT work_key FROM recent)
    ), joined AS (
        SELECT recent.*, w.work_title,
               COALESCE(NULLIF(trim(edition_description), ''),
                        NULLIF(trim(work_description), '')) AS description,
               CASE WHEN NULLIF(trim(edition_description), '') IS NOT NULL
                    THEN 'edition' ELSE 'work' END AS description_from,
               COALESCE(edition_subjects, work_subjects) AS subjects,
               COALESCE(edition_author_keys, work_author_keys) AS author_keys
        FROM recent LEFT JOIN w USING (work_key)
    )
    SELECT * EXCLUDE (edition_description, edition_subjects, edition_author_keys)
    FROM joined
    WHERE length(description) >= {MIN_DESCRIPTION}
      AND author_keys IS NOT NULL AND author_keys <> '[]'
    """


AUTHORS_SQL = """
    WITH k AS (
        SELECT edition_key,
               unnest(from_json(author_keys, '["VARCHAR"]')) AS author_key,
               generate_subscripts(from_json(author_keys, '["VARCHAR"]'), 1) AS pos
        FROM cand
    )
    SELECT k.edition_key, string_agg(a.name, '; ' ORDER BY k.pos) AS authors
    FROM k JOIN read_parquet('{source}/authors/*.parquet') a ON a.key = k.author_key
    WHERE a.name IS NOT NULL AND trim(a.name) <> ''
    GROUP BY k.edition_key
"""

# UCSD books whose ISBN-13 is an edition of an Open Library work, over all
# Open Library editions (not only recent ones): a 2021 reissue is a new
# record of a book UCSD already holds under its 2009 ISBN.
UCSD_LINKS_SQL = """
    WITH u AS (
        SELECT DISTINCT CAST(book_id AS VARCHAR) AS ucsd_book_id,
               regexp_extract(CAST(isbn13 AS VARCHAR), '^([0-9]{{13}})', 1) AS isbn
        FROM read_parquet('{ucsd}')
    ), o AS (
        SELECT json_extract_string(work_keys, '$[0]') AS work_key,
               unnest(from_json(isbn_13, '["VARCHAR"]')) AS isbn
        FROM read_parquet('{source}/editions/*.parquet')
        WHERE isbn_13 IS NOT NULL AND work_keys IS NOT NULL
    )
    SELECT DISTINCT o.work_key, u.ucsd_book_id
    FROM u JOIN o USING (isbn)
    WHERE u.isbn <> '' AND o.work_key IN (SELECT work_key FROM candidates)
"""


def _one(con, sql: str):
    return con.sql(sql).fetchall()[0][0]


def _say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def summary(con) -> list[tuple]:
    """Per language: candidate editions, works, works with 2+ editions, and
    works with editions in 2+ languages (translations, counted under each)."""
    return con.sql(f"""
        WITH per_work AS (
            SELECT work_key, count(*) AS editions, count(DISTINCT lang) AS langs
            FROM candidates GROUP BY work_key
        )
        SELECT c.lang, count(*) AS editions, count(DISTINCT c.work_key) AS works,
               count(DISTINCT CASE WHEN p.editions >= 2 THEN c.work_key END) AS multi,
               count(DISTINCT CASE WHEN p.langs >= 2 THEN c.work_key END) AS translated
        FROM candidates c JOIN per_work p USING (work_key)
        GROUP BY c.lang ORDER BY editions DESC
    """).fetchall()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="openlibrary_candidates", description=__doc__.split("\n")[0])
    ap.add_argument("--source", default=SOURCE, help="folder holding editions/, works/, authors/")
    ap.add_argument("--out", default="data/openlibrary")
    ap.add_argument("--ucsd-books", default="/source/thesis/bookrs_ucsd_books.parquet")
    ap.add_argument("--memory-limit", default="4GB")
    a = ap.parse_args(argv)

    import duckdb

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.sql(f"SET memory_limit = '{a.memory_limit}'")
    con.sql(f"SET temp_directory = '{out / 'tmp'}'")
    con.sql("SET preserve_insertion_order = false")

    start = time.time()
    _say(f"reading recent editions in {len(set(LANGUAGES.values()))} languages "
         f"({FIRST_YEAR}-{LAST_YEAR}, description of {MIN_DESCRIPTION}+ characters)")
    con.sql(f"CREATE TEMP TABLE cand AS {candidates_sql(a.source)}")
    _say(f"  {_one(con, 'SELECT count(*) FROM cand'):,} candidate editions")

    _say("naming their authors")
    con.sql(f"""CREATE TEMP TABLE candidates AS
        SELECT c.*, n.authors FROM cand c JOIN ({AUTHORS_SQL.format(source=a.source)}) n
        USING (edition_key)""")
    con.sql("DROP TABLE cand")
    con.sql(f"COPY candidates TO '{out / 'candidates.parquet'}' (FORMAT parquet)")
    total = _one(con, "SELECT count(*) FROM candidates")
    _say(f"  {total:,} with named authors -> {out / 'candidates.parquet'}")

    links = 0
    if Path(a.ucsd_books).exists():
        _say("linking their works to UCSD books by ISBN")
        con.sql(f"""COPY ({UCSD_LINKS_SQL.format(source=a.source, ucsd=a.ucsd_books)})
                        TO '{out / 'ucsd_links.parquet'}' (FORMAT parquet)""")
        links = _one(con, f"SELECT count(DISTINCT work_key) FROM '{out / 'ucsd_links.parquet'}'")
        _say(f"  {links:,} candidate works are also UCSD books -> {out / 'ucsd_links.parquet'}")
    else:
        _say(f"no UCSD books file at {a.ucsd_books}: skipping the UCSD links")

    print(f"\n{'language':<12} {'editions':>9} {'works':>8} {'2+ editions':>12} {'translated':>11}")
    for lang, editions, works, multi, translated in summary(con):
        print(f"{LANGUAGES[lang]:<12} {editions:>9,} {works:>8,} {multi:>12,} {translated:>11,}")
    print(f"\n{total:,} candidate editions; {links:,} works linked to UCSD; "
          f"{time.time() - start:,.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
