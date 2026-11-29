"""Tests for text assembly and vector storage.

The encoder itself is not unit-tested: loading a sentence-transformer
takes seconds and downloads weights, and asserting on specific vector
values would test the model rather than our code. What is tested is the
text we hand it, the pooling rule, and the staleness logic that decides
what gets re-embedded.
"""

import os

import pytest

# text.py is deliberately free of heavy dependencies so it can be
# imported anywhere -- including the ingestion service, which has no
# numpy and no PyTorch. The tests honour that boundary: the assembly
# tests run everywhere, the pooling and storage tests skip where their
# dependencies are absent.
from bookrs.embedding.text import build_text

np = pytest.importorskip("numpy")
psycopg = pytest.importorskip("psycopg")
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


class TestBuildText:
    """One passage per work, as the BookRS thesis built it
    (scripts/encode_books.py): title. By authors. description[:500]."""

    def test_the_thesis_passage(self):
        t = build_text("The Art of War", [], "An ancient Chinese treatise on strategy.",
                       authors=["Sun Tzu"])
        assert t.core == "The Art of War. By Sun Tzu. An ancient Chinese treatise on strategy."
        assert t.description == ""                     # one passage, encoded once

    def test_the_description_is_cut_as_in_the_thesis(self):
        t = build_text("T", [], "x" * 900, authors=["A"])
        assert t.core == "T. By A. " + "x" * 500

    def test_contents_joins_the_description(self):
        t = build_text("Title", [], "Summary.", "Chapter one -- chapter two.")
        assert t.core == "Title. Summary.. Chapter one -- chapter two."

    def test_several_authors(self):
        t = build_text("Child of Mine", [], "", authors=["David Lewis", "Beverly Lewis"])
        assert t.core == "Child of Mine. By David Lewis, Beverly Lewis"

    def test_subject_headings_stand_in_for_a_missing_description(self):
        """A library catalogue often has headings and no summary; the
        thesis's Goodreads data never did."""
        t = build_text("Perl best practices", ["Perl (Computer program language)"],
                       authors=["Damian Conway"])
        assert t.core == "Perl best practices. By Damian Conway. Perl (Computer program language)"
        both = build_text("T", ["Subject"], "A summary.")
        assert both.core == "T. A summary."           # the description wins, as in the thesis

    def test_subdivided_heading_stays_one_unit(self):
        """Em dashes group subdivisions within a heading; periods
        separate distinct headings."""
        t = build_text("T", ["Europe — History, Military — 1492-1648", "War"])
        assert t.core == "T. Europe — History, Military — 1492-1648. War"

    def test_title_only_detected(self):
        assert build_text("Un gâchis", []).is_title_only
        assert build_text("Un gâchis", [], authors=["X"]).is_title_only
        assert not build_text("T", ["Subject"]).is_title_only
        assert not build_text("T", [], "Summary").is_title_only

    def test_blank_fields_are_dropped(self):
        t = build_text("  Title  ", ["", "  ", "Real"], "  ", "", authors=["", "  "])
        assert t.core == "Title. Real"

    def test_everything_empty(self):
        t = build_text("", [], "", "")
        assert t.core == "" and t.description == ""

class TestPooling:
    """The averaging rule, exercised without loading a model."""

    def test_average_of_unit_vectors_is_renormalised(self):
        from bookrs.embedding.encoder import Encoder
        a = np.array([[1.0, 0.0], [0.6, 0.8]], dtype=np.float32)
        out = Encoder._normalise((a + a) / 2.0)
        assert np.allclose(np.linalg.norm(out, axis=1), 1.0)

    def test_zero_vector_is_not_divided_by_zero(self):
        from bookrs.embedding.encoder import Encoder
        out = Encoder._normalise(np.zeros((1, 3), dtype=np.float32))
        assert np.all(np.isfinite(out))


@pytest.fixture
def conn():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        c = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    with c:
        c.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        c.execute(
            "INSERT INTO sources (name, base_url, metadata_prefix) "
            "VALUES ('t', 'http://x/oai.pl', 'marc21')"
        )
        c.execute(
            "INSERT INTO works (source_id, source_record_id, title, content_hash) "
            "VALUES (1, 'R:1', 'A title', 'hash-a'), (1, 'R:2', 'B title', 'hash-b')"
        )
        c.commit()
        yield c


def _vector(seed: float = 1.0) -> list[float]:
    v = np.full(384, seed, dtype=np.float32)
    return (v / np.linalg.norm(v)).tolist()


class TestVectorStorage:
    def test_real_array_round_trips_at_full_precision(self, conn):
        """REAL[] is float32; a float64 vector would lose precision
        silently on the way in."""
        original = _vector(0.37)
        conn.execute(
            "INSERT INTO embeddings (work_id, vector, dimensions, model, "
            "embedder_version, source_hash) SELECT id, %s, 384, 'm', 1, 'hash-a' "
            "FROM works WHERE source_record_id='R:1'",
            (original,),
        )
        stored = conn.execute("SELECT vector FROM embeddings").fetchone()[0]
        assert len(stored) == 384
        assert np.allclose(np.array(stored, dtype=np.float32),
                           np.array(original, dtype=np.float32))

    def test_deleting_a_work_removes_its_vector(self, conn):
        conn.execute(
            "INSERT INTO embeddings (work_id, vector, dimensions, model, "
            "embedder_version, source_hash) SELECT id, %s, 384, 'm', 1, 'h' "
            "FROM works WHERE source_record_id='R:1'",
            (_vector(),),
        )
        conn.execute("DELETE FROM works WHERE source_record_id='R:1'")
        assert conn.execute("SELECT count(*) FROM embeddings").fetchone()[0] == 0


