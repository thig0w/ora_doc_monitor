"""Incremental indexing: change detection, per-document upsert and delete."""

import contextlib
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

import duckdb
from interface import console, logger
from rag_cache import embed_with_cache, notify
from rag_schema import (
    DOC_STATUS_DUPLICATE,
    DOC_STATUS_EXCLUDED,
    DOC_STATUS_INDEXED,
    DOC_STATUS_NO_TEXT,
    META_EXTRACTOR,
    META_INDEXES_DIRTY,
    V1_SCHEMA_VERSION,
    DocumentInfo,
    check_schema_supported,
    get_meta,
    insert_document_pages,
    set_meta,
    upsert_documents,
)


@dataclass
class StoredDocument:
    doc_key: str
    file_hash: str | None
    file_size: int | None
    file_mtime_ns: int | None
    status: str
    duplicate_of: str | None
    extractor: str | None
    chunk_count: int


@dataclass
class InventoryEntry:
    info: DocumentInfo
    path: Path
    folder: str
    md5: str | None = None
    job: tuple | None = None


@dataclass
class Changes:
    added: list[InventoryEntry] = field(default_factory=list)
    changed: list[InventoryEntry] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[InventoryEntry] = field(default_factory=list)
    metadata_only: list[InventoryEntry] = field(default_factory=list)
    protected_folders: list[str] = field(default_factory=list)

    @property
    def has_content_changes(self) -> bool:
        return bool(self.added or self.changed or self.removed)


@dataclass
class IncrementalStats:
    docs_seen: int = 0
    docs_added: int = 0
    docs_changed: int = 0
    docs_removed: int = 0
    docs_unchanged: int = 0
    docs_skipped: int = 0
    chunks_written: int = 0
    chunks_embedded: int = 0
    chunks_reused: int = 0
    chunks_deleted: int = 0
    extracted_docs: list[str] = field(default_factory=list)
    migrated_from_v1: bool = False
    stages: dict[str, float] = field(default_factory=dict)


def _folder_of(doc_key: str) -> str:
    return doc_key.split("/", 1)[0] if "/" in doc_key else ""


def load_stored_documents(
    conn: duckdb.DuckDBPyConnection,
) -> dict[str, StoredDocument]:
    rows = conn.execute(
        """
        SELECT doc_key, file_hash, file_size, file_mtime_ns, status,
               duplicate_of, extractor, chunk_count
        FROM documents
        """
    ).fetchall()
    return {
        r[0]: StoredDocument(
            doc_key=r[0],
            file_hash=r[1],
            file_size=r[2],
            file_mtime_ns=r[3],
            status=r[4],
            duplicate_of=r[5],
            extractor=r[6],
            chunk_count=int(r[7] or 0),
        )
        for r in rows
    }


def scan_inventory(
    ri, cwd: Path, sources_auth, sources_noauth, stored: dict[str, StoredDocument]
) -> tuple[dict[str, InventoryEntry], set[str], set[str]]:
    """List PDFs on disk and compute their hashes.

    Returns (entries by doc_key, folders present on disk, folders that are
    missing). A folder that exists but has no PDF counts as present.
    """
    folders = [
        (
            cwd / ri.AUTH_FOLDER,
            ri.AUTH_FOLDER,
            "auth",
            ",".join(s["doc_id"] for s in sources_auth),
        )
    ]
    for source in sources_noauth:
        folders.append(
            (cwd / source["desc"], source["desc"], "noauth", source["doc_id"])
        )

    entries: dict[str, InventoryEntry] = {}
    present: set[str] = set()
    missing: set[str] = set()
    precheck = os.getenv("RAG_HASH_PRECHECK", "").strip() == "1"
    for folder_path, source_desc, source_type, doc_id in folders:
        if not folder_path.is_dir():
            logger.warning(f"Folder not found: {folder_path}")
            missing.add(source_desc)
            continue
        present.add(source_desc)
        pdf_files = sorted(
            f
            for f in folder_path.iterdir()
            if f.is_file() and f.suffix.lower() == ".pdf"
        )
        if not pdf_files:
            logger.warning(f"No PDF files in {folder_path}")
        seen_md5s: dict[str, str] = {}
        for pdf_path in pdf_files:
            doc_key = ri._relative_path(pdf_path, cwd)
            info = DocumentInfo(
                doc_key=doc_key,
                source_desc=source_desc,
                source_type=source_type,
                doc_id=doc_id,
                filename=pdf_path.name,
                status=DOC_STATUS_INDEXED,
            )
            info.file_size, info.file_mtime_ns = ri.file_stat(pdf_path)
            entry = InventoryEntry(info, pdf_path, source_desc)
            entries[doc_key] = entry
            if ri._is_data_model(pdf_path.name):
                info.status = DOC_STATUS_EXCLUDED
                continue
            entry.md5 = ri._file_md5(pdf_path)
            if entry.md5 in seen_md5s:
                info.status = DOC_STATUS_DUPLICATE
                info.duplicate_of = seen_md5s[entry.md5]
            else:
                seen_md5s[entry.md5] = doc_key
            prev = stored.get(doc_key)
            if (
                precheck
                and prev is not None
                and prev.file_hash
                and prev.file_size == info.file_size
                and prev.file_mtime_ns == info.file_mtime_ns
            ):
                info.file_hash = prev.file_hash
            else:
                info.file_hash = ri.file_sha256(pdf_path)
            if info.status == DOC_STATUS_INDEXED:
                info.extractor = ri.EXTRACTOR
                entry.job = (
                    str(pdf_path),
                    source_desc,
                    source_type,
                    doc_id,
                    doc_key,
                )
    return entries, present, missing


