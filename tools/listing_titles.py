"""Which catalogue titles carry a seller's listing, and what the
same-book rules compare instead (bookrs.api.main._title).

Prints how many titles the cut changes, a sample of them before and
after, and how many of the cut titles now equal another record's title
by the same first author. Reads the platform's own database only.

    docker compose run --rm -T api python tools/listing_titles.py --source-id 54
"""
from __future__ import annotations

import argparse
import os
import random
import sys
from collections import defaultdict
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bookrs.api.main import _first_author, _title, _whole_title  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-id", type=int, required=True)
    ap.add_argument("--show", type=int, default=40, help="Examples to print.")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args(argv)

    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute(
            "SELECT id, title, authors FROM works WHERE source_id = %s",
            (a.source_id,)).fetchall()

    works = [SimpleNamespace(id=r[0], title=r[1] or "", authors=list(r[2] or [])) for r in rows]
    by_key = defaultdict(set)
    for w in works:
        by_key[(_first_author(w), _whole_title(w))].add(w.id)

    changed = [w for w in works if _title(w) != w.title.strip()]
    meets = [w for w in changed if len(by_key[(_first_author(w), _whole_title(w))]) > 1]
    print(f"{len(works):,} titles; the cut changes {len(changed):,}; "
          f"{len(meets):,} of those now share a whole title with another record "
          f"by the same first author.")
    random.Random(a.seed).shuffle(changed)
    print(f"\n{min(a.show, len(changed))} examples (before -> compared as):")
    for w in changed[:a.show]:
        print(f"  {w.title!r}\n    -> {_title(w)!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
