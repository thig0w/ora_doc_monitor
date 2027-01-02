"""Embedding cache reuse, checkpointing and resume after interruption."""

import os
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest
import rag_cache
import rag_indexer
from rag_indexer import EMBEDDING_DIM, EMBEDDING_MODEL, open_index
from test_rag_incremental import SOURCES
from test_rag_schema_v2 import _fake_embed_texts

REPO = Path(__file__).resolve().parents[1]


class CountingEmbedder:
    """Deterministic fake embedder that records the texts it receives."""

    def __init__(self):
        self.texts: list[str] = []
        self.calls = 0

    def __call__(self, texts):
        self.calls += 1
        self.texts.extend(texts)
        return _fake_embed_texts(texts)


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    func = tmp_path / "func_docs"
    rms = tmp_path / "rms_docs"
    func.mkdir()
    rms.mkdir()
    _make_pdf_pages(func / "guide_a.pdf", "Inventory transfers move stock", 3)
    _make_pdf_pages(func / "guide_b.pdf", "Allocations distribute merchandise", 3)
    _make_pdf_pages(rms / "guide_c.pdf", "Purchase orders are approved", 3)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rag_indexer, "_read_sources", lambda: ([], SOURCES))
    monkeypatch.setenv("RAG_EXTRACT_WORKERS", "1")
    return tmp_path


@pytest.fixture
def embedder(monkeypatch):
    e = CountingEmbedder()
    monkeypatch.setattr(rag_indexer, "_embed_texts", e)
    return e


@pytest.fixture(autouse=True)
def reset_hook():
    yield
    rag_cache.checkpoint_hook = None


def _db(corpus):
    return corpus / rag_indexer.DB_PATH


def _per_doc_counts(db):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT doc_key, count(*) FROM chunks GROUP BY doc_key ORDER BY doc_key"
    ).fetchall()
    conn.close()
    return dict(rows)


def _chunk_rows(db):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT doc_key, page_number, chunk_index, chunk_text, chunk_hash "
        "FROM chunks ORDER BY doc_key, page_number, chunk_index"
    ).fetchall()
    conn.close()
    return rows


def _assert_no_duplicates(db):
    conn = open_index(db)
    total, distinct = conn.execute(
        "SELECT count(*), count(DISTINCT (doc_key, page_number, chunk_index)) "
        "FROM chunks"
    ).fetchone()
    docs, distinct_docs = conn.execute(
        "SELECT count(*), count(DISTINCT doc_key) FROM documents"
    ).fetchone()
    pages, distinct_pages = conn.execute(
        "SELECT count(*), count(DISTINCT (doc_key, page_number)) FROM document_pages"
    ).fetchone()
    conn.close()
    assert total == distinct
    assert docs == distinct_docs
    assert pages == distinct_pages


def _runs(db):
    conn = open_index(db)
    rows = conn.execute(
        "SELECT mode, status, chunks_embedded, chunks_reused FROM ingestion_runs "
        "ORDER BY started_at, rowid"
    ).fetchall()
    conn.close()
    return rows


def _make_pdf_pages(path: Path, text: str, pages: int) -> None:
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        body = " ".join(
            f"{text} on page {i + 1}, sentence {j} with details." for j in range(25)
        )
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 750), body, fontsize=10)
    doc.save(path)
    doc.close()


# ---------------------------------------------------------------------------
# (a) no-change rerun
# ---------------------------------------------------------------------------


def test_no_change_rerun_embeds_nothing_and_loads_no_model(
    corpus, embedder, monkeypatch
):
    rag_indexer.main([])
    assert embedder.texts
    embedder.texts.clear()
    embedder.calls = 0

    import fastembed

    def no_model(*args, **kwargs):
        raise AssertionError("model must not be loaded")

    monkeypatch.setattr(fastembed, "TextEmbedding", no_model)
    stats = rag_indexer.main([])
    assert embedder.texts == []
    assert embedder.calls == 0
    assert stats.chunks_embedded == 0


# ---------------------------------------------------------------------------
# Cache reuse
# ---------------------------------------------------------------------------


def test_changed_doc_with_repeated_text_embeds_only_new_texts(corpus, embedder):
    rag_indexer.main([])
    db = _db(corpus)
    conn = open_index(db)
    old_texts = {
        r[0]
        for r in conn.execute(
            "SELECT chunk_text FROM chunks WHERE doc_key = 'func_docs/guide_b.pdf'"
        ).fetchall()
    }
    conn.close()
    assert old_texts

    # Same pages plus one new page with new text.
    path = corpus / "func_docs/guide_b.pdf"
    import pymupdf

    doc = pymupdf.open(path)
    page = doc.new_page()
    page.insert_textbox(
        pymupdf.Rect(50, 50, 550, 750),
        "Brand new content about replenishment parameters. " * 6,
        fontsize=11,
    )
    doc.save(path.with_suffix(".tmp.pdf"))
    doc.close()
    path.unlink()
    path.with_suffix(".tmp.pdf").rename(path)

    embedder.texts.clear()
    stats = rag_indexer.main([])
    assert stats.docs_changed == 1
    assert embedder.texts, "new text should be embedded"
    assert not (set(embedder.texts) & old_texts)
    assert all("replenishment" in t for t in embedder.texts)
    assert stats.chunks_embedded == len(embedder.texts)
    assert stats.chunks_reused > 0
    assert _runs(db)[-1][2:] == (stats.chunks_embedded, stats.chunks_reused)


