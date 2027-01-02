"""Index schema v2 and in-place migration from the v1.4.0 index (index schema v1)."""

import hashlib
import shutil
from pathlib import Path

import duckdb
import pymupdf
import pytest
import rag_indexer
import rag_schema
from rag_indexer import EMBEDDING_DIM, EMBEDDING_MODEL, open_index, search
from rag_schema import (
    SCHEMA_VERSION,
    NewerSchemaError,
    get_meta,
    get_schema_version,
    migrate_index_file,
)

V2_TABLES = {
    "chunks",
    "documents",
    "document_pages",
    "embedding_cache",
    "ingestion_runs",
    "index_meta",
}


def _make_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 750), text, fontsize=11)
    doc.save(path)
    doc.close()


def _fake_embed_texts(texts):
    import numpy as np

    out = []
    for text in texts:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        out.append(
            [((digest[i % len(digest)] + i) % 97) / 97.0 for i in range(EMBEDDING_DIM)]
        )
    return np.asarray(out, dtype="float32")


def _vector(i: int) -> list[float]:
    return [((i * 7 + j * 3) % 11) / 11.0 for j in range(EMBEDDING_DIM)]


def _tables(conn) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
    }


def _build_v1_db(path: Path, docs: dict[str, int], base_dir: Path | None = None):
    """Create a database with the app v1.4.0 layout (index schema v1), HNSW and FTS
    included.

    docs maps a relative source_path to its number of chunks. When base_dir is
    given, a PDF is written for each document.
    """
    conn = duckdb.connect(str(path))
    conn.execute("INSTALL vss")
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    conn.execute("CREATE SEQUENCE chunk_id_seq START 1")
    conn.execute(
        f"""
        CREATE TABLE chunks (
            id           INTEGER    DEFAULT nextval('chunk_id_seq'),
            source_path  VARCHAR    NOT NULL,
            source_desc  VARCHAR    NOT NULL,
            source_type  VARCHAR    NOT NULL,
            doc_id       VARCHAR    NOT NULL,
            filename     VARCHAR    NOT NULL,
            page_number  INTEGER    NOT NULL,
            chunk_index  INTEGER    NOT NULL,
            chunk_text   VARCHAR    NOT NULL,
            embedding    FLOAT[{EMBEDDING_DIM}] NOT NULL,
            indexed_at   TIMESTAMP  DEFAULT now()
        )
        """
    )
    i = 0
    for source_path, n in docs.items():
        folder, filename = source_path.split("/", 1)
        if base_dir is not None:
            (base_dir / folder).mkdir(exist_ok=True)
            _make_pdf(base_dir / source_path, f"Content of {filename}. " * 10)
        for k in range(n):
            conn.execute(
                """
                INSERT INTO chunks (
                    source_path, source_desc, source_type, doc_id, filename,
                    page_number, chunk_index, chunk_text, embedding
                ) VALUES (?, ?, 'noauth', 'doc', ?, ?, ?, ?, ?)
                """,
                [
                    source_path,
                    folder,
                    filename,
                    k // 3 + 1,
                    k % 3,
                    f"{filename} chunk {k} inventory transfer",
                    _vector(i),
                ],
            )
            i += 1
    conn.execute(
        "CREATE INDEX chunks_hnsw ON chunks USING HNSW (embedding)"
        " WITH (metric = 'cosine')"
    )
    conn.execute("INSTALL fts")
    conn.execute("LOAD fts")
    conn.execute(
        "PRAGMA create_fts_index('chunks', 'id', 'chunk_text', "
        "stemmer = 'english', overwrite = 1)"
    )
    conn.execute("CHECKPOINT")
    conn.close()


def _snapshot_chunks(path: Path):
    conn = open_index(path)
    rows = conn.execute(
        "SELECT id, source_path, page_number, chunk_index, chunk_text, embedding "
        "FROM chunks ORDER BY id"
    ).fetchall()
    conn.close()
    return rows


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    func = tmp_path / "func_docs"
    func.mkdir()
    body = "Inventory transfers move stock between locations. " * 6
    _make_pdf(func / "guide_a.pdf", body)
    shutil.copy(func / "guide_a.pdf", func / "guide_a_copy.pdf")
    _make_pdf(func / "merch_dmdoc.pdf", "Data model table definitions. " * 6)
    _make_pdf(
        func / "guide_b.pdf", "Allocations distribute merchandise to stores. " * 6
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rag_indexer, "_embed_texts", _fake_embed_texts)
    monkeypatch.setenv("RAG_EXTRACT_WORKERS", "1")
    return tmp_path


