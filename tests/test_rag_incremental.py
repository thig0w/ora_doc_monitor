"""Incremental indexing: detection, upsert of changed docs, delete of removed."""

import shutil
from pathlib import Path

import pytest
import rag_indexer
from rag_indexer import open_index
from rag_schema import get_schema_version
from test_rag_schema_v2 import _build_v1_db, _fake_embed_texts, _make_pdf


def _write_pdf(path: Path, text: str) -> None:
    _make_pdf(path, text)


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    func = tmp_path / "func_docs"
    rms = tmp_path / "rms_docs"
    func.mkdir()
    rms.mkdir()
    _write_pdf(func / "guide_a.pdf", "Inventory transfers move stock. " * 8)
    _write_pdf(func / "guide_b.pdf", "Allocations distribute merchandise. " * 8)
    _write_pdf(rms / "guide_c.pdf", "Purchase orders are approved by buyers. " * 8)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rag_indexer, "_embed_texts", _fake_embed_texts)
    monkeypatch.setenv("RAG_EXTRACT_WORKERS", "1")
    return tmp_path


SOURCES = [{"desc": "rms_docs", "doc_id": "rms"}]


class ExtractSpy:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, args):
        self.calls.append(args[4])
        return _ORIGINAL_EXTRACT(args)


_ORIGINAL_EXTRACT = rag_indexer._extract_job


@pytest.fixture
def spy(monkeypatch):
    s = ExtractSpy()
    monkeypatch.setattr(rag_indexer, "_extract_job", s)
    return s


@pytest.fixture(autouse=True)
def sources(monkeypatch):
    monkeypatch.setattr(rag_indexer, "_read_sources", lambda: ([], SOURCES))


def _chunks(db: Path):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT id, doc_key, page_number, chunk_index, chunk_text FROM chunks "
        "ORDER BY id"
    ).fetchall()
    conn.close()
    return rows


def _docs(db: Path):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT doc_key, status, file_hash FROM documents ORDER BY doc_key"
    ).fetchall()
    conn.close()
    return rows


def _pages(db: Path):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT doc_key, page_number FROM document_pages ORDER BY doc_key, page_number"
    ).fetchall()
    conn.close()
    return rows