def test_rebuild_after_migration_embeds_nothing(corpus, embedder):
    db = _db(corpus)
    rag_indexer.main([])
    # Recreate the corpus as a v1.4.0 index (index schema v1) by rebuilding, then
    # downgrade.
    conn = open_index(db)
    n_chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    conn.close()
    assert n_chunks > 0

    # Turn the index schema v2 database into the index schema v1 layout.
    import rag_schema

    conn = duckdb_connect(db)
    for t in rag_schema.V2_TABLES:
        if t != "chunks":
            conn.execute(f"DROP TABLE {t}")
    for idx in ("chunks_doc_key_idx", "chunks_chunk_hash_idx", "chunks_doc_pos_uidx"):
        conn.execute(f"DROP INDEX {idx}")
    conn.execute("PRAGMA drop_fts_index('chunks')")
    conn.execute("DROP INDEX chunks_hnsw")
    for col in ("doc_key", "chunk_hash", "token_count"):
        conn.execute(f"ALTER TABLE chunks DROP COLUMN {col}")
    conn.close()

    embedder.texts.clear()
    rag_indexer.main(["--rebuild"])
    assert embedder.texts == []
    conn = open_index(db)
    assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == n_chunks
    run = conn.execute(
        "SELECT mode, chunks_embedded, chunks_reused FROM ingestion_runs "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert run == ("rebuild", 0, n_chunks)


def duckdb_connect(db):
    import duckdb

    conn = duckdb.connect(str(db))
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    conn.execute("LOAD fts")
    return conn


def test_rebuild_with_warm_cache_embeds_nothing(corpus, embedder):
    rag_indexer.main([])
    embedder.texts.clear()
    rag_indexer.main(["--rebuild"])
    assert embedder.texts == []


def test_model_or_dim_change_misses_cache(corpus, embedder, monkeypatch):
    rag_indexer.main([])
    db = _db(corpus)
    embedder.texts.clear()
    rag_indexer.main(["--rebuild"])
    assert embedder.texts == []

    monkeypatch.setattr(rag_indexer, "EMBEDDING_MODEL", "other/model")
    embedder.texts.clear()
    rag_indexer.main(["--rebuild"])
    assert embedder.texts, "a different model must not reuse cached vectors"
    conn = open_index(db)
    models = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT model_name FROM embedding_cache"
        ).fetchall()
    }
    conn.close()
    assert "other/model" in models