# ---------------------------------------------------------------------------
# Fresh build writes index schema v2
# ---------------------------------------------------------------------------


def test_fresh_build_writes_index_schema_v2(corpus):
    rag_indexer.index_docs([], [])
    conn = open_index(corpus / rag_indexer.DB_PATH)

    assert _tables(conn) >= V2_TABLES
    assert get_schema_version(conn) == SCHEMA_VERSION
    assert get_meta(conn, "model_name") == EMBEDDING_MODEL
    assert get_meta(conn, "embedding_dim") == str(EMBEDDING_DIM)
    assert get_meta(conn, "chunker_version") == rag_schema.CHUNKER_VERSION

    cols = rag_schema.table_columns(conn, "chunks")
    assert {"doc_key", "chunk_hash", "token_count"} <= cols

    rows = conn.execute(
        "SELECT source_path, doc_key, chunk_text, chunk_hash, token_count FROM chunks"
    ).fetchall()
    assert rows
    for source_path, doc_key, text, chash, tokens in rows:
        assert doc_key == source_path
        assert chash == hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert tokens is not None and tokens > 0

    docs = dict(
        conn.execute(
            "SELECT doc_key, status FROM documents ORDER BY doc_key"
        ).fetchall()
    )
    assert docs == {
        "func_docs/guide_a.pdf": "indexed",
        "func_docs/guide_a_copy.pdf": "duplicate",
        "func_docs/guide_b.pdf": "indexed",
        "func_docs/merch_dmdoc.pdf": "excluded",
    }
    dup = conn.execute(
        "SELECT duplicate_of, file_hash FROM documents "
        "WHERE doc_key = 'func_docs/guide_a_copy.pdf'"
    ).fetchone()
    assert dup[0] == "func_docs/guide_a.pdf"
    assert (
        dup[1]
        == hashlib.sha256((corpus / "func_docs/guide_a.pdf").read_bytes()).hexdigest()
    )
    hashed = conn.execute(
        "SELECT file_hash, file_size FROM documents "
        "WHERE doc_key = 'func_docs/guide_b.pdf'"
    ).fetchone()
    data = (corpus / "func_docs/guide_b.pdf").read_bytes()
    assert hashed == (hashlib.sha256(data).hexdigest(), len(data))

    pages = conn.execute(
        "SELECT doc_key, page_number, blocks_json, text FROM document_pages "
        "ORDER BY doc_key"
    ).fetchall()
    assert [p[0] for p in pages] == ["func_docs/guide_a.pdf", "func_docs/guide_b.pdf"]
    assert all(
        p[1] == 1 and "Inventory" in p[3] or "Allocations" in p[3] for p in pages
    )
    import json

    assert json.loads(pages[0][2])[0]["type"] == "text"

    n_chunks, n_hashes = conn.execute(
        "SELECT count(*), count(DISTINCT chunk_hash) FROM chunks"
    ).fetchone()
    cache = conn.execute(
        "SELECT count(*) FROM embedding_cache WHERE model_name = ? AND dim = ?",
        [EMBEDDING_MODEL, EMBEDDING_DIM],
    ).fetchone()[0]
    assert cache == n_hashes
    mismatch = conn.execute(
        """
        SELECT count(*) FROM chunks c JOIN embedding_cache e USING (chunk_hash)
        WHERE e.embedding != c.embedding
        """
    ).fetchone()[0]
    assert mismatch == 0

    runs = conn.execute(
        "SELECT mode, status, chunks_written FROM ingestion_runs"
    ).fetchall()
    assert runs == [("rebuild", "success", n_chunks)]

    # Search still works and uses HNSW.
    hits = search(conn, list(rows and _vector(3)), k=2)
    assert len(hits) == 2
    conn.close()


# ---------------------------------------------------------------------------
# Migration from the v1.4.0 index (index schema v1)
# ---------------------------------------------------------------------------


