"""Open Library selection: which candidates go into the test library.

Reads data/openlibrary/candidates.parquet and ucsd_links.parquet (written
by tools/openlibrary_candidates.py) and writes selected.parquet: up to CAP
editions per language, so the languages are as even as the data allows.
Nothing here touches Koha; writing MARC records from the selection is the
next step.

Two rules decide the set.

* A book's description must be in the book's own language. Open Library
  gives an edition without a description its work's, and the work's is
  usually in the original language: a Spanish edition would otherwise
  come in with an English text, which no Spanish library record has and
  which would muddle the embedding test. The language is detected, and a
  language the detector cannot recognise is left out rather than taken on
  trust.
* Within a language, works that test entity resolution come first: a work
  already chosen in another language (a translation pair), a work that is
  also a UCSD book (a new edition of a book the library holds), a work
  with several editions in the language. They may fill only CASE_SHARE of
  the quota: the rest goes to works the library does not hold, so every
  language also brings new books for search (without the limit, English
  brought none, its whole quota going to new editions of UCSD books). If
  a language runs out of new works, the cases fill the gap. Up to
  EDITIONS_PER_WORK editions of a work are taken, in a fixed, hash-based
  order, so a rerun chooses the same books.

    docker compose --profile fixture run --rm fixture \\
        python tools/openlibrary_select.py
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

CAP = 400
EDITIONS_PER_WORK = 3
CASE_SHARE = 0.5   # at most this part of a language's quota for entity-resolution cases
DETECT_CHARS = 500

# Open Library's language codes -> the codes the detector (langdetect) can
# answer for this language. Two codes are one language (Norwegian), and
# Malay is read by the detector as Indonesian, its close neighbour.
DETECTED_AS = {
    "eng": {"en"}, "spa": {"es"}, "fre": {"fr"}, "ger": {"de"}, "dut": {"nl"},
    "por": {"pt"}, "ita": {"it"}, "chi": {"zh-cn", "zh-tw"}, "pol": {"pl"},
    "swe": {"sv"}, "tur": {"tr"}, "rus": {"ru"}, "dan": {"da"}, "ind": {"id"},
    "may": {"id"}, "rum": {"ro"}, "cat": {"ca"}, "ukr": {"uk"}, "nor": {"no"},
    "jpn": {"ja"}, "heb": {"he"}, "vie": {"vi"}, "fin": {"fi"}, "hin": {"hi"},
    "ara": {"ar"}, "cze": {"cs"}, "kor": {"ko"}, "hrv": {"hr"}, "gre": {"el"},
    "bul": {"bg"}, "per": {"fa"}, "hun": {"hu"}, "urd": {"ur"}, "mar": {"mr"},
    "guj": {"gu"}, "est": {"et"}, "lit": {"lt"}, "lav": {"lv"}, "slo": {"sk"},
    "slv": {"sl"}, "alb": {"sq"}, "mac": {"mk"}, "tha": {"th"},
}
SAME_LANGUAGE = {"nob": "nor"}
# The model reads these, but the detector cannot check them, so they stay out.
UNCHECKABLE = {"arm", "geo", "mon", "kur", "bur", "glg", "srp"}


def _order(key: str) -> str:
    return hashlib.md5(key.encode()).hexdigest()


def langdetect_detector():
    from langdetect import DetectorFactory, detect
    DetectorFactory.seed = 0

    def detect_one(text: str) -> str:
        try:
            return detect(text[:DETECT_CHARS])
        except Exception:
            return "?"
    return detect_one


def select(cand: pd.DataFrame, links: pd.DataFrame, detect, cap: int = CAP,
           per_work: int = EDITIONS_PER_WORK, case_share: float = CASE_SHARE) -> pd.DataFrame:
    """The chosen editions, each with its detected language and the reason
    its work came first ("translation", "ucsd", "editions" or "rest")."""
    cand = cand.copy()
    cand["lang"] = cand["lang"].replace(SAME_LANGUAGE)
    cand = cand[cand["lang"].isin(DETECTED_AS.keys())]
    ucsd = links.groupby("work_key")["ucsd_book_id"].apply(sorted).to_dict()
    cand["_order"] = cand["edition_key"].map(_order)
    detected: dict[str, str] = {}

    def own_language(row) -> bool:
        if row.edition_key not in detected:
            detected[row.edition_key] = detect(row.description)
        return detected[row.edition_key] in DETECTED_AS[row.lang]

    # English last, so that its translation partners are known by then;
    # the rest smallest first, which changes nothing but the log order.
    sizes = cand["lang"].value_counts()
    langs = sorted((l for l in sizes.index if l != "eng"), key=lambda l: (sizes[l], l))
    if "eng" in sizes.index:
        langs.append("eng")
    langs_of_work = cand.groupby("work_key")["lang"].agg(set).to_dict()
    chosen_in: dict[str, set[str]] = defaultdict(set)
    picked = []

    for lang in langs:
        rows = cand[cand["lang"] == lang]
        per_lang_work = rows["work_key"].value_counts()
        editions_of = {w: g.sort_values("_order") for w, g in rows.groupby("work_key")}

        def rank(work: str) -> tuple:
            partner_chosen = bool(chosen_in[work] - {lang})
            translated = partner_chosen or len(langs_of_work[work]) > 1
            return (not partner_chosen, not translated, work not in ucsd,
                    per_lang_work[work] < 2, _order(work))

        def reason_of(r: tuple) -> str:
            return ("translation" if not r[1] else "ucsd" if not r[2]
                    else "editions" if not r[3] else "rest")

        ranked = [(w, reason_of(rank(w))) for w in sorted(per_lang_work.index, key=rank)]
        cases = [(w, why) for w, why in ranked if why != "rest"]
        new = [(w, why) for w, why in ranked if why == "rest"]
        taken = 0

        def take(works, limit) -> None:
            nonlocal taken
            for work, why in works:
                if taken >= limit:
                    return
                if lang in chosen_in[work]:
                    continue
                took_here = 0
                for row in editions_of[work].itertuples():
                    if took_here >= per_work or taken >= limit:
                        break
                    if own_language(row):
                        picked.append({**row._asdict(), "detected": detected[row.edition_key],
                                       "reason": why, "ucsd_book_ids": ucsd.get(work, [])})
                        took_here += 1
                        taken += 1
                if took_here:
                    chosen_in[work].add(lang)

        # Entity-resolution cases may fill only part of the quota, so that
        # every language also brings works the library does not hold yet;
        # whatever new works cannot fill goes back to the cases.
        take(cases, int(cap * case_share))
        take(new, cap)
        take(cases, cap)

    out = pd.DataFrame(picked).drop(columns=["Index", "_order"], errors="ignore")
    return out


def summary(sel: pd.DataFrame) -> pd.DataFrame:
    langs_per_work = sel.groupby("work_key")["lang"].nunique()
    eds_per_work_lang = sel.groupby(["lang", "work_key"]).size()
    rows = []
    for lang, g in sel.groupby("lang"):
        works = g["work_key"].unique()
        rows.append({
            "lang": lang, "editions": len(g), "works": len(works),
            "multi": int((eds_per_work_lang[lang] >= 2).sum()),
            "translated": int((langs_per_work[works] >= 2).sum()),
            "ucsd": int(g.drop_duplicates("work_key")["ucsd_book_ids"].map(len).gt(0).sum()),
        })
    return pd.DataFrame(rows).sort_values("editions", ascending=False)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="openlibrary_select", description=__doc__.split("\n")[0])
    ap.add_argument("--dir", default="data/openlibrary")
    ap.add_argument("--cap", type=int, default=CAP)
    a = ap.parse_args(argv)
    d = Path(a.dir)
    cand = pd.read_parquet(d / "candidates.parquet")
    links_path = d / "ucsd_links.parquet"
    links = (pd.read_parquet(links_path) if links_path.exists()
             else pd.DataFrame({"work_key": [], "ucsd_book_id": []}))
    left_out = cand["lang"].replace(SAME_LANGUAGE)
    left_out = left_out[left_out.isin(UNCHECKABLE)].value_counts()
    print(f"{len(cand):,} candidates; cap {a.cap} editions a language, "
          f"up to {EDITIONS_PER_WORK} of one work", flush=True)
    if len(left_out):
        print("left out, the detector cannot check their language: "
              + ", ".join(f"{l} ({n})" for l, n in left_out.items()), flush=True)

    sel = select(cand, links, langdetect_detector(), cap=a.cap)
    sel.to_parquet(d / "selected.parquet", index=False)
    s = summary(sel)
    print(f"\n{'lang':<5} {'editions':>9} {'works':>6} {'2+ editions':>12} {'translated':>11} {'ucsd':>5}")
    for r in s.itertuples():
        print(f"{r.lang:<5} {r.editions:>9,} {r.works:>6,} {r.multi:>12,} {r.translated:>11,} {r.ucsd:>5,}")
    reasons = Counter(sel.drop_duplicates(["lang", "work_key"])["reason"])
    print(f"\n{len(sel):,} editions of {sel['work_key'].nunique():,} works in {len(s)} languages "
          f"-> {d / 'selected.parquet'}")
    print("works chosen first because: " + ", ".join(f"{k} {v:,}" for k, v in reasons.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
