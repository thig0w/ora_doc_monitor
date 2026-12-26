import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import pymupdf4llm
from fastembed import TextEmbedding
from interface import console, logger, progressbar

DB_PATH = "rag_index.duckdb"
DB_BUILDING_PATH = "rag_index_building.duckdb"
TIMING_LOG_PATH = "rag_index_timing.log"
TIMING_SUMMARY_PATH = "rag_index_timing_summary.log"
AUTH_FOLDER = "func_docs"
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384
MIN_CHUNK_CHARS = 50
MAX_CHUNK_CHARS = 1500
TARGET_CHUNK_CHARS = 1000
CHUNK_OVERLAP_CHARS = 200

# Filename fragments that identify data model / data dictionary PDFs.
# Data models are excluded from the RAG index for now.
SKIP_FILENAME_PATTERNS = (
    "-DM-",  # data model segment (alloc, merch, siocs, rfmcs, reimcs, rpcs, rsch)
    "datamodel",  # rds-datamodel variants
    "-DD-",  # detail design / data dictionary
    "dasdoc_dm",  # merch DAS data model
    "dmdoc",  # merch dmdoc files
    "_dm_",  # standalone dm files: alloc_dm_, merch_dm_, pricing_dm_
    "Data_Model",  # explicit data model docs
    "data_model",  # lowercase variant
    "-das-dm",  # DAS data model (non-prefixed filenames)
    "-rds-dm",  # RDS data model (non-prefixed filenames)
)


@dataclass
class FileTiming:
    folder: str
    filename: str
    status: str  # indexed | skipped_data_model | skipped_duplicate | no_text | error
    chunks: int = 0
    seconds_hash: float = 0.0
    seconds_extract: float = 0.0
    seconds_embed: float = 0.0
    seconds_insert: float = 0.0

    @property
    def seconds_total(self) -> float:
        return (
            self.seconds_hash
            + self.seconds_extract
            + self.seconds_embed
            + self.seconds_insert
        )


@dataclass
class RunTimings:
    files: list[FileTiming] = field(default_factory=list)
    stages: dict[str, float] = field(default_factory=dict)

    def stage_total(self, attr: str) -> float:
        return sum(getattr(f, attr) for f in self.files)

    def count(self, status: str) -> int:
        return sum(1 for f in self.files if f.status == status)


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _is_data_model(filename: str) -> bool:
    return any(pat in filename for pat in SKIP_FILENAME_PATTERNS)


def _read_sources() -> tuple[list[dict], list[dict]]:
    sources_path = Path(__file__).parent / "doc_sources.json"
    with open(sources_path, encoding="utf-8") as f:
        data = json.load(f)
    return data["auth_req"], data["noauth_req"]


def _remove_db_files(path: Path) -> None:
    for candidate in (path, path.with_name(path.name + ".wal")):
        if candidate.exists():
            candidate.unlink()