@pytest.fixture
def v1_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "rag_index.duckdb"
    _build_v1_db(
        db,
        {"func_docs/a.pdf": 7, "func_docs/b.pdf": 5, "rms_docs/c.pdf": 4},
        base_dir=tmp_path,
    )
    return db


def test_migrate_index_schema_v1_in_place(v1_db, monkeypatch):
    before = _snapshot_chunks(v1_db)
    conn = open_index(v1_db)
    assert get_schema_version(conn) == 1
    conn.close()

    def boom(*args, **kwargs):
        raise AssertionError("migration must not compute embeddings")

    monkeypatch.setattr(rag_indexer, "_embed_texts", boom)

    result = rag_indexer.migrate_index(v1_db)
    assert result.migrated
    assert (result.from_version, result.to_version) == (1, 2)
    assert result.chunks == 16
    assert result.documents == 3
    assert result.hashed_files == 3
    assert result.missing_files == 0

    assert _snapshot_chunks(v1_db) == before

    conn = open_index(v1_db)
    assert _tables(conn) >= V2_TABLES
    assert get_schema_version(conn) == SCHEMA_VERSION
    assert get_meta(conn, "migrated_from") == "v1.4.0"

    bad = conn.execute(
        "SELECT count(*) FROM chunks "
        "WHERE doc_key != source_path OR chunk_hash != sha256(chunk_text) "
        "OR chunk_hash IS NULL"
    ).fetchone()[0]
    assert bad == 0

    docs = conn.execute(
        "SELECT doc_key, status, chunk_count, file_hash FROM documents ORDER BY doc_key"
    ).fetchall()
    assert [(d[0], d[1], d[2]) for d in docs] == [
        ("func_docs/a.pdf", "indexed", 7),
        ("func_docs/b.pdf", "indexed", 5),
        ("rms_docs/c.pdf", "indexed", 4),
    ]
    for doc_key, _, _, file_hash in docs:
        expected = hashlib.sha256((v1_db.parent / doc_key).read_bytes()).hexdigest()
        assert file_hash == expected

    distinct = conn.execute("SELECT count(DISTINCT chunk_hash) FROM chunks").fetchone()[
        0
    ]
    cache = conn.execute(
        "SELECT chunk_hash, model_name, dim FROM embedding_cache"
    ).fetchall()
    assert len(cache) == distinct == result.cache_rows
    assert all(c[1] == EMBEDDING_MODEL and c[2] == EMBEDDING_DIM for c in cache)
    mismatch = conn.execute(
        "SELECT count(*) FROM chunks c JOIN embedding_cache e USING (chunk_hash) "
        "WHERE e.embedding != c.embedding"
    ).fetchone()[0]
    assert mismatch == 0

    # Pages are not reconstructed by migration.
    assert conn.execute("SELECT count(*) FROM document_pages").fetchone()[0] == 0
    assert conn.execute(
        "SELECT mode, status, chunks_embedded FROM ingestion_runs"
    ).fetchall() == [("migrate", "success", 0)]

    indexes = {
        r[0] for r in conn.execute("SELECT index_name FROM duckdb_indexes()").fetchall()
    }
    assert "chunks_hnsw" in indexes
    hits = search(conn, _vector(2), k=3)
    assert len(hits) == 3
    fts = conn.execute(
        "SELECT count(*) FROM (SELECT fts_main_chunks.match_bm25(id, 'inventory') s "
        "FROM chunks) WHERE s IS NOT NULL"
    ).fetchone()[0]
    assert fts == 16
    conn.close()


def test_migration_is_idempotent(v1_db):
    first = migrate_index_file(v1_db, EMBEDDING_MODEL, EMBEDDING_DIM)
    assert first.migrated
    conn = open_index(v1_db)
    counts_before = {
        t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in sorted(V2_TABLES)
    }
    meta_before = conn.execute(
        "SELECT key, value FROM index_meta ORDER BY key"
    ).fetchall()
    conn.close()

    second = rag_indexer.migrate_index(v1_db)
    assert not second.migrated
    assert second.to_version == SCHEMA_VERSION

    conn = open_index(v1_db)
    counts_after = {
        t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in sorted(V2_TABLES)
    }
    meta_after = conn.execute(
        "SELECT key, value FROM index_meta ORDER BY key"
    ).fetchall()
    conn.close()
    assert counts_after == counts_before
    assert meta_after == meta_before