def detect_changes(
    entries: dict[str, InventoryEntry],
    stored: dict[str, StoredDocument],
    present: set[str],
    extractor: str,
    index_extractor: str | None,
) -> Changes:
    changes = Changes()
    for doc_key, entry in entries.items():
        info = entry.info
        prev = stored.get(doc_key)
        if prev is None:
            changes.added.append(entry)
            continue
        same = (
            prev.status == info.status
            and prev.file_hash == info.file_hash
            and prev.duplicate_of == info.duplicate_of
        )
        if same and info.status == DOC_STATUS_INDEXED:
            # Re-extract when the extractor differs from the one that
            # produced the stored chunks. Migrated rows from index schema v1 have no
            # extractor
            # recorded; they were built with the index extractor.
            used = prev.extractor or index_extractor
            if used is not None and used != extractor:
                same = False
        if not same:
            changes.changed.append(entry)
        elif (
            prev.file_size != info.file_size or prev.file_mtime_ns != info.file_mtime_ns
        ):
            changes.unchanged.append(entry)
            changes.metadata_only.append(entry)
        else:
            changes.unchanged.append(entry)

    for doc_key in stored:
        if doc_key in entries:
            continue
        folder = _folder_of(doc_key)
        if folder not in present:
            if folder not in changes.protected_folders:
                changes.protected_folders.append(folder)
            continue
        changes.removed.append(doc_key)
    changes.removed.sort()
    changes.protected_folders.sort()
    return changes


def _delete_doc_rows(conn: duckdb.DuckDBPyConnection, doc_key: str) -> int:
    n = conn.execute(
        "SELECT count(*) FROM chunks WHERE doc_key = ?", [doc_key]
    ).fetchone()[0]
    conn.execute("DELETE FROM chunks WHERE doc_key = ?", [doc_key])
    conn.execute("DELETE FROM document_pages WHERE doc_key = ?", [doc_key])
    return int(n)


def _drop_search_indexes(ri, conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("DROP INDEX IF EXISTS chunks_hnsw")
    try:
        conn.execute("LOAD fts")
        conn.execute("PRAGMA drop_fts_index('chunks')")
    except Exception as exc:
        logger.debug(f"FTS index not dropped: {exc}")


def _start_run(conn, mode: str, model_name: str, started_at: datetime) -> str:
    conn.execute(
        "UPDATE ingestion_runs SET status = 'interrupted', finished_at = ? "
        "WHERE status = 'running'",
        [datetime.now()],
    )
    run_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO ingestion_runs (run_id, started_at, status, mode, model_name) "
        "VALUES (?, ?, 'running', ?, ?)",
        [run_id, started_at, mode, model_name],
    )
    return run_id


def _finish_run(conn, run_id: str, status: str, stats: IncrementalStats, error=None):
    st = stats.stages
    conn.execute(
        """
        UPDATE ingestion_runs SET
            finished_at = ?, status = ?, docs_seen = ?, docs_added = ?,
            docs_changed = ?, docs_removed = ?, docs_skipped = ?,
            docs_unchanged = ?, chunks_written = ?, chunks_reused = ?,
            chunks_embedded = ?, seconds_inventory = ?, seconds_extract = ?,
            seconds_embed = ?, seconds_load = ?, seconds_index = ?,
            error_message = ?
        WHERE run_id = ?
        """,
        [
            datetime.now(),
            status,
            stats.docs_seen,
            stats.docs_added,
            stats.docs_changed,
            stats.docs_removed,
            stats.docs_skipped,
            stats.docs_unchanged,
            stats.chunks_written,
            stats.chunks_reused,
            stats.chunks_embedded,
            st.get("inventory"),
            st.get("extract"),
            st.get("embed"),
            st.get("load"),
            st.get("index"),
            error,
            run_id,
        ],
    )


