"""Fit the factorisation and store the result."""

from __future__ import annotations

import logging
import time

import numpy as np
import psycopg

from bookrs.recommend.als import (
    FACTORISER_VERSION,
    ALSParams,
    TrainingStats,
    build_matrix,
    fit_model,
    load_interactions,
    normalise,
)

log = logging.getLogger(__name__)


SIGNALS = ("loans", "ratings")


def factorise(conn: psycopg.Connection, params: ALSParams | None = None,
              source_id: int | None = None, signal: str = "loans") -> TrainingStats:
    """Refit from the chosen signal and replace the stored factors.

    ``signal`` is what the library has: ``loans`` weighs circulation by
    intensity (``confidence.py``), ``ratings`` weighs star ratings by
    the thesis's formula. One or the other, not a mixture: a loan and a
    rating are different statements about a book, and how to add them
    is a question nothing here has measured.

    Replaced wholesale rather than updated in place: a refit produces a
    new factor space, and old vectors are not comparable to new ones.
    Leaving stale rows behind would mean similarity computed across two
    unrelated spaces, which returns confident nonsense rather than an
    error.
    """
    params = params or ALSParams()
    if signal not in SIGNALS:
        raise ValueError(f"signal must be one of {SIGNALS}")

    if signal == "ratings":
        from bookrs.recommend.ratings import build_rating_matrix, load_ratings

        refs: list[str] = []
        u, w, r, d = load_ratings(conn, source_id, refs)
        if not len(u):
            raise ValueError(
                "No ratings stored. Read them from the library first "
                "(bookrs.ingestion.direct).")
        rows: list[int] = []
        matrix, works, stats = build_rating_matrix(u, w, r, d, params, rows)
    else:
        interactions = load_interactions(conn, source_id)
        if not interactions:
            raise ValueError(
                "No circulation history. Collaborative filtering needs loans; "
                "harvest them before factorising."
            )
        matrix, _patrons, works, stats = build_matrix(interactions, params)

    log.info("matrix %dx%d, %d observations, %.2f%% dense",
             matrix.shape[0], matrix.shape[1], matrix.nnz, stats.density)

    started = time.monotonic()
    raw, readers = fit_model(matrix, params)
    factors = normalise(raw)
    stats.seconds = time.monotonic() - started

    # Patrons per work, so the ranking layer can tell a work backed by
    # two of them from one backed by two hundred -- and so a reader with
    # no history at all can be shown what most people chose.
    per_work = np.asarray((matrix > 0).sum(axis=0)).ravel()

    # The signal is stored with every row. The OPAC names it -- "Readers
    # also borrowed" is true of loans and false of ratings -- and a
    # factor table cannot otherwise say which it was learned from.
    payload = [
        (work_id, factors[column].tolist(), raw[column].tolist(),
         factors.shape[1], FACTORISER_VERSION, int(per_work[column]), signal)
        for column, work_id in enumerate(works)
    ]

    with conn.cursor() as cur:
        cur.execute("TRUNCATE work_factors")
        cur.executemany(
            """
            INSERT INTO work_factors (work_id, vector, raw_vector, dimensions,
                                      factoriser_version, n_patrons, signal)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            payload,
        )
        # Each reader's vector too, for "Readers like you": the readers whose
        # taste is closest to a patron's. One library at a time, as the
        # scheduled refit runs; a refit over every library at once has no
        # one library to file them under, and keeps none.
        cur.execute("DELETE FROM patron_factors"
                    + ("" if source_id is None else " WHERE source_id = %s"),
                    () if source_id is None else (source_id,))
        if signal == "ratings" and source_id is not None:
            unit = normalise(readers)
            per_reader = np.diff(matrix.indptr)
            with cur.copy("COPY patron_factors (source_id, patron_ref, vector, n_ratings) "
                          "FROM STDIN") as copy:
                for row, patron in enumerate(rows):
                    copy.write_row((source_id, refs[patron],
                                    unit[row].astype("<f4").tobytes(), int(per_reader[row])))
            log.info("stored %d readers' vectors", len(rows))
        if signal == "ratings" and source_id is not None:
            from bookrs.recommend.highly_rated import store
            store(cur, source_id, w, r)
    conn.commit()

    log.info("stored %d work factors in %.1fs", len(payload), stats.seconds)
    return stats
