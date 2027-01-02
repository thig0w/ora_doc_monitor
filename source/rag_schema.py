"""RAG index schema v2: table definitions, index_meta helpers and migration
from index schema v1.

Index schema v1 is the layout written by app v1.4.0: a single ``chunks`` table.
Index schema v2 keeps ``chunks`` (same column names, so ``search()`` keeps working)
and adds ``doc_key``, ``chunk_hash`` and ``token_count`` to it, plus the tables
``documents``, ``document_pages``, ``embedding_cache``, ``ingestion_runs`` and
``index_meta``.
"""

import hashlib
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb
from interface import logger

SCHEMA_VERSION = 2
V1_SCHEMA_VERSION = 1

# Bump when chunking parameters or logic change the produced chunk texts.
CHUNKER_VERSION = "1"

META_SCHEMA_VERSION = "schema_version"
META_MODEL_NAME = "model_name"
META_EMBEDDING_DIM = "embedding_dim"
META_CHUNKER_VERSION = "chunker_version"
META_EXTRACTOR = "extractor"
META_INDEXES_DIRTY = "indexes_dirty"
META_MIGRATED_FROM = "migrated_from"

V2_TABLES = (
    "chunks",
    "documents",
    "document_pages",
    "embedding_cache",
    "ingestion_runs",
    "index_meta",
)

DOC_STATUS_INDEXED = "indexed"
DOC_STATUS_NO_TEXT = "no_text"
DOC_STATUS_EXCLUDED = "excluded"
DOC_STATUS_DUPLICATE = "duplicate"
DOC_STATUS_ERROR = "error"


class SchemaError(RuntimeError):
    """The index schema is not supported by this application."""


class NewerSchemaError(SchemaError):
    """The database uses a newer index schema version."""


@dataclass
class DocumentInfo:
    """One PDF seen during inventory, stored as a row in ``documents``."""

    doc_key: str
    source_desc: str
    source_type: str
    doc_id: str
    filename: str
    status: str
    file_hash: str | None = None
    file_size: int | None = None
    file_mtime_ns: int | None = None
    page_count: int | None = None
    duplicate_of: str | None = None
    extractor: str | None = None
    chunk_count: int = 0


@dataclass
class MigrationResult:
    migrated: bool
    from_version: int
    to_version: int
    chunks: int = 0
    documents: int = 0
    cache_rows: int = 0
    hashed_files: int = 0
    missing_files: int = 0
    seconds: float = 0.0
    compacted: bool = False
    seconds_compact: float = 0.0


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def chunk_hash(text: str) -> str:
    """SHA-256 of the chunk text as stored (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_stat(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


# ---------------------------------------------------------------------------
# Introspection and index_meta helpers
# ---------------------------------------------------------------------------


def table_exists(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'main' AND table_name = ?",
        [name],
    ).fetchone()
    return bool(row and row[0])


def table_columns(conn: duckdb.DuckDBPyConnection, name: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ?",
        [name],
    ).fetchall()
    return {r[0] for r in rows}


def get_meta(conn: duckdb.DuckDBPyConnection, key: str) -> str | None:
    if not table_exists(conn, "index_meta"):
        return None
    row = conn.execute("SELECT value FROM index_meta WHERE key = ?", [key]).fetchone()
    return None if row is None else row[0]


def set_meta(conn: duckdb.DuckDBPyConnection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
        [key, str(value)],
    )


def get_schema_version(conn: duckdb.DuckDBPyConnection) -> int | None:
    """Return the index schema version, or None if the database has no RAG schema.

    A database with ``chunks`` but no ``index_meta`` uses index schema v1.
    """
    if table_exists(conn, "index_meta"):
        value = get_meta(conn, META_SCHEMA_VERSION)
        if value is None:
            raise SchemaError("index_meta exists but schema_version is missing")
        try:
            return int(value)
        except ValueError as exc:
            raise SchemaError(f"Invalid schema_version: {value!r}") from exc
    if table_exists(conn, "chunks"):
        return V1_SCHEMA_VERSION
    return None


def check_schema_supported(conn: duckdb.DuckDBPyConnection) -> int | None:
    """Raise NewerSchemaError if the database needs a newer code version."""
    version = get_schema_version(conn)
    if version is not None and version > SCHEMA_VERSION:
        raise NewerSchemaError(
            f"Index schema version {version} is newer than the supported "
            f"index schema version {SCHEMA_VERSION}; upgrade the application"
        )
    return version


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------


def create_schema_v2(
    conn: duckdb.DuckDBPyConnection,
    embedding_dim: int,
    model_name: str,
    extractor: str | None = None,
) -> None:
    """Create a fresh index schema v2 (drops an existing ``chunks`` table)."""
    conn.execute("DROP SEQUENCE IF EXISTS chunk_id_seq")
    for table in V2_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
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
            embedding    FLOAT[{embedding_dim}] NOT NULL,
            indexed_at   TIMESTAMP  DEFAULT now(),
            doc_key      VARCHAR,
            chunk_hash   VARCHAR,
            token_count  INTEGER
        )
        """
    )
    _create_v2_tables(conn, embedding_dim)
    _create_v2_indexes(conn)
    _write_base_meta(conn, model_name, embedding_dim, extractor)