def test_migration_without_pdfs_leaves_file_hash_null(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "rag_index.duckdb"
    _build_v1_db(db, {"func_docs/a.pdf": 3})
    result = rag_indexer.migrate_index(db)
    assert result.migrated and result.missing_files == 1
    conn = open_index(db)
    assert conn.execute("SELECT file_hash FROM documents").fetchall() == [(None,)]
    conn.close()


def test_migrated_index_matches_fresh_index_schema_v2_build(corpus):
    rag_indexer.index_docs([], [])
    db = corpus / rag_indexer.DB_PATH
    conn = open_index(db)
    fresh = conn.execute(
        "SELECT doc_key, chunk_hash FROM chunks "
        "ORDER BY doc_key, page_number, chunk_index"
    ).fetchall()
    conn.close()

    # Turn the fresh index schema v2 build back into the index schema v1 layout and
    # migrate it again.
    conn = duckdb.connect(str(db))
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    for t in V2_TABLES - {"chunks"}:
        conn.execute(f"DROP TABLE {t}")
    for idx in ("chunks_doc_key_idx", "chunks_chunk_hash_idx", "chunks_doc_pos_uidx"):
        conn.execute(f"DROP INDEX {idx}")
    conn.execute("PRAGMA drop_fts_index('chunks')")
    # HNSW depends on the table, so drop it before altering columns.
    conn.execute("DROP INDEX chunks_hnsw")
    for col in ("doc_key", "chunk_hash", "token_count"):
        conn.execute(f"ALTER TABLE chunks DROP COLUMN {col}")
    conn.execute(
        "CREATE INDEX chunks_hnsw ON chunks USING HNSW (embedding)"
        " WITH (metric = 'cosine')"
    )
    conn.execute(
        "PRAGMA create_fts_index('chunks', 'id', 'chunk_text', "
        "stemmer = 'english', overwrite = 1)"
    )
    conn.close()

    assert rag_indexer.migrate_index(db).migrated
    conn = open_index(db)
    migrated = conn.execute(
        "SELECT doc_key, chunk_hash FROM chunks "
        "ORDER BY doc_key, page_number, chunk_index"
    ).fetchall()
    conn.close()
    assert migrated == fresh


# ---------------------------------------------------------------------------
# Newer index schema is refused
# ---------------------------------------------------------------------------


def _make_newer(db: Path) -> None:
    conn = duckdb.connect(str(db))
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    rag_schema.set_meta(conn, "schema_version", str(SCHEMA_VERSION + 1))
    conn.close()


def test_newer_index_schema_is_refused(v1_db, monkeypatch):
    monkeypatch.setattr(rag_indexer, "_embed_texts", _fake_embed_texts)
    rag_indexer.migrate_index(v1_db)
    _make_newer(v1_db)
    before = v1_db.read_bytes()

    with pytest.raises(NewerSchemaError, match="newer"):
        rag_indexer.migrate_index(v1_db)
    with pytest.raises(NewerSchemaError, match="newer"):
        open_index(v1_db)
    with pytest.raises(NewerSchemaError, match="newer"):
        rag_indexer.index_docs([], [])
    assert v1_db.read_bytes() == before


def test_cli_migrate(v1_db, capsys):
    rag_indexer.main(["--migrate", "--db", str(v1_db)])
    assert "Migrated" in capsys.readouterr().out
    rag_indexer.main(["--migrate", "--db", str(v1_db)])
    out = " ".join(capsys.readouterr().out.split())
    assert "already using index schema v2" in out
    conn = open_index(v1_db)
    assert get_schema_version(conn) == SCHEMA_VERSION
    conn.close()


def test_chunk_hash_matches_duckdb_sha256():
    conn = duckdb.connect()
    for text in ["abc", "Transfer status | Meaning", "acentuação ✓"]:
        assert conn.execute("SELECT sha256(?)", [text]).fetchone()[0] == (
            rag_schema.chunk_hash(text)
        )
    conn.close()
