"""Encode works into vectors.

Model choice is a deployment configuration value. The default is
multilingual, measured rather than assumed: against a same-subject
similarity gap on real catalogue data, paraphrase-multilingual-MiniLM
scored +0.604 on English where all-MiniLM-L6-v2 scored +0.597, and
+0.301 on French where the English-only model scored +0.169. There is
no trade-off to weigh -- only a larger download and roughly a third of
the throughput. Both are 384-dimensional, so the schema is unaffected.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import numpy as np

from bookrs.embedding.text import WorkText

log = logging.getLogger(__name__)

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

# Bump when the embedding changes in a way that makes stored vectors
# incomparable to newly-generated ones: a different model, a different
# text composition, a different pooling rule. Vectors carry it so a
# change re-embeds rather than silently mixing two vector spaces --
# the same failure the ingestion mapper version prevents, one layer up.
#
# It also covers the other columns this stage writes. is_title_only is
# stored alongside the vector, so a change in how it is derived is a
# change in this stage's output even when every vector is identical.
#
# History:
#   1  initial
#   2  is_title_only recorded from the subject list rather than inferred
#      from punctuation in the assembled text.
#
#      The inference tested for ". " in the assembled string, which held
#      only while a title could never contain one. Extracting MARC part
#      designators put one there and moved the total from 120 to 119 --
#      which is what made it visible, not what caused it. The bug is
#      older: any title containing an abbreviation or an initial was
#      already miscounted.
#
#      Corrected, the count is 128 of 436 -- 29.4%, which is the figure
#      the README has always published. The old 120 was 27.5%, and that
#      wrong number had itself been quoted downstream. The fix restored
#      agreement between the code and its own documentation rather than
#      changing a published result.
#
#      Note this is not the 34.6% in the evidence document, which counts
#      records lacking 520, 650 and 505 directly from MARC. The embedder
#      also accepts 651 as a subject, so it counts fewer. Two correct
#      measurements of different things.
#   3 (29 Nov 2026): one passage per work, "title. By authors. description",
#      as the BookRS thesis built it (embedding/text.py); every work is
#      embedded again.
EMBEDDER_VERSION = 3


@dataclass
class EncodedWork:
    work_id: int
    vector: np.ndarray
    is_title_only: bool


def pick_device(setting: str | None, cuda_available: bool) -> str:
    """Where to encode: ``BOOKRS_EMBED_DEVICE`` is ``auto`` (the default:
    the GPU when PyTorch can see one, else the CPU), ``cpu`` or ``cuda``.

    ``cuda`` asked for and not there is an error, not a quiet fall back to
    the CPU: a run expected to take minutes would take hours.

    The vectors are the same either way, to float rounding: the model and
    its pooling do not change, so a catalogue half encoded on the CPU and
    half on the GPU is one vector space, and EMBEDDER_VERSION stays.
    """
    setting = (setting or "auto").strip().lower()
    if setting not in ("auto", "cpu", "cuda"):
        raise ValueError(f"BOOKRS_EMBED_DEVICE must be auto, cpu or cuda, not {setting!r}")
    if setting == "cuda" and not cuda_available:
        raise RuntimeError(
            "BOOKRS_EMBED_DEVICE=cuda, but PyTorch sees no GPU. The CPU image has "
            "no CUDA: start the embedding services with compose.gpu.yaml "
            "(see README, 'Embedding on a GPU').")
    if setting == "auto":
        return "cuda" if cuda_available else "cpu"
    return setting


def default_batch_size() -> int:
    """``BOOKRS_EMBED_BATCH_SIZE``, else 128."""
    return int(os.environ.get("BOOKRS_EMBED_BATCH_SIZE") or 128)


class Encoder:
    """Wraps a sentence-transformer with the project's pooling rule."""

    def __init__(self, model_name: str | None = None, batch_size: int | None = None,
                 device: str | None = None):
        # Imported lazily: sentence-transformers pulls in PyTorch, and
        # the text-assembly module above must stay importable without it.
        import torch
        from sentence_transformers import SentenceTransformer

        self.model_name = model_name or os.environ.get("EMBEDDING_MODEL", DEFAULT_MODEL)
        self.batch_size = batch_size or default_batch_size()
        self.device = pick_device(device or os.environ.get("BOOKRS_EMBED_DEVICE"),
                                  torch.cuda.is_available())
        self.model = SentenceTransformer(self.model_name, device=self.device)
        self.dimensions = self.model.get_sentence_embedding_dimension()
        self.max_tokens = self.model.max_seq_length
        where = (f"cuda ({torch.cuda.get_device_name(0)})" if self.device == "cuda"
                 else "cpu")
        log.info("encoder: %s dim=%d max_tokens=%d on %s, batches of %d",
                 self.model_name, self.dimensions, self.max_tokens, where,
                 self.batch_size)

    def encode(self, texts: list[WorkText]) -> np.ndarray:
        """Encode works, averaging core and description where both exist.

        Concatenating the two would exceed the model's input window for
        half the works that carry a description -- 19 of 39 in the MARC21
        reference corpus -- silently discarding the tail of the richest
        field available. Encoding separately and averaging keeps all of
        it.

        The result is L2-normalised, so a dot product is cosine
        similarity and the search layer needs no further scaling.
        """
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)

        core = self._encode_batch([t.core for t in texts])

        described = [i for i, t in enumerate(texts) if t.description]
        if described:
            extra = self._encode_batch([texts[i].description for i in described])
            # Mean of the two unit vectors, then renormalise. Averaging
            # first and normalising after keeps the result on the unit
            # sphere; averaging alone would not.
            core[described] = (core[described] + extra) / 2.0
            core = self._normalise(core)

        return core.astype(np.float32)

    def _encode_batch(self, strings: list[str]) -> np.ndarray:
        return self.model.encode(
            strings,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )

    @staticmethod
    def _normalise(vectors: np.ndarray) -> np.ndarray:
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        # A zero vector cannot be normalised; leave it rather than
        # dividing by zero. It can only arise from empty input.
        norms[norms == 0] = 1.0
        return vectors / norms