def _create_v2_tables(conn: duckdb.DuckDBPyConnection, embedding_dim: int) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            doc_key        VARCHAR PRIMARY KEY,
            source_desc    VARCHAR NOT NULL,
            source_type    VARCHAR NOT NULL,
            doc_id         VARCHAR,
            filename       VARCHAR NOT NULL,
            file_hash      VARCHAR,
            hash_algo      VARCHAR DEFAULT 'sha256',
            file_size      BIGINT,
            file_mtime_ns  BIGINT,
            page_count     INTEGER,
            status         VARCHAR NOT NULL,
            duplicate_of   VARCHAR,
            extractor      VARCHAR,
            chunk_count    INTEGER DEFAULT 0,
            last_run_id    VARCHAR,
            indexed_at     TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_pages (
            doc_key      VARCHAR NOT NULL,
            page_number  INTEGER NOT NULL,
            blocks_json  VARCHAR NOT NULL,
            text         VARCHAR NOT NULL,
            PRIMARY KEY (doc_key, page_number)
        )
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS embedding_cache (
            chunk_hash  VARCHAR NOT NULL,
            model_name  VARCHAR NOT NULL,
            dim         INTEGER NOT NULL,
            embedding   FLOAT[{embedding_dim}] NOT NULL,
            created_at  TIMESTAMP DEFAULT now(),
            PRIMARY KEY (chunk_hash, model_name, dim)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ingestion_runs (
            run_id            VARCHAR PRIMARY KEY,
            started_at        TIMESTAMP NOT NULL,
            finished_at       TIMESTAMP,
            status            VARCHAR NOT NULL,
            mode              VARCHAR,
            model_name        VARCHAR,
            docs_seen         INTEGER,
            docs_added        INTEGER,
            docs_changed      INTEGER,
            docs_removed      INTEGER,
            docs_skipped      INTEGER,
            docs_unchanged    INTEGER,
            chunks_written    INTEGER,
            chunks_reused     INTEGER,
            chunks_embedded   INTEGER,
            seconds_inventory DOUBLE,
            seconds_extract   DOUBLE,
            seconds_embed     DOUBLE,
            seconds_load      DOUBLE,
            seconds_index     DOUBLE,
            error_message     VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS index_meta (
            key   VARCHAR PRIMARY KEY,
            value VARCHAR NOT NULL
        )
        """
    )


def _create_v2_indexes(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS chunks_doc_key_idx ON chunks (doc_key)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS chunks_chunk_hash_idx ON chunks (chunk_hash)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS chunks_doc_pos_uidx "
        "ON chunks (doc_key, page_number, chunk_index)"
    )


def _write_base_meta(
    conn: duckdb.DuckDBPyConnection,
    model_name: str,
    embedding_dim: int,
    extractor: str | None,
) -> None:
    set_meta(conn, META_SCHEMA_VERSION, str(SCHEMA_VERSION))
    set_meta(conn, META_MODEL_NAME, model_name)
    set_meta(conn, META_EMBEDDING_DIM, str(embedding_dim))
    set_meta(conn, META_CHUNKER_VERSION, CHUNKER_VERSION)
    if extractor is not None:
        set_meta(conn, META_EXTRACTOR, extractor)
    set_meta(conn, META_INDEXES_DIRTY, "false")


# ---------------------------------------------------------------------------
# Writing documents, pages and cache
# ---------------------------------------------------------------------------


def upsert_documents(
    conn: duckdb.DuckDBPyConnection,
    docs: list[DocumentInfo],
    run_id: str | None = None,
) -> None:
    if not docs:
        return
    now = datetime.now()
    conn.executemany(
        """
        INSERT OR REPLACE INTO documents (
            doc_key, source_desc, source_type, doc_id, filename, file_hash,
            hash_algo, file_size, file_mtime_ns, page_count, status,
            duplicate_of, extractor, chunk_count, last_run_id, indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'sha256', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                d.doc_key,
                d.source_desc,
                d.source_type,
                d.doc_id,
                d.filename,
                d.file_hash,
                d.file_size,
                d.file_mtime_ns,
                d.page_count,
                d.status,
                d.duplicate_of,
                d.extractor,
                d.chunk_count,
                run_id,
                now,
            )
            for d in docs
        ],
    )