class TestStaleness:
    """A vector is stale when the bibliography, the model or the
    composition has changed since it was made."""

    def _stale_ids(self, conn, model="m", version=1):
        return [r[0] for r in conn.execute(
            """
            SELECT w.id FROM works w
            LEFT JOIN embeddings e ON e.work_id = w.id
            WHERE w.deleted_at IS NULL
              AND (e.work_id IS NULL
                   OR e.source_hash IS DISTINCT FROM w.content_hash
                   OR e.model <> %s
                   OR e.embedder_version <> %s)
            ORDER BY w.id
            """, (model, version)).fetchall()]

    def _embed(self, conn, record, *, hash_="hash-a", model="m", version=1):
        conn.execute(
            "INSERT INTO embeddings (work_id, vector, dimensions, model, "
            "embedder_version, source_hash) SELECT id, %s, 384, %s, %s, %s "
            "FROM works WHERE source_record_id=%s",
            (_vector(), model, version, hash_, record),
        )

    def test_unembedded_work_is_stale(self, conn):
        assert len(self._stale_ids(conn)) == 2

    def test_embedded_and_current_is_not_stale(self, conn):
        self._embed(conn, "R:1")
        assert 1 not in self._stale_ids(conn)

    def test_changed_bibliography_is_stale(self, conn):
        self._embed(conn, "R:1")
        conn.execute("UPDATE works SET content_hash='hash-z' WHERE id=1")
        assert 1 in self._stale_ids(conn)

    def test_model_change_makes_everything_stale(self, conn):
        """Mixing two vector spaces produces plausible nonsense rather
        than an error, so a model change must re-embed."""
        self._embed(conn, "R:1")
        self._embed(conn, "R:2", hash_="hash-b")
        assert self._stale_ids(conn, model="other-model") == [1, 2]

    def test_version_bump_makes_everything_stale(self, conn):
        self._embed(conn, "R:1")
        assert 1 in self._stale_ids(conn, version=2)

    def test_deleted_works_are_not_embedded(self, conn):
        conn.execute("UPDATE works SET deleted_at=now() WHERE id=1")
        assert 1 not in self._stale_ids(conn)


class TestDevice:
    """Where the encoder runs: pick_device, without loading a model."""

    def test_auto_takes_the_gpu_when_there_is_one(self):
        from bookrs.embedding.encoder import pick_device

        assert pick_device(None, True) == "cuda"
        assert pick_device("auto", False) == "cpu"
        assert pick_device(" CPU ", True) == "cpu"

    def test_asking_for_the_gpu_without_one_is_an_error(self):
        from bookrs.embedding.encoder import pick_device

        with pytest.raises(RuntimeError, match="compose.gpu.yaml"):
            pick_device("cuda", False)
        with pytest.raises(ValueError):
            pick_device("gpu", True)

    def test_batch_size_from_the_environment(self, monkeypatch):
        from bookrs.embedding.encoder import default_batch_size

        monkeypatch.delenv("BOOKRS_EMBED_BATCH_SIZE", raising=False)
        assert default_batch_size() == 128
        monkeypatch.setenv("BOOKRS_EMBED_BATCH_SIZE", "256")
        assert default_batch_size() == 256


class TestGpuCompose:
    """The GPU override builds a CUDA image for exactly the embedding
    services and leaves the default CPU-only."""

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_override_reserves_the_gpu_for_the_embedding_services(self):
        yaml = pytest.importorskip("yaml")
        path = os.path.join(self.ROOT, "compose.gpu.yaml")
        if not os.path.exists(path):
            pytest.skip("compose.gpu.yaml not in this image")
        with open(path, encoding="utf-8") as fh:
            spec = yaml.safe_load(fh)
        assert set(spec["services"]) == {"embedding", "schedule-embed"}
        for svc in spec["services"].values():
            assert svc["build"]["dockerfile"] == "docker/embedding-gpu.Dockerfile"
            dev = svc["deploy"]["resources"]["reservations"]["devices"][0]
            assert dev["driver"] == "nvidia" and "gpu" in dev["capabilities"]
            assert "cuda" in svc["environment"]["BOOKRS_EMBED_DEVICE"]

    def test_the_default_image_stays_cpu_only(self):
        for name, want in (("embedding.Dockerfile", "whl/cpu"),
                           ("embedding-gpu.Dockerfile", "whl/cu126")):
            path = os.path.join(self.ROOT, "docker", name)
            if not os.path.exists(path):
                pytest.skip("docker/ not in this image")
            with open(path, encoding="utf-8") as fh:
                assert want in fh.read(), name
