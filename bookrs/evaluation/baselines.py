"""Strong simple baselines: EASE^R and item-KNN.

A recommender is only as good as what it is measured against. The
most-rated list and content are weak yardsticks; the field's standard
since Dacrema, Cremonesi and Jannach ("Are we really making much
progress?", RecSys 2019) is to add well-tuned simple collaborative
models. These two are the usual ones:

* **EASE^R** (Steck, WWW 2019): a linear item-to-item model with a
  closed form. ``B = I - P diagMat(1 / diag(P))`` with
  ``P = (X^T X + lambda I)^-1`` and a zero diagonal; a reader's scores
  are ``x_u B``. One hyperparameter, lambda.
* **Item-KNN** (Deshpande and Karypis, 2004): cosine similarity between
  the books' reader columns, each book keeping its ``k`` most similar;
  a reader's score for a book is the sum of its similarities to the
  books they rated. One hyperparameter, k.

Both work on whether a reader rated a book, not on the stars, as they
are usually run. Both hold a books-by-books matrix in memory, so they
are only run when the catalogue fits (``MAX_BOOKS``): on the 2,000-book
slice, not on the full catalogue, where the matrix alone would be
several terabytes. That is a property of the models, and the reason a
factor model such as ALS is what a whole library can use.

Each is tuned the standard way: on a validation split carved out of the
training ratings (never the test ratings), the value with the best
NDCG@10 on liked books is kept, and the model is refitted on all the
training ratings with it.
"""

from __future__ import annotations

import logging
import time

import numpy as np
from scipy.sparse import csr_matrix

log = logging.getLogger("bookrs.evaluation")

#: Largest catalogue a books-by-books matrix is built for (float32:
#: 20,000^2 * 4 bytes = 1.6 GB, with an inverse of twice that).
MAX_BOOKS = 20_000

EASE_LAMBDAS = (10.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0)
KNN_KS = (10, 25, 50, 100, 200, 500)


def gram(binary: csr_matrix) -> np.ndarray:
    """``X^T X`` as a dense float64 array: how many readers rated both."""
    return (binary.T @ binary).toarray().astype(np.float64)


def ease(G: np.ndarray, lam: float) -> np.ndarray:
    """EASE^R's item-to-item matrix from the Gram matrix ``G = X^T X``."""
    A = G.copy()
    A[np.diag_indices_from(A)] += lam
    P = np.linalg.inv(A)
    B = -P / np.diag(P)[None, :]
    np.fill_diagonal(B, 0.0)
    return B.astype(np.float32)


def item_knn(G: np.ndarray, k: int) -> np.ndarray:
    """Cosine item-KNN: row ``i`` keeps book ``i``'s ``k`` most similar
    books (itself excluded). A reader's scores are ``x_u S``."""
    norm = np.sqrt(np.diag(G))
    S = G / (np.outer(norm, norm) + 1e-12)
    np.fill_diagonal(S, 0.0)
    n = S.shape[0]
    if k < n - 1:
        drop = np.argpartition(-S, k, axis=1)[:, k:]
        np.put_along_axis(S, drop, 0.0, axis=1)
    return S.astype(np.float32)


BUILDERS = {
    "EASE^R": (ease, EASE_LAMBDAS, "lambda"),
    "item-KNN": (item_knn, KNN_KS, "k"),
}


def _next(name: str, largest, n: int):
    """One step past the top of the grid, or None when there is none."""
    if name == "item-KNN":
        k = min(n - 1, int(largest) * 2)
        return k if k > largest else None
    return largest * 4.0


#: How many times a grid is extended when the best value is its largest.
EXTENSIONS = 3


def tune(name: str, val_train: csr_matrix, val_score, grid=None) -> tuple[float, list, bool]:
    """The grid value with the best validation score, every score, and
    whether the choice still sits at the top of the grid.

    ``val_score(M)`` scores the item-to-item matrix ``M`` on the
    validation readers and returns mean NDCG@10 on liked books. When the
    best value is the grid's largest, the grid is extended upward (up to
    EXTENSIONS steps): a baseline tuned at the edge of its grid is not a
    tuned baseline.
    """
    build, default_grid, param = BUILDERS[name]
    grid = list(default_grid if grid is None else grid)
    G = gram(val_train)
    n = G.shape[0]
    tried: list[tuple[float, float]] = []

    def run(v):
        t = time.monotonic()
        s = float(val_score(build(G, v)))
        tried.append((v, s))
        log.info("  %s %s=%g: validation NDCG@10 %.4f (%.0fs)", name, param, v, s,
                 time.monotonic() - t)

    for v in grid:
        if name == "item-KNN" and v >= n:
            continue
        run(v)
    for _ in range(EXTENSIONS):
        best, top = max(tried, key=lambda t: t[1])[0], max(v for v, _ in tried)
        nxt = _next(name, top, n) if best == top else None
        if nxt is None:
            break
        run(nxt)
    best = max(tried, key=lambda t: t[1])[0]
    edge = best == max(v for v, _ in tried) and _next(name, best, n) is not None
    return best, tried, edge


def build(name: str, train: csr_matrix, value) -> np.ndarray:
    return BUILDERS[name][0](gram(train), value)