def _extract_entries(ri, entries: list[InventoryEntry]) -> dict[str, tuple]:
    """Extract and chunk the given documents in parallel."""
    from concurrent.futures import ProcessPoolExecutor

    jobs = [e.job for e in entries]
    workers = ri._extract_workers()
    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(ri._extract_job, jobs, chunksize=1))
    else:
        results = [ri._extract_job(j) for j in jobs]
    return {e.info.doc_key: r for e, r in zip(entries, results, strict=True)}


def index_incremental(ri, sources_auth, sources_noauth) -> IncrementalStats:
    """Update rag_index.duckdb in place with only the changed documents."""
    cwd = Path(os.getcwd())
    db_path = cwd / ri.DB_PATH
    stats = IncrementalStats()
    run_start = time.perf_counter()
    started_at = datetime.now()

    log_sink = logger.add(
        cwd / ri.TIMING_LOG_PATH,
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}",
        mode="w",
        encoding="utf-8",
    )
    try:
        if not db_path.exists():
            logger.info("No existing index; building a new one")
            built = ri.index_docs(sources_auth, sources_noauth)
            if built is not None:
                stats = built
            stats.stages["total"] = time.perf_counter() - run_start
            return stats

        version = _schema_version_of(db_path)
        if version == V1_SCHEMA_VERSION:
            console.print(
                "[bold]Migrating v1.4.0 index (index schema v1) to index schema "
                "v2...[/bold]"
            )
            start = time.perf_counter()
            ri.migrate_index(db_path)
            stats.migrated_from_v1 = True
            stats.stages["migrate"] = time.perf_counter() - start

        conn = duckdb.connect(str(db_path))
        run_id = None
        try:
            conn.execute("LOAD vss")
            conn.execute("SET hnsw_enable_experimental_persistence = true")
            check_schema_supported(conn)
            run_id = _start_run(conn, "incremental", ri.EMBEDDING_MODEL, started_at)

            start = time.perf_counter()
            stored = load_stored_documents(conn)
            entries, present, _missing = scan_inventory(
                ri, cwd, sources_auth, sources_noauth, stored
            )
            changes = detect_changes(
                entries,
                stored,
                present,
                ri.EXTRACTOR,
                get_meta(conn, META_EXTRACTOR),
            )
            stats.stages["inventory"] = time.perf_counter() - start
            stats.docs_seen = len(entries)
            stats.docs_added = len(changes.added)
            stats.docs_changed = len(changes.changed)
            stats.docs_removed = len(changes.removed)
            stats.docs_unchanged = len(changes.unchanged)
            stats.docs_skipped = sum(
                1
                for e in entries.values()
                if e.info.status in (DOC_STATUS_EXCLUDED, DOC_STATUS_DUPLICATE)
            )
            for folder in changes.protected_folders:
                logger.warning(
                    f"Source folder '{folder}' is missing; its documents are kept"
                )

            dirty = get_meta(conn, META_INDEXES_DIRTY) == "true"
            to_process = [
                e
                for e in changes.added + changes.changed
                if e.info.status == DOC_STATUS_INDEXED
            ]
            stats.extracted_docs = sorted(e.info.doc_key for e in to_process)

            if changes.has_content_changes:
                # Mark indexes dirty before touching data so an interrupted
                # run rebuilds them next time.
                set_meta(conn, META_INDEXES_DIRTY, "true")
                _drop_search_indexes(ri, conn)
                dirty = True

            # Removed documents.
            start = time.perf_counter()
            for doc_key in changes.removed:
                conn.execute("BEGIN TRANSACTION")
                try:
                    stats.chunks_deleted += _delete_doc_rows(conn, doc_key)
                    conn.execute("DELETE FROM documents WHERE doc_key = ?", [doc_key])
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # New or changed documents that are not indexed (excluded,
            # duplicate): store the row and drop any old chunks.
            for entry in changes.added + changes.changed:
                if entry.info.status == DOC_STATUS_INDEXED:
                    continue
                conn.execute("BEGIN TRANSACTION")
                try:
                    stats.chunks_deleted += _delete_doc_rows(conn, entry.info.doc_key)
                    upsert_documents(conn, [entry.info], run_id)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # Refresh size/mtime of unchanged files whose metadata drifted.
            for entry in changes.metadata_only:
                conn.execute(
                    "UPDATE documents SET file_size = ?, file_mtime_ns = ? "
                    "WHERE doc_key = ?",
                    [
                        entry.info.file_size,
                        entry.info.file_mtime_ns,
                        entry.info.doc_key,
                    ],
                )
            stats.stages["load_delete"] = time.perf_counter() - start

            # Extract and embed new/changed indexed documents.
            extracted: dict[str, tuple] = {}
            start = time.perf_counter()
            if to_process:
                console.print(
                    f"[bold]Extracting {len(to_process)} new or changed PDFs "
                    f"({ri.EXTRACTOR})...[/bold]"
                )
                extracted = _extract_entries(ri, to_process)
            stats.stages["extract"] = time.perf_counter() - start

            pending: list[tuple[InventoryEntry, list[dict], list[dict]]] = []
            for entry in to_process:
                recs, pages, _table_pages, _secs = extracted[entry.info.doc_key]
                entry.info.page_count = len(pages)
                entry.info.chunk_count = len(recs)
                if not recs:
                    entry.info.status = DOC_STATUS_NO_TEXT
                pending.append((entry, recs, pages))

            all_records = [r for _, recs, _ in pending for r in recs]
            start = time.perf_counter()
            # Reuse cached embeddings by chunk_hash; embed only misses, in
            # batches checkpointed to embedding_cache.
            embeddings, embedded, reused = embed_with_cache(ri, conn, all_records)
            stats.stages["embed"] = time.perf_counter() - start
            stats.chunks_embedded = embedded
            stats.chunks_reused = reused

            start = time.perf_counter()
            offset = 0
            for docs_committed, (entry, recs, pages) in enumerate(pending, start=1):
                vecs = embeddings[offset : offset + len(recs)]
                offset += len(recs)
                doc_key = entry.info.doc_key
                conn.execute("BEGIN TRANSACTION")
                try:
                    stats.chunks_deleted += _delete_doc_rows(conn, doc_key)
                    ri._bulk_insert(conn, recs, vecs, transactional=False)
                    insert_document_pages(conn, ri._page_rows(doc_key, pages))
                    upsert_documents(conn, [entry.info], run_id)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                stats.chunks_written += len(recs)
                notify("document", docs_committed)
            stats.stages["load"] = (
                stats.stages.get("load_delete", 0.0) + time.perf_counter() - start
            )

            start = time.perf_counter()
            if dirty:
                console.print("[bold]Building HNSW index...[/bold]")
                ri._finalize_index(conn)
                ri._build_fts_index(conn)
                set_meta(conn, META_INDEXES_DIRTY, "false")
            stats.stages["index"] = time.perf_counter() - start
            conn.execute("CHECKPOINT")

            _finish_run(conn, run_id, "success", stats)
        except Exception as exc:
            if run_id is not None:
                with contextlib.suppress(Exception):
                    _finish_run(conn, run_id, "failed", stats, str(exc)[:1000])
            raise
        finally:
            conn.close()

        stats.stages["total"] = time.perf_counter() - run_start
        _print_summary(stats, db_path)
        return stats
    finally:
        logger.remove(log_sink)