def _setup_db(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("INSTALL vss")
    conn.execute("LOAD vss")
    # HNSW indexes on file-backed databases require this option (DuckDB 1.5.x/2.0.x).
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    conn.execute("DROP SEQUENCE IF EXISTS chunk_id_seq")
    conn.execute("DROP TABLE IF EXISTS chunks")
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


def _finalize_index(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    conn.execute("DROP INDEX IF EXISTS chunks_hnsw")
    conn.execute(
        "CREATE INDEX chunks_hnsw ON chunks USING HNSW (embedding)"
        " WITH (metric = 'cosine')"
    )
    conn.execute("CHECKPOINT")


def open_index(
    path: str | Path = DB_PATH, read_only: bool = True
) -> duckdb.DuckDBPyConnection:
    """Open a finished index with vss loaded so HNSW is available."""
    conn = duckdb.connect(str(path), read_only=read_only)
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    return conn


def search(
    conn: duckdb.DuckDBPyConnection, query_embedding: list[float], k: int = 10
) -> list[tuple]:
    """Return the top-k chunks by cosine distance."""
    return conn.execute(
        f"""
        SELECT filename, page_number, chunk_index, chunk_text,
               array_cosine_distance(embedding, ?::FLOAT[{EMBEDDING_DIM}]) AS distance
        FROM chunks
        ORDER BY distance
        LIMIT ?
        """,
        [query_embedding, k],
    ).fetchall()


def _split_at_paragraphs(text: str) -> list[str]:
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    if not paragraphs:
        return [text] if text.strip() else []

    chunks: list[str] = []
    current: list[str] = []

    for para in paragraphs:
        tentative = current + [para]
        if len("\n\n".join(tentative)) > TARGET_CHUNK_CHARS and current:
            chunks.append("\n\n".join(current))
            overlap: list[str] = []
            for p in reversed(current):
                candidate = [p] + overlap
                if len("\n\n".join(candidate)) <= CHUNK_OVERLAP_CHARS:
                    overlap = candidate
                else:
                    break
            current = overlap + [para]
        else:
            current = tentative

    if current:
        chunks.append("\n\n".join(current))

    return chunks or [text]


def _extract_pdf_pages(pdf_path: Path) -> list[dict]:
    try:
        pages = pymupdf4llm.to_markdown(str(pdf_path), page_chunks=True)
    except Exception as exc:
        logger.error(f"Failed to extract {pdf_path.name}: {exc}")
        return []

    result = []
    for page in pages:
        text = page.get("text", "").strip()
        if len(text) < MIN_CHUNK_CHARS:
            logger.debug(f"Skipping near-blank page in {pdf_path.name}")
            continue
        page_num = page.get("metadata", {}).get("page", 0) + 1
        result.append({"page_number": page_num, "text": text})
    return result


def _pdf_to_chunk_records(
    pdf_path: Path, source_desc: str, source_type: str, doc_id: str
) -> list[dict]:
    pages = _extract_pdf_pages(pdf_path)
    if not pages:
        logger.warning(f"No extractable text in {pdf_path.name}")
        return []

    records = []
    for page in pages:
        text = page["text"]
        page_num = page["page_number"]
        sub_chunks = (
            [text] if len(text) <= MAX_CHUNK_CHARS else _split_at_paragraphs(text)
        )
        for chunk_index, chunk_text in enumerate(sub_chunks):
            records.append(
                {
                    "source_path": str(pdf_path.resolve()),
                    "source_desc": source_desc,
                    "source_type": source_type,
                    "doc_id": doc_id,
                    "filename": pdf_path.name,
                    "page_number": page_num,
                    "chunk_index": chunk_index,
                    "chunk_text": chunk_text,
                }
            )
    return records


def _embed_records(model: TextEmbedding, records: list[dict]) -> list[dict]:
    texts = [r["chunk_text"] for r in records]
    for record, emb in zip(records, model.embed(texts), strict=False):
        record["embedding"] = emb.tolist()
    return records


def _insert_records(conn: duckdb.DuckDBPyConnection, records: list[dict]) -> None:
    conn.executemany(
        """
        INSERT INTO chunks (
            source_path, source_desc, source_type, doc_id,
            filename, page_number, chunk_index, chunk_text, embedding
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["source_path"],
                r["source_desc"],
                r["source_type"],
                r["doc_id"],
                r["filename"],
                r["page_number"],
                r["chunk_index"],
                r["chunk_text"],
                r["embedding"],
            )
            for r in records
        ],
    )


def _log_file_timing(t: FileTiming) -> None:
    logger.info(
        f"timing file={t.folder}/{t.filename} status={t.status} chunks={t.chunks} "
        f"hash={t.seconds_hash:.3f}s extract={t.seconds_extract:.3f}s "
        f"embed={t.seconds_embed:.3f}s insert={t.seconds_insert:.3f}s "
        f"total={t.seconds_total:.3f}s"
    )


def _index_folder(
    folder_path: Path,
    source_desc: str,
    source_type: str,
    doc_id: str,
    model: TextEmbedding,
    conn: duckdb.DuckDBPyConnection,
    timings: RunTimings,
) -> int:
    if not folder_path.is_dir():
        logger.warning(f"Folder not found: {folder_path}")
        return 0

    pdf_files = sorted(
        f for f in folder_path.iterdir() if f.is_file() and f.suffix.lower() == ".pdf"
    )
    if not pdf_files:
        logger.warning(f"No PDF files in {folder_path}")
        return 0

    seen_md5s: set[str] = set()
    total = 0
    task = progressbar.add_task(f"[cyan]{source_desc}", total=len(pdf_files))
    for pdf_path in pdf_files:
        progressbar.update(
            task, description=f"[cyan]{source_desc} [dim]{pdf_path.name}"
        )
        timing = FileTiming(folder_path.name, pdf_path.name, "indexed")
        timings.files.append(timing)

        if _is_data_model(pdf_path.name):
            timing.status = "skipped_data_model"
            logger.info(f"Skipping data model: {pdf_path.name}")
            _log_file_timing(timing)
            progressbar.advance(task)
            continue

        start = time.perf_counter()
        md5 = _file_md5(pdf_path)
        timing.seconds_hash = time.perf_counter() - start
        if md5 in seen_md5s:
            timing.status = "skipped_duplicate"
            logger.info(f"Skipping duplicate: {pdf_path.name}")
            _log_file_timing(timing)
            progressbar.advance(task)
            continue
        seen_md5s.add(md5)

        start = time.perf_counter()
        records = _pdf_to_chunk_records(pdf_path, source_desc, source_type, doc_id)
        timing.seconds_extract = time.perf_counter() - start

        if records:
            start = time.perf_counter()
            _embed_records(model, records)
            timing.seconds_embed = time.perf_counter() - start

            start = time.perf_counter()
            _insert_records(conn, records)
            timing.seconds_insert = time.perf_counter() - start

            timing.chunks = len(records)
            total += len(records)
        else:
            timing.status = "no_text"
        _log_file_timing(timing)
        progressbar.advance(task)
    return total


def _write_timing_summary(
    timings: RunTimings, log_path: Path, total_chunks: int
) -> None:
    lines = ["RAG indexing timing summary", ""]
    lines.append("Per-file timings (seconds):")
    lines.append(
        f"{'folder/file':<70} {'status':<20} {'chunks':>7} {'hash':>8} "
        f"{'extract':>9} {'embed':>9} {'insert':>8} {'total':>9}"
    )
    for t in timings.files:
        name = f"{t.folder}/{t.filename}"
        lines.append(
            f"{name:<70} {t.status:<20} {t.chunks:>7} {t.seconds_hash:>8.3f} "
            f"{t.seconds_extract:>9.3f} {t.seconds_embed:>9.3f} "
            f"{t.seconds_insert:>8.3f} {t.seconds_total:>9.3f}"
        )
    lines.append("")
    lines.append("Per-stage timings (seconds):")
    stage_rows = [
        ("setup", timings.stages.get("setup", 0.0)),
        ("model_load", timings.stages.get("model_load", 0.0)),
        ("hash", timings.stage_total("seconds_hash")),
        ("extract", timings.stage_total("seconds_extract")),
        ("embed", timings.stage_total("seconds_embed")),
        ("insert", timings.stage_total("seconds_insert")),
        ("hnsw", timings.stages.get("hnsw", 0.0)),
        ("finalize", timings.stages.get("finalize", 0.0)),
        ("total", timings.stages.get("total", 0.0)),
    ]
    for name, seconds in stage_rows:
        lines.append(f"  {name:<12} {seconds:>10.3f}")
    lines.append("")
    lines.append(
        "Files: "
        f"seen={len(timings.files)} "
        f"indexed={timings.count('indexed')} "
        f"skipped_data_model={timings.count('skipped_data_model')} "
        f"skipped_duplicate={timings.count('skipped_duplicate')} "
        f"no_text={timings.count('no_text')} "
        f"chunks={total_chunks}"
    )
    summary = "\n".join(lines)
    log_path.write_text(summary + "\n", encoding="utf-8")
    for name, seconds in stage_rows:
        logger.info(f"timing stage={name} seconds={seconds:.3f}")
    console.print(summary)
    console.print(f"Timing log written to {log_path.name}")


def index_docs(sources_auth: list[dict], sources_noauth: list[dict]) -> None:
    cwd = Path(os.getcwd())
    db_path = cwd / DB_PATH
    building_path = cwd / DB_BUILDING_PATH
    timing_log = cwd / TIMING_LOG_PATH

    # Persist per-file and per-stage timings even when LOG_LVL hides INFO logs.
    log_sink = logger.add(
        timing_log,
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}",
        mode="w",
        encoding="utf-8",
    )
    timings = RunTimings()
    run_start = time.perf_counter()

    _remove_db_files(building_path)

    conn = duckdb.connect(str(building_path))
    try:
        start = time.perf_counter()
        _setup_db(conn)
        timings.stages["setup"] = time.perf_counter() - start

        console.print("[bold]Loading embedding model...[/bold]")
        start = time.perf_counter()
        model = TextEmbedding(model_name=EMBEDDING_MODEL)
        timings.stages["model_load"] = time.perf_counter() - start

        with progressbar:
            total_sources = 1 + len(sources_noauth)
            sources_task = progressbar.add_task(
                "[bold white]Sources", total=total_sources
            )

            auth_doc_id = ",".join(s["doc_id"] for s in sources_auth)
            auth_chunks = _index_folder(
                cwd / AUTH_FOLDER,
                AUTH_FOLDER,
                "auth",
                auth_doc_id,
                model,
                conn,
                timings,
            )
            progressbar.advance(sources_task)
            logger.info(f"Auth: {auth_chunks} chunks indexed")

            noauth_total = 0
            for source in sources_noauth:
                n = _index_folder(
                    cwd / source["desc"],
                    source["desc"],
                    "noauth",
                    source["doc_id"],
                    model,
                    conn,
                    timings,
                )
                progressbar.advance(sources_task)
                logger.info(f"{source['desc']}: {n} chunks indexed")
                noauth_total += n

        console.print("[bold]Building HNSW index...[/bold]")
        start = time.perf_counter()
        _finalize_index(conn)
        timings.stages["hnsw"] = time.perf_counter() - start

        total = auth_chunks + noauth_total
        start = time.perf_counter()
        conn.close()

        _remove_db_files(db_path)
        building_path.rename(db_path)
        timings.stages["finalize"] = time.perf_counter() - start
        timings.stages["total"] = time.perf_counter() - run_start

        console.print(f"[green]Index complete:[/green] {total} chunks -> {db_path}")
        _write_timing_summary(timings, cwd / TIMING_SUMMARY_PATH, total)
    except Exception:
        timings.stages["total"] = time.perf_counter() - run_start
        logger.critical(f"Indexing failed — partial database at: {building_path}")
        conn.close()
        raise
    finally:
        logger.remove(log_sink)


if __name__ == "__main__":
    _auth, _noauth = _read_sources()
    index_docs(_auth, _noauth)