def insert_document_pages(
    conn: duckdb.DuckDBPyConnection, rows: list[tuple[str, int, str, str]]
) -> None:
    """Insert (doc_key, page_number, blocks_json, text) rows."""
    if not rows:
        return
    conn.executemany(
        "INSERT OR REPLACE INTO document_pages "
        "(doc_key, page_number, blocks_json, text) VALUES (?, ?, ?, ?)",
        rows,
    )


def fill_embedding_cache(
    conn: duckdb.DuckDBPyConnection, model_name: str, embedding_dim: int
) -> int:
    """Copy chunk embeddings into the cache for chunks not cached yet."""
    conn.execute(
        """
        INSERT INTO embedding_cache (chunk_hash, model_name, dim, embedding)
        SELECT chunk_hash, ?, ?, any_value(embedding)
        FROM chunks
        WHERE chunk_hash IS NOT NULL
          AND chunk_hash NOT IN (
              SELECT chunk_hash FROM embedding_cache
              WHERE model_name = ? AND dim = ?
          )
        GROUP BY chunk_hash
        """,
        [model_name, embedding_dim, model_name, embedding_dim],
    )
    row = conn.execute(
        "SELECT count(*) FROM embedding_cache WHERE model_name = ? AND dim = ?",
        [model_name, embedding_dim],
    ).fetchone()
    return int(row[0]) if row else 0


def record_run(
    conn: duckdb.DuckDBPyConnection,
    mode: str,
    status: str,
    model_name: str,
    started_at: datetime,
    **counters,
) -> str:
    """Insert a finished row in ingestion_runs and return its run_id."""
    run_id = uuid.uuid4().hex
    columns = ["run_id", "started_at", "finished_at", "status", "mode", "model_name"]
    values: list = [run_id, started_at, datetime.now(), status, mode, model_name]
    for key, value in counters.items():
        columns.append(key)
        values.append(value)
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO ingestion_runs ({', '.join(columns)}) VALUES ({placeholders})",
        values,
    )
    return run_id


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _resolve_doc_path(doc_key: str, base_dir: Path) -> Path:
    path = Path(doc_key)
    return path if path.is_absolute() else base_dir / path