def test_dim_change_misses_cache(corpus):
    rag_indexer.main([])
    db = _db(corpus)
    conn = open_index(db)
    hashes = [r[0] for r in conn.execute("SELECT chunk_hash FROM chunks").fetchall()]
    same = rag_cache.lookup_cached(conn, hashes, EMBEDDING_MODEL, EMBEDDING_DIM)
    other = rag_cache.lookup_cached(conn, hashes, EMBEDDING_MODEL, EMBEDDING_DIM // 2)
    conn.close()
    assert len(same) == len(set(hashes))
    assert other == {}


# ---------------------------------------------------------------------------
# (d) interrupt and resume
# ---------------------------------------------------------------------------


def _reference_build(tmp_path, monkeypatch):
    import shutil

    ref = tmp_path / "reference"
    ref.mkdir()
    for folder in ("func_docs", "rms_docs"):
        shutil.copytree(tmp_path / folder, ref / folder)
    cwd = Path.cwd()
    monkeypatch.chdir(ref)
    rag_indexer.main([])
    result = (
        _per_doc_counts(ref / rag_indexer.DB_PATH),
        _chunk_rows(ref / rag_indexer.DB_PATH),
    )
    monkeypatch.chdir(cwd)
    return result


def test_exception_inside_document_write_then_resume(
    corpus, embedder, monkeypatch, tmp_path_factory
):
    rag_indexer.main([])
    for name in ("guide_a.pdf", "guide_b.pdf"):
        _make_pdf_pages(corpus / "func_docs" / name, f"Rewritten {name} content", 3)
    _make_pdf_pages(corpus / "rms_docs/guide_d.pdf", "Newly added document", 3)
    original = rag_indexer._bulk_insert
    state = {"calls": 0}

    def flaky(conn, records, embeddings, transactional=True):
        state["calls"] += 1
        if state["calls"] == 2:
            raise RuntimeError("simulated failure while writing a document")
        return original(conn, records, embeddings, transactional)

    monkeypatch.setattr(rag_indexer, "_bulk_insert", flaky)
    with pytest.raises(RuntimeError, match="simulated failure"):
        rag_indexer.main([])
    monkeypatch.setattr(rag_indexer, "_bulk_insert", original)

    db = _db(corpus)
    committed_rows = _chunk_rows(db)
    rewritten = [
        r for r in committed_rows if "Rewritten" in r[3] or "Newly added" in r[3]
    ]
    assert rewritten, "expected one rewritten document to be committed"
    committed_new_docs = {r[0] for r in rewritten}
    assert len(committed_new_docs) < 3
    embedded_before = len(embedder.texts)
    assert embedded_before > 0

    embedder.texts.clear()
    stats = rag_indexer.main([])
    # Everything was embedded before the failure and checkpointed.
    assert embedder.texts == []
    assert stats.chunks_embedded == 0
    ref_counts, ref_rows = _reference_build(corpus, monkeypatch)
    assert _per_doc_counts(db) == ref_counts
    assert _chunk_rows(db) == ref_rows
    _assert_no_duplicates(db)
    statuses = [r[1] for r in _runs(db)]
    assert statuses[-2:] == ["failed", "success"]


KILL_SCRIPT = """
import os
import sys

sys.path.insert(0, {source!r})
sys.path.insert(0, {tests!r})

import rag_cache
import rag_indexer
from test_rag_schema_v2 import _fake_embed_texts

rag_indexer._embed_texts = lambda texts: _fake_embed_texts(texts)
rag_indexer._read_sources = lambda: ([], [{{"desc": "rms_docs", "doc_id": "rms"}}])

kind_to_kill = sys.argv[1]
limit = int(sys.argv[2])


def hook(kind, count):
    if kind == kind_to_kill and count >= limit:
        os._exit(137)


rag_cache.checkpoint_hook = hook
rag_cache.EMBED_CHECKPOINT_BATCH = 2
rag_indexer.main(sys.argv[3:])
"""


def _kill_run(corpus, kind, limit, *args):
    script = KILL_SCRIPT.format(source=str(REPO / "source"), tests=str(REPO / "tests"))
    env = dict(os.environ, RAG_EXTRACT_WORKERS="1", PYTHONPATH=str(REPO / "source"))
    proc = subprocess.run(
        [sys.executable, "-c", script, kind, str(limit), *args],
        cwd=corpus,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 137, proc.stderr[-2000:]


@pytest.mark.parametrize("kind,limit", [("document", 1), ("batch", 1)])
def test_killed_run_then_resume(corpus, embedder, monkeypatch, kind, limit):
    rag_indexer.main([])
    db = _db(corpus)
    for name in ("guide_a.pdf", "guide_b.pdf"):
        _make_pdf_pages(corpus / "func_docs" / name, f"Rewritten {name} content", 3)
    _make_pdf_pages(corpus / "rms_docs/guide_d.pdf", "Newly added document", 3)
    _kill_run(corpus, kind, limit)
    partial_rows = _chunk_rows(db)
    rewritten = [
        r for r in partial_rows if "Rewritten" in r[3] or "Newly added" in r[3]
    ]
    if kind == "document":
        assert len({r[0] for r in rewritten}) == 1
    else:
        assert rewritten == []

    stats = rag_indexer.main([])
    ref_counts, ref_rows = _reference_build(corpus, monkeypatch)
    assert _per_doc_counts(db) == ref_counts
    assert _chunk_rows(db) == ref_rows
    _assert_no_duplicates(db)
    runs = _runs(db)
    assert [r[1] for r in runs][-2:] == ["interrupted", "success"]
    # Cached vectors from the killed run are reused.
    assert stats.chunks_reused > 0
    assert stats.chunks_embedded + stats.chunks_reused == stats.chunks_written


def test_killed_rebuild_then_rebuild_reuses_checkpointed_batches(
    corpus, embedder, monkeypatch
):
    monkeypatch.setattr(rag_cache, "EMBED_CHECKPOINT_BATCH", 2)
    _kill_run(corpus, "batch", 1, "--rebuild")
    building = corpus / rag_indexer.DB_BUILDING_PATH
    assert building.exists()
    assert not _db(corpus).exists()

    embedder.texts.clear()
    rag_indexer.main(["--rebuild"])
    db = _db(corpus)
    ref_counts, ref_rows = _reference_build(corpus, monkeypatch)
    assert _chunk_rows(db) == ref_rows
    total = sum(ref_counts.values())
    conn = open_index(db)
    run = conn.execute(
        "SELECT chunks_embedded, chunks_reused FROM ingestion_runs "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert run[0] + run[1] == total
    assert run[1] >= 2  # one checkpointed batch of 2
    assert run[0] == total - run[1]
