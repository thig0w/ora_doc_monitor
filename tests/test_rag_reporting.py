"""Reporting: first-build stats, end-of-run summaries and index status."""

import tomllib
from pathlib import Path

import pytest
import rag_indexer
import rag_status
from rag_indexer import open_index
from test_rag_schema_v2 import _build_v1_db, _fake_embed_texts, _make_pdf

SOURCES = [{"desc": "rms_docs", "doc_id": "rms"}]


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    (tmp_path / "func_docs").mkdir()
    (tmp_path / "rms_docs").mkdir()
    _make_pdf(tmp_path / "func_docs" / "a.pdf", "Inventory transfers move stock. " * 8)
    _make_pdf(
        tmp_path / "func_docs" / "b.pdf", "Allocations distribute merchandise. " * 8
    )
    _make_pdf(
        tmp_path / "rms_docs" / "c.pdf", "Purchase orders are approved by buyers. " * 8
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rag_indexer, "_embed_texts", _fake_embed_texts)
    monkeypatch.setattr(rag_indexer, "_read_sources", lambda: ([], SOURCES))
    monkeypatch.setenv("RAG_EXTRACT_WORKERS", "1")
    monkeypatch.delenv("RAG_HASH_PRECHECK", raising=False)
    return tmp_path


def _last_run():
    conn = open_index(rag_indexer.DB_PATH)
    try:
        return conn.execute(
            """
            SELECT docs_seen, docs_added, docs_changed, docs_removed,
                   docs_unchanged, docs_skipped, chunks_written,
                   chunks_embedded, chunks_reused
            FROM ingestion_runs
            ORDER BY started_at DESC, rowid DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()


def test_first_default_run_returns_build_stats(corpus, capsys):
    stats = rag_indexer.main([])

    assert stats.docs_seen == 3
    assert stats.docs_added == 3
    assert stats.docs_changed == stats.docs_removed == stats.docs_unchanged == 0
    assert stats.chunks_written == 3
    assert stats.chunks_embedded == 3
    assert stats.chunks_reused == 0
    assert stats.extracted_docs == [
        "func_docs/a.pdf",
        "func_docs/b.pdf",
        "rms_docs/c.pdf",
    ]
    assert {"inventory", "extract", "embed", "insert", "total"} <= stats.stages.keys()
    assert _last_run() == (3, 3, 0, 0, 0, 0, 3, 3, 0)

    out = capsys.readouterr().out
    assert "RAG indexing summary (initial build)" in out
    log = (corpus / rag_indexer.TIMING_LOG_PATH).read_text()
    assert "docs: seen=3 added=3 changed=0 removed=0 unchanged=0 skipped=0" in log
    assert "chunks: written=3 embedded=3 reused=0 deleted=0" in log
    assert "timing stage=total" in log


def test_first_build_from_interrupted_rebuild_reports_reused_chunks(corpus):
    # An interrupted rebuild leaves only the building database behind.
    rag_indexer.main([])
    Path(rag_indexer.DB_PATH).rename(rag_indexer.DB_BUILDING_PATH)

    stats = rag_indexer.main([])

    assert stats.docs_added == 3
    assert stats.chunks_embedded == 0
    assert stats.chunks_reused == 3


def test_rebuild_summary_compares_with_previous_index(corpus):
    rag_indexer.main([])
    _make_pdf(
        corpus / "func_docs" / "a.pdf", "Completely rewritten inventory guidance. " * 8
    )
    (corpus / "func_docs" / "b.pdf").unlink()
    _make_pdf(
        corpus / "rms_docs" / "d.pdf", "New transfers documentation for stores. " * 8
    )

    stats = rag_indexer.index_docs([], SOURCES)

    assert (
        stats.docs_added,
        stats.docs_changed,
        stats.docs_removed,
        stats.docs_unchanged,
    ) == (1, 1, 1, 1)
    assert (stats.chunks_embedded, stats.chunks_reused) == (2, 1)
    assert stats.chunks_deleted == 2
    assert _last_run() == (3, 1, 1, 1, 1, 0, 3, 2, 1)
    summary = (corpus / rag_indexer.TIMING_SUMMARY_PATH).read_text()
    assert "RAG indexing summary (rebuild)" in summary
    assert "docs: seen=3 added=1 changed=1 removed=1 unchanged=1 skipped=0" in summary
    assert "chunks: written=3 embedded=2 reused=1 deleted=2" in summary
    assert "Per-stage timings" in summary


def test_incremental_summary_logs_counts_and_timings(corpus, capsys):
    rag_indexer.main([])
    capsys.readouterr()
    (corpus / "func_docs" / "b.pdf").unlink()

    rag_indexer.main([])

    for text in (
        capsys.readouterr().out,
        (corpus / rag_indexer.TIMING_LOG_PATH).read_text(),
    ):
        assert "RAG indexing summary (incremental)" in text
        assert "docs: seen=2 added=0 changed=0 removed=1 unchanged=2" in text
        assert "chunks: written=0 embedded=0 reused=0 deleted=1" in text
        assert "stage timings (seconds):" in text
        assert "inventory" in text
        assert "total" in text


def test_index_status_is_read_only(corpus, capsys):
    rag_indexer.main([])
    rag_indexer.main([])
    db = corpus / rag_indexer.DB_PATH
    before = db.read_bytes()
    capsys.readouterr()

    rag_status.main(["--limit", "1"])

    out = capsys.readouterr().out
    assert "documents=3 chunks=3" in out
    assert "incremental" in out
    assert "rebuild" not in out
    assert db.read_bytes() == before

    rag_status.main([])
    out = capsys.readouterr().out
    assert out.index("incremental") < out.index("rebuild")


def test_index_status_missing_and_index_schema_v1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="Index not found"):
        rag_status.main([])
    assert not (tmp_path / "rag_index.duckdb").exists()

    _build_v1_db(tmp_path / "rag_index.duckdb", {"func_docs/a.pdf": 1})
    with pytest.raises(SystemExit, match="poe migrate"):
        rag_status.main([])


def test_rag_remains_optional_extra():
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text())
    deps = config["project"]["dependencies"]
    assert not any(d.startswith("duckdb") for d in deps)
    assert any(
        d.startswith("duckdb")
        for d in config["project"]["optional-dependencies"]["rag"]
    )
    tasks = config["tool"]["poe"]["tasks"]
    assert "--extra" not in str(tasks["sync"])
    for name in ("index", "migrate", "index-status"):
        assert "--extra rag" in tasks[name]["cmd"]


def test_poe_rag_tasks_and_documentation():
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text())
    poe = config["tool"]["poe"]
    assert poe["env"]["PYTHONPATH"] == "source"
    tasks = poe["tasks"]
    assert tasks["index"]["cmd"] == "uv run --extra rag python -m source.rag_indexer"
    assert (
        tasks["migrate"]["cmd"]
        == "uv run --extra rag python -m source.rag_indexer --migrate"
    )
    assert (
        tasks["index-status"]["cmd"] == "uv run --extra rag python -m source.rag_status"
    )
    for name in ("README.md", "CLAUDE.md"):
        text = (root / name).read_text()
        assert "python -m source" not in text, name
        for command in ("poe index", "poe index --rebuild", "poe migrate"):
            assert command in text, (name, command)
