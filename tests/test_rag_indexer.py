import hashlib
import shutil
from pathlib import Path

import duckdb
import pymupdf
import pytest
import rag_indexer
from rag_indexer import (
    EMBEDDING_DIM,
    FileTiming,
    RunTimings,
    _file_md5,
    _finalize_index,
    _is_data_model,
    _setup_db,
    open_index,
    search,
)


def _make_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 750), text, fontsize=11)
    doc.save(path)
    doc.close()


class FakeVector(list):
    def tolist(self):
        return list(self)


def _fake_embed_texts(texts):
    import numpy as np

    out = []
    for text in texts:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        out.append(
            [((digest[i % len(digest)] + i) % 97) / 97.0 for i in range(EMBEDDING_DIM)]
        )
    return np.asarray(out, dtype="float32")


class FakeModel:
    """Deterministic stand-in for the embedding model."""

    def __init__(self, model_name: str | None = None):
        self.model_name = model_name

    def embed(self, texts):
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            vec = [
                ((digest[i % len(digest)] + i) % 97) / 97.0
                for i in range(EMBEDDING_DIM)
            ]
            yield FakeVector(vec)


# ---------------------------------------------------------------------------
# Data model filter and MD5
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename",
    [
        "alloc-DM-tables.pdf",
        "rds-datamodel.pdf",
        "ce-DD-fields.pdf",
        "merch_dasdoc_dm.pdf",
        "merch_dmdoc.pdf",
        "pricing_dm_26.pdf",
        "RSCH_Data_Model.pdf",
        "rds_data_model.pdf",
        "siocs-das-dm.pdf",
        "siocs-rds-dm.pdf",
    ],
)
def test_is_data_model_matches_patterns(filename):
    assert _is_data_model(filename)


@pytest.mark.parametrize(
    "filename",
    ["merch_user_guide.pdf", "MFCS_Document_Closure_26.2.301.pdf", "admin.pdf"],
)
def test_is_data_model_keeps_regular_docs(filename):
    assert not _is_data_model(filename)


def test_file_md5_matches_hashlib(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(b"x" * 200_000)
    assert _file_md5(p) == hashlib.md5(b"x" * 200_000).hexdigest()


# ---------------------------------------------------------------------------
# HNSW on a file-backed database (DuckDB 2.0.1)
# ---------------------------------------------------------------------------


def _vector(i: int) -> list[float]:
    return [((i * 7 + j * 3) % 11) / 11.0 for j in range(EMBEDDING_DIM)]


def _fill(conn: duckdb.DuckDBPyConnection, n: int = 50) -> None:
    conn.executemany(
        """
        INSERT INTO chunks (
            source_path, source_desc, source_type, doc_id,
            filename, page_number, chunk_index, chunk_text, embedding
        ) VALUES (?, 'src', 'noauth', 'doc', ?, 1, ?, ?, ?)
        """,
        [(f"f{i}.pdf", f"f{i}.pdf", i, f"chunk {i}", _vector(i)) for i in range(n)],
    )


def test_duckdb_version_is_pinned():
    assert duckdb.__version__ == "2.0.1"


def test_hnsw_on_file_db_fails_without_persistence_flag(tmp_path):
    conn = duckdb.connect(str(tmp_path / "nofalg.duckdb"))
    conn.execute("INSTALL vss")
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = false")
    _setup_table_only(conn)
    _fill(conn)
    with pytest.raises(duckdb.Error, match="hnsw_enable_experimental_persistence"):
        conn.execute("CREATE INDEX idx ON chunks USING HNSW (embedding)")
    conn.close()


def _setup_table_only(conn):
    conn.execute(
        f"""
        CREATE TABLE chunks (
            id INTEGER, source_path VARCHAR NOT NULL, source_desc VARCHAR NOT NULL,
            source_type VARCHAR NOT NULL, doc_id VARCHAR NOT NULL,
            filename VARCHAR NOT NULL, page_number INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL, chunk_text VARCHAR NOT NULL,
            embedding FLOAT[{EMBEDDING_DIM}] NOT NULL
        )
        """
    )


def test_hnsw_created_on_file_db_and_top10_after_reopen(tmp_path):
    db = tmp_path / "rag_index.duckdb"
    conn = duckdb.connect(str(db))
    _setup_db(conn)
    _fill(conn)
    _finalize_index(conn)
    conn.close()

    conn = open_index(db)
    indexes = [
        r[0] for r in conn.execute("SELECT index_name FROM duckdb_indexes()").fetchall()
    ]
    assert "chunks_hnsw" in indexes
    rows = search(conn, _vector(5), k=10)
    assert len(rows) == 10
    assert rows[0][0] == "f5.pdf"
    plan = conn.execute(
        f"EXPLAIN SELECT id FROM chunks ORDER BY "
        f"array_cosine_distance(embedding, "
        f"{_vector(5)}::FLOAT[{EMBEDDING_DIM}]) LIMIT 10"
    ).fetchall()[0][1]
    assert "HNSW" in plan.upper()
    conn.close()


# ---------------------------------------------------------------------------
# End-to-end indexing with filtering, dedup and timing logs
# ---------------------------------------------------------------------------


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    func = tmp_path / "func_docs"
    func.mkdir()
    body = "Inventory transfers move stock between locations. " * 6
    _make_pdf(func / "guide_a.pdf", body)
    shutil.copy(func / "guide_a.pdf", func / "guide_a_copy.pdf")  # duplicate content
    _make_pdf(func / "merch_dmdoc.pdf", "Data model table definitions. " * 6)
    _make_pdf(
        func / "guide_b.pdf", "Allocations distribute merchandise to stores. " * 6
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rag_indexer, "_embed_texts", _fake_embed_texts)
    return tmp_path


def test_index_docs_skips_data_models_and_duplicates(corpus):
    rag_indexer.index_docs([], [])

    db = corpus / rag_indexer.DB_PATH
    assert db.exists()
    assert not (corpus / rag_indexer.DB_BUILDING_PATH).exists()

    conn = open_index(db)
    files = sorted(
        r[0] for r in conn.execute("SELECT DISTINCT filename FROM chunks").fetchall()
    )
    conn.close()
    assert files == ["guide_a.pdf", "guide_b.pdf"]


def test_index_docs_writes_timing_logs(corpus):
    rag_indexer.index_docs([], [])

    per_file = (corpus / rag_indexer.TIMING_LOG_PATH).read_text(encoding="utf-8")
    for name in ["guide_a.pdf", "guide_a_copy.pdf", "merch_dmdoc.pdf", "guide_b.pdf"]:
        assert f"func_docs/{name}" in per_file
    assert "status=skipped_duplicate" in per_file
    assert "status=skipped_data_model" in per_file
    assert "extract=" in per_file and "embed=" in per_file and "insert=" in per_file

    summary = (corpus / rag_indexer.TIMING_SUMMARY_PATH).read_text(encoding="utf-8")
    for stage in [
        "setup",
        "model_load",
        "hash",
        "extract",
        "embed",
        "insert",
        "hnsw",
        "total",
    ]:
        assert stage in summary
    assert "skipped_data_model=1" in summary
    assert "skipped_duplicate=1" in summary
    assert "indexed=2" in summary


def test_timing_summary_totals():
    timings = RunTimings()
    timings.files.append(FileTiming("f", "a.pdf", "indexed", seconds_extract=1.5))
    timings.files.append(FileTiming("f", "b.pdf", "indexed", seconds_extract=2.0))
    assert timings.stage_total("seconds_extract") == pytest.approx(3.5)
    assert timings.count("indexed") == 2