def _schema_version_of(db_path: Path) -> int | None:
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        return check_schema_supported(conn)
    finally:
        conn.close()


def summary_lines(
    stats: IncrementalStats, mode: str = "incremental", include_timings: bool = True
) -> list[str]:
    """Build the end-of-run summary shared by incremental runs and rebuilds."""
    lines = [
        f"RAG indexing summary ({mode})",
        "  docs: "
        f"seen={stats.docs_seen} added={stats.docs_added} "
        f"changed={stats.docs_changed} removed={stats.docs_removed} "
        f"unchanged={stats.docs_unchanged} skipped={stats.docs_skipped}",
        "  chunks: "
        f"written={stats.chunks_written} embedded={stats.chunks_embedded} "
        f"reused={stats.chunks_reused} deleted={stats.chunks_deleted}",
    ]
    if stats.migrated_from_v1:
        lines.insert(1, "  migrated from index schema v1: True")
    if include_timings:
        lines.append("  stage timings (seconds):")
        for name, seconds in stats.stages.items():
            lines.append(f"    {name:<12} {seconds:>10.3f}s")
    return lines


def _print_summary(stats: IncrementalStats, db_path: Path) -> None:
    stages = {
        name: stats.stages[name]
        for name in (
            "migrate",
            "inventory",
            "extract",
            "embed",
            "load",
            "index",
            "total",
        )
        if name in stats.stages
    }
    lines = summary_lines(replace(stats, stages=stages))
    console.print("\n".join(lines))
    for line in lines:
        logger.info(line)
    console.print(f"[green]Incremental index complete:[/green] {db_path}")