def migrate_to_v2(
    conn: duckdb.DuckDBPyConnection,
    model_name: str,
    embedding_dim: int,
    base_dir: Path | None = None,
) -> MigrationResult:
    """Upgrade an open index to index schema v2 in place.

    A v1.4.0 index (index schema v1, with ``chunks`` but no ``index_meta``) is upgraded
    in a single
    transaction: new columns and tables are added, ``chunk_hash`` is computed
    from the stored text, ``documents`` is filled from ``chunks`` and
    ``embedding_cache`` is seeded from the stored embeddings, so no embedding
    is recomputed. An index using index schema v2 is left unchanged.
    A newer index schema raises NewerSchemaError.

    ``base_dir`` is the folder the relative ``source_path`` values refer to
    (the working directory of the build). It defaults to the current working
    directory and is used to hash the source PDFs when they are present.
    """
    start = time.perf_counter()
    version = check_schema_supported(conn)
    if version is None:
        raise SchemaError("Database has no RAG index schema (no chunks table)")
    if version == SCHEMA_VERSION:
        chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        return MigrationResult(False, version, version, chunks=int(chunks))
    if version != V1_SCHEMA_VERSION:
        raise SchemaError(f"No migration path from index schema version {version}")

    base = Path(base_dir) if base_dir is not None else Path(os.getcwd())
    started_at = datetime.now()
    conn.execute("BEGIN TRANSACTION")
    try:
        for column, coltype in (
            ("doc_key", "VARCHAR"),
            ("chunk_hash", "VARCHAR"),
            ("token_count", "INTEGER"),
        ):
            if column not in table_columns(conn, "chunks"):
                conn.execute(f"ALTER TABLE chunks ADD COLUMN {column} {coltype}")
        # Indexes must be created before the UPDATE below: DuckDB refuses to
        # create an index on a table that has outstanding updates in the same
        # transaction. Rows still have NULL doc_key here, which the unique
        # index allows.
        _create_v2_indexes(conn)
        conn.execute(
            "UPDATE chunks SET doc_key = source_path, chunk_hash = sha256(chunk_text)"
        )
        _create_v2_tables(conn, embedding_dim)

        docs = []
        rows = conn.execute(
            """
            SELECT source_path, any_value(source_desc), any_value(source_type),
                   any_value(doc_id), any_value(filename), count(*),
                   max(page_number)
            FROM chunks
            GROUP BY source_path
            ORDER BY source_path
            """
        ).fetchall()
        hashed = missing = 0
        for doc_key, desc, stype, doc_id, filename, n_chunks, max_page in rows:
            info = DocumentInfo(
                doc_key=doc_key,
                source_desc=desc,
                source_type=stype,
                doc_id=doc_id,
                filename=filename,
                status=DOC_STATUS_INDEXED,
                page_count=max_page,
                chunk_count=int(n_chunks),
            )
            path = _resolve_doc_path(doc_key, base)
            if path.is_file():
                info.file_hash = file_sha256(path)
                info.file_size, info.file_mtime_ns = file_stat(path)
                hashed += 1
            else:
                missing += 1
            docs.append(info)
        run_id = uuid.uuid4().hex
        upsert_documents(conn, docs, run_id)
        cache_rows = fill_embedding_cache(conn, model_name, embedding_dim)
        chunk_count = int(conn.execute("SELECT count(*) FROM chunks").fetchone()[0])

        _write_base_meta(conn, model_name, embedding_dim, None)
        set_meta(conn, META_MIGRATED_FROM, "v1.4.0")
        conn.execute(
            """
            INSERT INTO ingestion_runs (
                run_id, started_at, finished_at, status, mode, model_name,
                docs_seen, chunks_written, chunks_reused, chunks_embedded
            ) VALUES (?, ?, ?, 'success', 'migrate', ?, ?, ?, ?, 0)
            """,
            [
                run_id,
                started_at,
                datetime.now(),
                model_name,
                len(docs),
                chunk_count,
                chunk_count,
            ],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.execute("CHECKPOINT")
    seconds = time.perf_counter() - start
    logger.info(
        f"Migrated index to index schema v2: chunks={chunk_count} "
        f"documents={len(docs)} "
        f"cache_rows={cache_rows} hashed_files={hashed} missing_files={missing} "
        f"seconds={seconds:.3f}"
    )
    return MigrationResult(
        True,
        V1_SCHEMA_VERSION,
        SCHEMA_VERSION,
        chunks=chunk_count,
        documents=len(docs),
        cache_rows=cache_rows,
        hashed_files=hashed,
        missing_files=missing,
        seconds=seconds,
    )


def _db_files_size(path: Path) -> int:
    wal = path.with_name(path.name + ".wal")
    return path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def _remove_db_files(path: Path) -> None:
    for candidate in (path, path.with_name(path.name + ".wal")):
        if candidate.exists():
            candidate.unlink()


def compact_index_file(path: str | Path) -> tuple[bool, float]:
    """Rewrite an index into a fresh file to release space left by updates.

    The migration updates every chunks row, which leaves dead space in the
    database file. The database is copied with COPY FROM DATABASE into a
    temporary file that replaces the original only when the copy is smaller
    and holds the same number of chunks. HNSW and FTS indexes are copied.
    Returns (compacted, seconds).
    """
    start = time.perf_counter()
    path = Path(path)
    tmp = path.with_name(path.stem + ".compact.duckdb")
    _remove_db_files(tmp)
    conn = duckdb.connect(str(path))
    try:
        conn.execute("LOAD vss")
        conn.execute("SET hnsw_enable_experimental_persistence = true")
        conn.execute("LOAD fts")
        db_name = conn.execute("SELECT current_database()").fetchone()[0]
        before_rows = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        conn.execute(
            "ATTACH '" + tmp.as_posix().replace("'", "''") + "' AS compact_target"
        )
        conn.execute(f'COPY FROM DATABASE "{db_name}" TO compact_target')
        after_rows = conn.execute(
            "SELECT count(*) FROM compact_target.chunks"
        ).fetchone()[0]
        conn.execute("DETACH compact_target")
    except Exception as exc:
        logger.warning(f"Index compaction skipped: {exc}")
        conn.close()
        _remove_db_files(tmp)
        return False, time.perf_counter() - start
    conn.close()

    if after_rows != before_rows or _db_files_size(tmp) >= _db_files_size(path):
        _remove_db_files(tmp)
        return False, time.perf_counter() - start
    wal = path.with_name(path.name + ".wal")
    if wal.exists():
        wal.unlink()
    os.replace(tmp, path)
    return True, time.perf_counter() - start


def migrate_index_file(
    path: str | Path,
    model_name: str,
    embedding_dim: int,
    base_dir: Path | None = None,
    compact: bool = True,
) -> MigrationResult:
    """Open an index file for writing and migrate it to index schema v2.

    After a migration the file is compacted unless compact is false.
    """
    conn = duckdb.connect(str(path))
    try:
        conn.execute("LOAD vss")
        conn.execute("SET hnsw_enable_experimental_persistence = true")
        result = migrate_to_v2(conn, model_name, embedding_dim, base_dir)
    finally:
        conn.close()
    if result.migrated and compact:
        result.compacted, result.seconds_compact = compact_index_file(path)
        result.seconds += result.seconds_compact
    return result