def _last_run(db: Path):
    conn = open_index(db)
    row = conn.execute(
        "SELECT mode, status, docs_added, docs_changed, docs_removed, "
        "docs_unchanged, chunks_written, chunks_embedded FROM ingestion_runs "
        "ORDER BY started_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    conn.close()
    return row


def test_first_default_run_builds_new_index(corpus):
    rag_indexer.main([])
    db = corpus / rag_indexer.DB_PATH
    assert db.exists()
    assert not (corpus / rag_indexer.DB_BUILDING_PATH).exists()
    conn = open_index(db)
    assert get_schema_version(conn) == 2
    conn.close()
    assert [d[0] for d in _docs(db)] == [
        "func_docs/guide_a.pdf",
        "func_docs/guide_b.pdf",
        "rms_docs/guide_c.pdf",
    ]


def test_no_change_rerun_extracts_nothing(corpus, spy, monkeypatch):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    before = _chunks(db)
    spy.calls.clear()

    def boom(texts):
        raise AssertionError("no-change run must not embed")

    monkeypatch.setattr(rag_indexer, "_embed_texts", boom)
    stats = rag_indexer.main([])

    assert spy.calls == []
    assert stats.docs_unchanged == 3
    assert stats.docs_added == stats.docs_changed == stats.docs_removed == 0
    assert stats.chunks_embedded == 0
    assert _chunks(db) == before
    assert _last_run(db) == ("incremental", "success", 0, 0, 0, 3, 0, 0)
    assert not (corpus / rag_indexer.DB_BUILDING_PATH).exists()


def test_changed_pdf_reprocesses_only_that_doc(corpus, spy):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    before = _chunks(db)
    _write_pdf(
        corpus / "func_docs/guide_b.pdf",
        "Allocations now follow a completely different approval workflow. " * 8,
    )
    spy.calls.clear()

    stats = rag_indexer.main([])

    assert spy.calls == ["func_docs/guide_b.pdf"]
    assert stats.docs_changed == 1
    assert stats.docs_unchanged == 2
    after = _chunks(db)
    untouched_before = [r for r in before if r[1] != "func_docs/guide_b.pdf"]
    untouched_after = [r for r in after if r[1] != "func_docs/guide_b.pdf"]
    assert untouched_after == untouched_before
    changed_text = " ".join(r[4] for r in after if r[1] == "func_docs/guide_b.pdf")
    assert "different approval workflow" in changed_text
    assert "Allocations distribute" not in changed_text
    # No duplicate chunk positions.
    positions = [(r[1], r[2], r[3]) for r in after]
    assert len(positions) == len(set(positions))
    assert _last_run(db)[:6] == ("incremental", "success", 0, 1, 0, 2)


def test_removed_pdf_deletes_its_rows(corpus, spy):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    before = _chunks(db)
    (corpus / "func_docs/guide_a.pdf").unlink()
    spy.calls.clear()

    stats = rag_indexer.main([])

    assert spy.calls == []
    assert stats.docs_removed == 1
    after = _chunks(db)
    assert all(r[1] != "func_docs/guide_a.pdf" for r in after)
    assert after == [r for r in before if r[1] != "func_docs/guide_a.pdf"]
    assert "func_docs/guide_a.pdf" not in [d[0] for d in _docs(db)]
    assert "func_docs/guide_a.pdf" not in [p[0] for p in _pages(db)]
    assert _last_run(db)[:6] == ("incremental", "success", 0, 0, 1, 2)


def test_new_pdf_is_added(corpus, spy):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    before = _chunks(db)
    _write_pdf(corpus / "rms_docs/guide_d.pdf", "Shipments leave the warehouse. " * 8)
    spy.calls.clear()

    stats = rag_indexer.main([])

    assert spy.calls == ["rms_docs/guide_d.pdf"]
    assert stats.docs_added == 1
    after = _chunks(db)
    assert [r for r in after if r[1] != "rms_docs/guide_d.pdf"] == before
    assert any(r[1] == "rms_docs/guide_d.pdf" for r in after)


def test_missing_folder_deletes_nothing(corpus, spy):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    before = _chunks(db)
    docs_before = _docs(db)
    shutil.rmtree(corpus / "rms_docs")

    stats = rag_indexer.main([])

    assert stats.docs_removed == 0
    assert _chunks(db) == before
    assert _docs(db) == docs_before


def test_removed_duplicate_source_promotes_remaining_copy(corpus, spy):
    shutil.copy(corpus / "func_docs/guide_a.pdf", corpus / "func_docs/guide_a_copy.pdf")
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    statuses = {d[0]: d[1] for d in _docs(db)}
    assert statuses["func_docs/guide_a_copy.pdf"] == "duplicate"
    (corpus / "func_docs/guide_a.pdf").unlink()
    spy.calls.clear()

    rag_indexer.main([])

    assert spy.calls == ["func_docs/guide_a_copy.pdf"]
    statuses = {d[0]: d[1] for d in _docs(db)}
    assert statuses["func_docs/guide_a_copy.pdf"] == "indexed"
    assert "func_docs/guide_a.pdf" not in statuses
    assert any(r[1] == "func_docs/guide_a_copy.pdf" for r in _chunks(db))


def test_default_run_migrates_index_schema_v1_first(corpus, spy, monkeypatch):
    db = corpus / rag_indexer.DB_PATH
    _build_v1_db(db, {"func_docs/guide_a.pdf": 3})
    # Replace placeholder PDFs with the corpus files already on disk.
    spy.calls.clear()

    stats = rag_indexer.main([])

    assert stats.migrated_from_v1
    conn = open_index(db)
    assert get_schema_version(conn) == 2
    modes = [
        r[0]
        for r in conn.execute(
            "SELECT mode FROM ingestion_runs ORDER BY started_at"
        ).fetchall()
    ]
    conn.close()
    assert "migrate" in modes
    docs = {d[0] for d in _docs(db)}
    assert {
        "func_docs/guide_a.pdf",
        "func_docs/guide_b.pdf",
        "rms_docs/guide_c.pdf",
    } <= docs


def test_rebuild_flag_rebuilds_everything(corpus, spy):
    rag_indexer.index_docs([], SOURCES)
    spy.calls.clear()
    rag_indexer.main(["--rebuild"])
    assert sorted(spy.calls) == [
        "func_docs/guide_a.pdf",
        "func_docs/guide_b.pdf",
        "rms_docs/guide_c.pdf",
    ]


def test_search_indexes_consistent_after_change(corpus):
    rag_indexer.index_docs([], SOURCES)
    db = corpus / rag_indexer.DB_PATH
    (corpus / "func_docs/guide_a.pdf").unlink()
    _write_pdf(
        corpus / "rms_docs/guide_c.pdf", "Zebra crossings are painted white. " * 8
    )
    rag_indexer.main([])
    conn = open_index(db)
    indexes = {
        r[0] for r in conn.execute("SELECT index_name FROM duckdb_indexes()").fetchall()
    }
    assert "chunks_hnsw" in indexes
    n = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    fts = conn.execute(
        "SELECT count(*) FROM (SELECT fts_main_chunks.match_bm25(id, 'zebra') s "
        "FROM chunks) WHERE s IS NOT NULL"
    ).fetchone()[0]
    assert fts > 0
    stale = conn.execute(
        "SELECT count(*) FROM (SELECT fts_main_chunks.match_bm25(id, 'transfers') s "
        "FROM chunks) WHERE s IS NOT NULL"
    ).fetchone()[0]
    assert stale == 0
    assert n > 0
    dirty = conn.execute(
        "SELECT value FROM index_meta WHERE key = 'indexes_dirty'"
    ).fetchone()[0]
    assert dirty == "false"
    conn.close()
