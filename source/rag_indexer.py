import argparse
import hashlib
import json
import os
import resource
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import duckdb
import numpy as np
import pyarrow as pa
import pymupdf
from interface import console, logger
from rag_cache import embed_with_cache
from rag_incremental import IncrementalStats, index_incremental, summary_lines
from rag_schema import (
    DOC_STATUS_DUPLICATE,
    DOC_STATUS_EXCLUDED,
    DOC_STATUS_INDEXED,
    DOC_STATUS_NO_TEXT,
    DocumentInfo,
    check_schema_supported,
    chunk_hash,
    create_schema_v2,
    file_sha256,
    file_stat,
    fill_embedding_cache,
    insert_document_pages,
    migrate_index_file,
    record_run,
    table_exists,
    upsert_documents,
)

DB_PATH = "rag_index.duckdb"
DB_BUILDING_PATH = "rag_index_building.duckdb"
TIMING_LOG_PATH = "rag_index_timing.log"
TIMING_SUMMARY_PATH = "rag_index_timing_summary.log"
AUTH_FOLDER = "func_docs"
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384
MIN_CHUNK_CHARS = 50

# Token-based chunking (tokens counted with the embedding model tokenizer).
TARGET_CHUNK_TOKENS = 350
MAX_CHUNK_TOKENS = 450
CHUNK_OVERLAP_TOKENS = 50

# Embedding: small batches of chunks sorted by length, data-parallel workers.
EMBED_BATCH_SIZE = 32
EMBED_PARALLEL_MIN_CHUNKS = 32

# "text": plain PyMuPDF text plus find_tables() on pages with tables (default).
# "markdown": legacy pymupdf4llm layout extraction.
EXTRACTOR = os.getenv("RAG_EXTRACTOR", "text").strip().lower()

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
    pages: int = 0
    table_pages: int = 0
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
    peak_rss_mb: float = 0.0

    def stage_total(self, attr: str) -> float:
        return sum(getattr(f, attr) for f in self.files)

    def count(self, status: str) -> int:
        return sum(1 for f in self.files if f.status == status)


def _peak_rss_mb() -> float:
    """Peak RSS of this process and its finished children, in MB."""
    self_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    child_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux reports it in kilobytes.
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
    return max(self_rss, child_rss) / divisor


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
    create_schema_v2(conn, EMBEDDING_DIM, EMBEDDING_MODEL, EXTRACTOR)


def _finalize_index(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("LOAD vss")
    conn.execute("SET hnsw_enable_experimental_persistence = true")
    conn.execute("DROP INDEX IF EXISTS chunks_hnsw")
    conn.execute(
        "CREATE INDEX chunks_hnsw ON chunks USING HNSW (embedding)"
        " WITH (metric = 'cosine')"
    )
    conn.execute("CHECKPOINT")


def _build_fts_index(conn: duckdb.DuckDBPyConnection) -> None:
    try:
        conn.execute("INSTALL fts")
        conn.execute("LOAD fts")
        conn.execute(
            "PRAGMA create_fts_index('chunks', 'id', 'chunk_text', "
            "stemmer = 'english', overwrite = 1)"
        )
    except Exception as exc:  # full-text search is optional for the vector index
        logger.warning(f"FTS index not created: {exc}")


def open_index(
    path: str | Path = DB_PATH, read_only: bool = True
) -> duckdb.DuckDBPyConnection:
    """Open a finished index with vss loaded so HNSW is available."""
    conn = duckdb.connect(str(path), read_only=read_only)
    try:
        conn.execute("LOAD vss")
        conn.execute("SET hnsw_enable_experimental_persistence = true")
        check_schema_supported(conn)
    except Exception:
        conn.close()
        raise
    return conn


def migrate_index(path: str | Path = DB_PATH, base_dir: str | Path | None = None):
    """Migrate an index built by app v1.4.0 (index schema v1) to index schema v2.

    The migration is done in place.

    Does nothing if the index is already using index schema v2. Never recomputes
    embeddings: the cache is seeded from the stored vectors.
    """
    return migrate_index_file(
        path,
        EMBEDDING_MODEL,
        EMBEDDING_DIM,
        Path(base_dir) if base_dir is not None else None,
    )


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


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

_TOKENIZER = None


def _get_tokenizer():
    """Tokenizer of the embedding model, without loading the ONNX weights."""
    global _TOKENIZER
    if _TOKENIZER is None:
        from fastembed import TextEmbedding
        from tokenizers import Tokenizer

        model = TextEmbedding(model_name=EMBEDDING_MODEL, lazy_load=True)
        model_dir = Path(model.model._model_dir)
        tok_path = model_dir / "tokenizer.json"
        if not tok_path.exists():
            found = sorted(model_dir.rglob("tokenizer.json"))
            if not found:
                raise FileNotFoundError(f"tokenizer.json not found in {model_dir}")
            tok_path = found[0]
        tok = Tokenizer.from_file(str(tok_path))
        tok.no_truncation()
        tok.no_padding()
        _TOKENIZER = tok
    return _TOKENIZER


def count_tokens(text: str) -> int:
    return len(_get_tokenizer().encode(text, add_special_tokens=False).ids)


# ---------------------------------------------------------------------------
# Table extraction
# ---------------------------------------------------------------------------


def _clean_cell(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("<br>", " ")
    return " ".join(text.split()).replace("|", "\\|")


def table_to_rows(table) -> list[list[str]]:
    """Extract a table into logical rows and columns.

    find_tables() often reports merged cells as extra spacer columns and wrapped
    lines as extra rows. Cells are regrouped by their horizontal span, and rows
    that only cover part of the table width (or overlap the previous row) are
    treated as wrapped continuations.
    """
    raw = table.extract()
    tb = pymupdf.Rect(table.bbox)
    width = tb.width or 1.0
    logical: list[list[tuple[float, float, str]]] = []
    prev_bbox = None
    for row_obj, values in zip(table.rows, raw, strict=False):
        items = []
        for cell, value in zip(row_obj.cells, values, strict=False):
            text = _clean_cell(value)
            if text and cell is not None:
                items.append((cell[0], cell[2], text))
        if not items:
            continue
        rb = pymupdf.Rect(row_obj.bbox)
        overlap = 0.0
        if prev_bbox is not None:
            overlap = min(rb.y1, prev_bbox.y1) - max(rb.y0, prev_bbox.y0)
        continuation = bool(logical) and (
            rb.width < 0.97 * width or (rb.height > 0 and overlap > 0.5 * rb.height)
        )
        if not continuation:
            prev_bbox = rb
        if continuation:
            logical[-1].extend(items)
        else:
            logical.append(items)
    if not logical:
        return []

    spans = sorted(
        {(round(x0, 1), round(x1, 1)) for row in logical for x0, x1, _ in row}
    )
    columns: list[list[float]] = []
    for x0, x1 in spans:
        for col in columns:
            overlap = min(col[1], x1) - max(col[0], x0)
            if overlap > 0.5 * min(col[1] - col[0], x1 - x0):
                col[0] = min(col[0], x0)
                col[1] = max(col[1], x1)
                break
        else:
            columns.append([x0, x1])
    columns.sort()

    def col_index(x0: float, x1: float) -> int:
        cx = (x0 + x1) / 2
        best, best_d = 0, float("inf")
        for k, (c0, c1) in enumerate(columns):
            if c0 - 1 <= cx <= c1 + 1:
                return k
            d = min(abs(cx - c0), abs(cx - c1))
            if d < best_d:
                best, best_d = k, d
        return best

    rows = []
    for items in logical:
        row = [""] * len(columns)
        for x0, x1, text in sorted(items, key=lambda it: it[0]):
            k = col_index(x0, x1)
            row[k] = (row[k] + " " + text).strip()
        rows.append(row)
    return rows


def rows_to_markdown(rows: list[list[str]]) -> tuple[str, list[str]]:
    """Return (header markdown, body row lines) for a table."""
    if not rows:
        return "", []
    header = rows[0]
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    body = ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines), body


def _find_page_tables(page) -> list:
    try:
        tables = page.find_tables().tables
    except Exception as exc:
        logger.debug(f"find_tables failed on page {page.number + 1}: {exc}")
        return []
    kept = []
    for t in tables:
        rows = table_to_rows(t)
        # Single-column "tables" are usually boxed paragraphs; keep them as text.
        if len(rows) >= 2 and len(rows[0]) >= 2:
            kept.append((t, rows))
    return kept


def _text_outside_tables(page, bboxes: list) -> list[tuple[float, float, dict]]:
    """Text blocks whose area is mostly outside every table bbox."""
    blocks = []
    for b in page.get_text("blocks"):
        x0, y0, x1, y1, text, _no, btype = b[:7]
        if btype != 0:
            continue
        rect = pymupdf.Rect(x0, y0, x1, y1)
        area = rect.get_area()
        inside = False
        for tb in bboxes:
            inter = rect & tb
            if area > 0 and inter.get_area() > 0.5 * area:
                inside = True
                break
            if area == 0 and rect.intersects(tb):
                inside = True
                break
        if inside:
            continue
        text = text.strip()
        if text:
            blocks.append((y0, x0, {"type": "text", "text": text}))
    return blocks


def _extract_page_blocks_text(page) -> tuple[list[dict], bool]:
    tables = _find_page_tables(page)
    if not tables:
        text = page.get_text("text").strip()
        return ([{"type": "text", "text": text}] if text else []), False

    items = _text_outside_tables(page, [pymupdf.Rect(t.bbox) for t, _ in tables])
    for t, rows in tables:
        header, body = rows_to_markdown(rows)
        items.append(
            (t.bbox[1], t.bbox[0], {"type": "table", "header": header, "rows": body})
        )
    items.sort(key=lambda it: (round(it[0]), it[1]))
    return [it[2] for it in items], True


def _extract_pdf_pages(pdf_path: Path) -> tuple[list[dict], int]:
    """Return (pages, table_page_count). Each page has number and blocks."""
    pages: list[dict] = []
    table_pages = 0
    try:
        if EXTRACTOR == "markdown":
            import pymupdf4llm

            for page in pymupdf4llm.to_markdown(str(pdf_path), page_chunks=True):
                text = page.get("text", "").strip()
                if len(text) < MIN_CHUNK_CHARS:
                    continue
                num = page.get("metadata", {}).get("page", 0) + 1
                pages.append(
                    {"page_number": num, "blocks": [{"type": "text", "text": text}]}
                )
            return pages, 0

        with pymupdf.open(pdf_path) as doc:
            for page in doc:
                blocks, has_table = _extract_page_blocks_text(page)
                chars = sum(
                    len(b["text"])
                    if b["type"] == "text"
                    else len(b["header"]) + sum(len(r) for r in b["rows"])
                    for b in blocks
                )
                if chars < MIN_CHUNK_CHARS:
                    continue
                table_pages += int(has_table)
                pages.append({"page_number": page.number + 1, "blocks": blocks})
    except Exception as exc:
        logger.error(f"Failed to extract {pdf_path.name}: {exc}")
        return [], 0
    return pages, table_pages


# ---------------------------------------------------------------------------
# Token-based chunking
# ---------------------------------------------------------------------------


def _split_long_text(text: str, limit: int) -> list[str]:
    """Split text longer than limit tokens into pieces within the limit."""
    if count_tokens(text) <= limit:
        return [text]
    pieces: list[str] = []
    # Prefer line breaks, then words.
    units = [u for u in text.split("\n") if u.strip()]
    if len(units) == 1:
        units = text.split()
        joiner = " "
    else:
        joiner = "\n"
    current: list[str] = []
    for unit in units:
        if count_tokens(unit) > limit:
            if current:
                pieces.append(joiner.join(current))
                current = []
            words = unit.split()
            buf: list[str] = []
            for w in words:
                if buf and count_tokens(" ".join(buf + [w])) > limit:
                    pieces.append(" ".join(buf))
                    buf = [w]
                else:
                    buf.append(w)
            if buf:
                pieces.append(" ".join(buf))
            continue
        if current and count_tokens(joiner.join(current + [unit])) > limit:
            pieces.append(joiner.join(current))
            current = [unit]
        else:
            current.append(unit)
    if current:
        pieces.append(joiner.join(current))
    return pieces


def _overlap_tail(text: str) -> str:
    """Return the trailing part of a text chunk of about CHUNK_OVERLAP_TOKENS."""
    words = text.split()
    tail: list[str] = []
    for w in reversed(words):
        if count_tokens(" ".join([w] + tail)) > CHUNK_OVERLAP_TOKENS:
            break
        tail.insert(0, w)
    return " ".join(tail)


def chunk_page(blocks: list[dict]) -> list[str]:
    """Chunk one page into pieces of at most MAX_CHUNK_TOKENS tokens.

    Tables are rendered as Markdown rows. When a table continues in the next
    chunk, the table header is repeated at the top of that chunk.
    """
    chunks: list[str] = []
    current: list[str] = []
    current_tokens = 0
    # Header of the table currently being written, if the chunk ends mid-table.

    def flush(carry_overlap: bool) -> None:
        nonlocal current, current_tokens
        if current:
            chunks.append("\n".join(current).strip())
        tail = ""
        joined = "\n".join(current)
        # Only carry prose overlap; never duplicate trailing table rows.
        if carry_overlap and current and "|---|" not in joined:
            tail = _overlap_tail(joined)
        current = [tail] if tail else []
        current_tokens = count_tokens(tail) if tail else 0

    for block in blocks:
        if block["type"] == "text":
            for para in _split_long_text(block["text"], MAX_CHUNK_TOKENS):
                ptok = count_tokens(para)
                if current and current_tokens + ptok > TARGET_CHUNK_TOKENS:
                    flush(carry_overlap=True)
                    if current_tokens + ptok > MAX_CHUNK_TOKENS:
                        current, current_tokens = [], 0
                current.append(para)
                current_tokens += ptok
            continue

        header = block["header"]
        rows = block["rows"]
        if not header:
            continue
        htok = count_tokens(header)
        # Start the table in the current chunk if header + first row fits.
        first_row_tokens = count_tokens(rows[0]) if rows else 0
        if current and current_tokens + htok + first_row_tokens > TARGET_CHUNK_TOKENS:
            flush(carry_overlap=False)
        current.append(header)
        current_tokens += htok
        row_limit = max(MAX_CHUNK_TOKENS - htok - 2, 50)
        split_rows: list[str] = []
        for row in rows:
            split_rows.extend(_split_long_text(row, row_limit))
        for row in split_rows:
            rtok = count_tokens(row)
            if current_tokens + rtok > MAX_CHUNK_TOKENS and current_tokens > htok:
                # Continue the table in a new chunk, repeating the header.
                chunks.append("\n".join(current).strip())
                current = [header]
                current_tokens = htok
            current.append(row)
            current_tokens += rtok

    if current:
        text = "\n".join(current).strip()
        if text:
            chunks.append(text)
    return [c for c in chunks if c]


def _pdf_to_chunk_records(
    pdf_path: Path,
    source_desc: str,
    source_type: str,
    doc_id: str,
    rel_path: str,
) -> tuple[list[dict], list[dict], int]:
    pages, table_pages = _extract_pdf_pages(pdf_path)
    records = []
    for page in pages:
        for chunk_index, chunk_text in enumerate(chunk_page(page["blocks"])):
            records.append(
                {
                    "source_path": rel_path,
                    "source_desc": source_desc,
                    "source_type": source_type,
                    "doc_id": doc_id,
                    "filename": pdf_path.name,
                    "page_number": page["page_number"],
                    "chunk_index": chunk_index,
                    "chunk_text": chunk_text,
                    "doc_key": rel_path,
                    "chunk_hash": chunk_hash(chunk_text),
                    "token_count": count_tokens(chunk_text),
                }
            )
    return records, pages, table_pages


def _page_text(blocks: list[dict]) -> str:
    """Plain rendering of the extracted blocks of one page."""
    parts = []
    for block in blocks:
        if block["type"] == "text":
            parts.append(block["text"])
        else:
            parts.append("\n".join([block["header"], *block["rows"]]))
    return "\n\n".join(parts)


def _page_rows(doc_key: str, pages: list[dict]) -> list[tuple[str, int, str, str]]:
    """Rows for document_pages: (doc_key, page_number, blocks_json, text)."""
    return [
        (
            doc_key,
            page["page_number"],
            json.dumps(page["blocks"], ensure_ascii=False),
            _page_text(page["blocks"]),
        )
        for page in pages
    ]


def _extract_job(args: tuple) -> tuple:
    pdf_path, source_desc, source_type, doc_id, rel_path = args
    start = time.perf_counter()
    records, pages, table_pages = _pdf_to_chunk_records(
        Path(pdf_path), source_desc, source_type, doc_id, rel_path
    )
    return records, pages, table_pages, time.perf_counter() - start


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


def _embed_workers() -> int:
    env = os.getenv("RAG_EMBED_WORKERS")
    if env:
        return max(1, int(env))
    return max(1, os.cpu_count() or 1)


def _embed_texts(texts: list[str]) -> np.ndarray:
    from fastembed import TextEmbedding

    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    sorted_texts = [texts[i] for i in order]
    workers = _embed_workers()
    model = TextEmbedding(model_name=EMBEDDING_MODEL)
    if workers > 1 and len(texts) >= EMBED_PARALLEL_MIN_CHUNKS:
        vectors = list(
            model.embed(sorted_texts, batch_size=EMBED_BATCH_SIZE, parallel=workers)
        )
    else:
        vectors = list(model.embed(sorted_texts, batch_size=EMBED_BATCH_SIZE))
    out = np.empty((len(texts), EMBEDDING_DIM), dtype=np.float32)
    for pos, vec in zip(order, vectors, strict=True):
        out[pos] = np.asarray(vec, dtype=np.float32)
    return out


# ---------------------------------------------------------------------------
# Inventory, logging
# ---------------------------------------------------------------------------


def _log_file_timing(t: FileTiming) -> None:
    logger.info(
        f"timing file={t.folder}/{t.filename} status={t.status} chunks={t.chunks} "
        f"pages={t.pages} table_pages={t.table_pages} "
        f"hash={t.seconds_hash:.3f}s extract={t.seconds_extract:.3f}s "
        f"embed={t.seconds_embed:.3f}s insert={t.seconds_insert:.3f}s "
        f"total={t.seconds_total:.3f}s"
    )


def _relative_path(path: Path, cwd: Path) -> str:
    try:
        return path.resolve().relative_to(cwd.resolve()).as_posix()
    except ValueError:
        return f"{path.parent.name}/{path.name}"


def _doc_info(
    pdf_path: Path,
    cwd: Path,
    source_desc: str,
    source_type: str,
    doc_id: str,
    status: str,
    with_hash: bool,
) -> DocumentInfo:
    size, mtime_ns = file_stat(pdf_path)
    return DocumentInfo(
        doc_key=_relative_path(pdf_path, cwd),
        source_desc=source_desc,
        source_type=source_type,
        doc_id=doc_id,
        filename=pdf_path.name,
        status=status,
        file_hash=file_sha256(pdf_path) if with_hash else None,
        file_size=size,
        file_mtime_ns=mtime_ns,
        extractor=EXTRACTOR if status == DOC_STATUS_INDEXED else None,
    )


def _collect_files(
    cwd: Path,
    sources_auth: list[dict],
    sources_noauth: list[dict],
    timings: RunTimings,
    documents: list[DocumentInfo] | None = None,
) -> list[tuple]:
    folders = [
        (
            cwd / AUTH_FOLDER,
            AUTH_FOLDER,
            "auth",
            ",".join(s["doc_id"] for s in sources_auth),
        )
    ]
    for source in sources_noauth:
        folders.append(
            (cwd / source["desc"], source["desc"], "noauth", source["doc_id"])
        )

    jobs = []
    for folder_path, source_desc, source_type, doc_id in folders:
        if not folder_path.is_dir():
            logger.warning(f"Folder not found: {folder_path}")
            continue
        pdf_files = sorted(
            f
            for f in folder_path.iterdir()
            if f.is_file() and f.suffix.lower() == ".pdf"
        )
        if not pdf_files:
            logger.warning(f"No PDF files in {folder_path}")
            continue
        seen_md5s: dict[str, str] = {}
        for pdf_path in pdf_files:
            timing = FileTiming(folder_path.name, pdf_path.name, "indexed")
            timings.files.append(timing)
            if _is_data_model(pdf_path.name):
                timing.status = "skipped_data_model"
                logger.info(f"Skipping data model: {pdf_path.name}")
                _log_file_timing(timing)
                if documents is not None:
                    documents.append(
                        _doc_info(
                            pdf_path,
                            cwd,
                            source_desc,
                            source_type,
                            doc_id,
                            DOC_STATUS_EXCLUDED,
                            with_hash=False,
                        )
                    )
                continue
            start = time.perf_counter()
            md5 = _file_md5(pdf_path)
            timing.seconds_hash = time.perf_counter() - start
            if md5 in seen_md5s:
                timing.status = "skipped_duplicate"
                logger.info(f"Skipping duplicate: {pdf_path.name}")
                _log_file_timing(timing)
                if documents is not None:
                    info = _doc_info(
                        pdf_path,
                        cwd,
                        source_desc,
                        source_type,
                        doc_id,
                        DOC_STATUS_DUPLICATE,
                        with_hash=True,
                    )
                    info.duplicate_of = seen_md5s[md5]
                    documents.append(info)
                continue
            rel_path = _relative_path(pdf_path, cwd)
            seen_md5s[md5] = rel_path
            if documents is not None:
                documents.append(
                    _doc_info(
                        pdf_path,
                        cwd,
                        source_desc,
                        source_type,
                        doc_id,
                        DOC_STATUS_INDEXED,
                        with_hash=True,
                    )
                )
            jobs.append(
                (
                    timing,
                    (
                        str(pdf_path),
                        source_desc,
                        source_type,
                        doc_id,
                        rel_path,
                    ),
                )
            )
    return jobs


def _extract_workers() -> int:
    env = os.getenv("RAG_EXTRACT_WORKERS")
    if env:
        return max(1, int(env))
    return max(1, min(os.cpu_count() or 1, 8))


def _write_timing_summary(
    timings: RunTimings,
    log_path: Path,
    total_chunks: int,
    stats: IncrementalStats | None = None,
    mode: str = "rebuild",
) -> None:
    lines = ["RAG indexing timing summary", ""]
    lines.append(f"Extractor: {EXTRACTOR}")
    lines.append("")
    lines.append("Per-file timings (seconds):")
    lines.append(
        f"{'folder/file':<70} {'status':<20} {'chunks':>7} {'pages':>6} {'tblpg':>6} "
        f"{'hash':>8} {'extract':>9} {'total':>9}"
    )
    for t in timings.files:
        name = f"{t.folder}/{t.filename}"
        lines.append(
            f"{name:<70} {t.status:<20} {t.chunks:>7} {t.pages:>6} {t.table_pages:>6} "
            f"{t.seconds_hash:>8.3f} {t.seconds_extract:>9.3f} {t.seconds_total:>9.3f}"
        )
    lines.append("")
    lines.append("Per-stage timings (seconds):")
    stage_rows = [
        ("setup", timings.stages.get("setup", 0.0)),
        ("inventory", timings.stages.get("inventory", 0.0)),
        ("extract", timings.stages.get("extract", 0.0)),
        ("model_load", timings.stages.get("model_load", 0.0)),
        ("embed", timings.stages.get("embed", 0.0)),
        ("insert", timings.stages.get("insert", 0.0)),
        ("hnsw", timings.stages.get("hnsw", 0.0)),
        ("fts", timings.stages.get("fts", 0.0)),
        ("finalize", timings.stages.get("finalize", 0.0)),
        ("total", timings.stages.get("total", 0.0)),
    ]
    for name, seconds in stage_rows:
        lines.append(f"  {name:<12} {seconds:>10.3f}")
    embed_s = timings.stages.get("embed", 0.0)
    if embed_s > 0:
        lines.append(f"  embed throughput: {total_chunks / embed_s:.2f} chunks/s")
    lines.append(f"  peak RSS (MB): {timings.peak_rss_mb:.0f}")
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
    if stats is not None:
        counts = summary_lines(stats, mode=mode, include_timings=False)
        lines.extend(["", *counts])
        for line in counts:
            logger.info(line)
    summary = "\n".join(lines)
    log_path.write_text(summary + "\n", encoding="utf-8")
    for name, seconds in stage_rows:
        logger.info(f"timing stage={name} seconds={seconds:.3f}")
    console.print(summary)
    console.print(f"Timing log written to {log_path.name}")


def _bulk_insert(
    conn: duckdb.DuckDBPyConnection,
    records: list[dict],
    embeddings: np.ndarray,
    transactional: bool = True,
) -> None:
    if not records:
        return
    table = pa.table(
        {
            "source_path": pa.array([r["source_path"] for r in records]),
            "source_desc": pa.array([r["source_desc"] for r in records]),
            "source_type": pa.array([r["source_type"] for r in records]),
            "doc_id": pa.array([r["doc_id"] for r in records]),
            "filename": pa.array([r["filename"] for r in records]),
            "page_number": pa.array(
                [r["page_number"] for r in records], type=pa.int32()
            ),
            "chunk_index": pa.array(
                [r["chunk_index"] for r in records], type=pa.int32()
            ),
            "chunk_text": pa.array([r["chunk_text"] for r in records]),
            "doc_key": pa.array([r["doc_key"] for r in records]),
            "chunk_hash": pa.array([r["chunk_hash"] for r in records]),
            "token_count": pa.array(
                [r["token_count"] for r in records], type=pa.int32()
            ),
            "embedding": pa.FixedSizeListArray.from_arrays(
                pa.array(
                    np.ascontiguousarray(embeddings).reshape(-1), type=pa.float32()
                ),
                EMBEDDING_DIM,
            ),
        }
    )
    conn.register("chunks_arrow", table)
    try:
        if transactional:
            conn.execute("BEGIN TRANSACTION")
        conn.execute(
            """
            INSERT INTO chunks (
                source_path, source_desc, source_type, doc_id,
                filename, page_number, chunk_index, chunk_text, embedding,
                doc_key, chunk_hash, token_count
            )
            SELECT source_path, source_desc, source_type, doc_id,
                   filename, page_number, chunk_index, chunk_text, embedding,
                   doc_key, chunk_hash, token_count
            FROM chunks_arrow
            """
        )
        if transactional:
            conn.execute("COMMIT")
    except Exception:
        if transactional:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.unregister("chunks_arrow")


def _rebuild_stats(db_path: Path, documents: list[DocumentInfo]) -> IncrementalStats:
    """Compare a full build with the index it replaces, for reporting only."""
    stats = IncrementalStats(docs_seen=len(documents))
    previous: dict[str, tuple] = {}
    previous_chunks: dict[str, int] = {}
    if db_path.exists():
        old = duckdb.connect(str(db_path), read_only=True)
        try:
            if table_exists(old, "documents"):
                previous = {
                    r[0]: r[1:]
                    for r in old.execute(
                        "SELECT doc_key, file_hash, status, duplicate_of, extractor "
                        "FROM documents"
                    ).fetchall()
                }
                previous_chunks = dict(
                    old.execute(
                        "SELECT doc_key, count(*) FROM chunks GROUP BY doc_key"
                    ).fetchall()
                )
        finally:
            old.close()
    for d in documents:
        if d.status in (DOC_STATUS_EXCLUDED, DOC_STATUS_DUPLICATE):
            stats.docs_skipped += 1
        prev = previous.get(d.doc_key)
        if prev is None:
            stats.docs_added += 1
            continue
        file_hash, status, duplicate_of, extractor = prev
        if (file_hash, status, duplicate_of) != (
            d.file_hash,
            d.status,
            d.duplicate_of,
        ) or (
            d.status == DOC_STATUS_INDEXED
            and extractor is not None
            and extractor != d.extractor
        ):
            stats.docs_changed += 1
            stats.chunks_deleted += previous_chunks.get(d.doc_key, 0)
        else:
            stats.docs_unchanged += 1
    current = {d.doc_key for d in documents}
    for doc_key in previous.keys() - current:
        stats.docs_removed += 1
        stats.chunks_deleted += previous_chunks.get(doc_key, 0)
    return stats


def index_docs(
    sources_auth: list[dict], sources_noauth: list[dict]
) -> IncrementalStats:
    cwd = Path(os.getcwd())
    db_path = cwd / DB_PATH
    building_path = cwd / DB_BUILDING_PATH
    timing_log = cwd / TIMING_LOG_PATH

    log_sink = logger.add(
        timing_log,
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}",
        mode="w",
        encoding="utf-8",
    )
    timings = RunTimings()
    run_start = time.perf_counter()
    run_started_at = datetime.now()

    _refuse_newer_schema(db_path)
    first_build = not db_path.exists()
    cache_sources, saved_building = _cache_sources(db_path, building_path)
    _remove_db_files(building_path)

    conn = duckdb.connect(str(building_path))
    try:
        start = time.perf_counter()
        _setup_db(conn)
        _import_cached_embeddings(conn, cache_sources)
        if saved_building is not None:
            _remove_db_files(saved_building)
        timings.stages["setup"] = time.perf_counter() - start

        start = time.perf_counter()
        documents: list[DocumentInfo] = []
        jobs = _collect_files(cwd, sources_auth, sources_noauth, timings, documents)
        docs_by_key = {d.doc_key: d for d in documents}
        timings.stages["inventory"] = time.perf_counter() - start

        console.print(f"[bold]Extracting {len(jobs)} PDFs ({EXTRACTOR})...[/bold]")
        start = time.perf_counter()
        workers = _extract_workers()
        results: list[tuple] = []
        if workers > 1 and len(jobs) > 1:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                results = list(
                    pool.map(_extract_job, [j for _, j in jobs], chunksize=1)
                )
        else:
            results = [_extract_job(j) for _, j in jobs]
        records: list[dict] = []
        page_rows: list[tuple[str, int, str, str]] = []
        for (timing, job), (recs, pages, table_pages, secs) in zip(
            jobs, results, strict=True
        ):
            timing.seconds_extract = secs
            timing.pages = len(pages)
            timing.table_pages = table_pages
            timing.chunks = len(recs)
            doc = docs_by_key.get(job[4])
            if doc is not None:
                doc.page_count = len(pages)
                doc.chunk_count = len(recs)
            if not recs:
                timing.status = "no_text"
                logger.warning(f"No extractable text in {timing.filename}")
                if doc is not None:
                    doc.status = DOC_STATUS_NO_TEXT
            records.extend(recs)
            page_rows.extend(_page_rows(job[4], pages))
        timings.stages["extract"] = time.perf_counter() - start

        start = time.perf_counter()
        embeddings, chunks_embedded, chunks_reused = embed_with_cache(
            sys.modules[__name__], conn, records
        )
        timings.stages["embed"] = time.perf_counter() - start
        timings.stages["model_load"] = 0.0
        console.print(
            f"Embeddings: {chunks_embedded} computed, {chunks_reused} reused from cache"
        )

        start = time.perf_counter()
        _bulk_insert(conn, records, embeddings)
        insert_document_pages(conn, page_rows)
        stats = _rebuild_stats(db_path, documents)
        stats.extracted_docs = sorted(job[4] for _, job in jobs)
        stats.chunks_written = len(records)
        stats.chunks_embedded = chunks_embedded
        stats.chunks_reused = chunks_reused
        run_id = record_run(
            conn,
            "rebuild",
            "success",
            EMBEDDING_MODEL,
            run_started_at,
            docs_seen=stats.docs_seen,
            docs_added=stats.docs_added,
            docs_changed=stats.docs_changed,
            docs_removed=stats.docs_removed,
            docs_unchanged=stats.docs_unchanged,
            docs_skipped=stats.docs_skipped,
            chunks_written=len(records),
            chunks_embedded=chunks_embedded,
            chunks_reused=chunks_reused,
        )
        upsert_documents(conn, documents, run_id)
        fill_embedding_cache(conn, EMBEDDING_MODEL, EMBEDDING_DIM)
        timings.stages["insert"] = time.perf_counter() - start

        for timing, _ in jobs:
            _log_file_timing(timing)

        console.print("[bold]Building HNSW index...[/bold]")
        start = time.perf_counter()
        _finalize_index(conn)
        timings.stages["hnsw"] = time.perf_counter() - start

        start = time.perf_counter()
        _build_fts_index(conn)
        timings.stages["fts"] = time.perf_counter() - start

        start = time.perf_counter()
        conn.close()
        _remove_db_files(db_path)
        building_path.rename(db_path)
        timings.stages["finalize"] = time.perf_counter() - start
        timings.stages["total"] = time.perf_counter() - run_start
        timings.peak_rss_mb = _peak_rss_mb()

        console.print(
            f"[green]Index complete:[/green] {len(records)} chunks -> {db_path}"
        )
        stats.stages = {
            name: timings.stages[name]
            for name in (
                "setup",
                "inventory",
                "extract",
                "model_load",
                "embed",
                "insert",
                "hnsw",
                "fts",
                "finalize",
                "total",
            )
        }
        _write_timing_summary(
            timings,
            cwd / TIMING_SUMMARY_PATH,
            len(records),
            stats=stats,
            mode="initial build" if first_build else "rebuild",
        )
        return stats
    except Exception:
        timings.stages["total"] = time.perf_counter() - run_start
        logger.critical(f"Indexing failed — partial database at: {building_path}")
        conn.close()
        if saved_building is not None:
            _remove_db_files(saved_building)
        raise
    finally:
        logger.remove(log_sink)


def _cache_sources(
    db_path: Path, building_path: Path
) -> tuple[list[Path], Path | None]:
    """Existing databases whose embedding_cache a rebuild can reuse.

    A v1.4.0 index (index schema v1) is migrated in place first so its
    stored vectors seed the cache. A leftover building database from an interrupted
    rebuild keeps the
    batches it had checkpointed.
    """
    sources: list[Path] = []
    saved_building: Path | None = None
    if db_path.exists():
        conn = duckdb.connect(str(db_path), read_only=True)
        try:
            version = check_schema_supported(conn)
        finally:
            conn.close()
        if version == 1:
            console.print(
                "[bold]Migrating v1.4.0 index (index schema v1) to index schema v2 "
                "before rebuild...[/bold]"
            )
            migrate_index(db_path)
            version = 2
        if version == 2:
            sources.append(db_path)
    if building_path.exists():
        # Copy it aside: the building file is recreated right afterwards.
        saved_building = building_path.with_name(
            building_path.stem + ".cache_source.duckdb"
        )
        _remove_db_files(saved_building)
        shutil.copy(building_path, saved_building)
        wal = building_path.with_name(building_path.name + ".wal")
        if wal.exists():
            shutil.copy(wal, saved_building.with_name(saved_building.name + ".wal"))
        sources.append(saved_building)
    return sources, saved_building


def _import_cached_embeddings(
    conn: duckdb.DuckDBPyConnection, sources: list[Path]
) -> None:
    """Copy embedding_cache rows from earlier databases into this build."""
    for i, source in enumerate(sources):
        alias = f"cache_src_{i}"
        try:
            escaped = source.resolve().as_posix().replace("'", "''")
            conn.execute(f"ATTACH '{escaped}' AS {alias} (READ_ONLY)")
            conn.execute(
                f"""
                INSERT INTO embedding_cache (chunk_hash, model_name, dim, embedding)
                SELECT s.chunk_hash, s.model_name, s.dim, s.embedding
                FROM {alias}.embedding_cache s
                WHERE NOT EXISTS (
                    SELECT 1 FROM embedding_cache c
                    WHERE c.chunk_hash = s.chunk_hash
                      AND c.model_name = s.model_name
                      AND c.dim = s.dim
                )
                """
            )
            conn.execute(f"DETACH {alias}")
        except Exception as exc:
            logger.warning(f"Embedding cache not imported from {source.name}: {exc}")
    row = conn.execute("SELECT count(*) FROM embedding_cache").fetchone()
    if sources:
        logger.info(f"embedding cache imported rows={row[0]}")


def _refuse_newer_schema(db_path: Path) -> None:
    """Stop before rebuilding if the existing index needs newer code."""
    if not db_path.exists():
        return
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        check_schema_supported(conn)
    finally:
        conn.close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m source.rag_indexer",
        description=(
            "Update the RAG vector index from the downloaded doc folders. "
            "By default only new, changed and removed documents are processed."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--rebuild",
        action="store_true",
        help="drop the existing index and rebuild it from all documents",
    )
    mode.add_argument(
        "--migrate",
        action="store_true",
        help=(
            "migrate an existing v1.4.0 index (index schema v1) to index schema v2 in "
            "place, "
            "without rebuilding or recomputing embeddings"
        ),
    )
    parser.add_argument(
        "--db",
        default=DB_PATH,
        help="index file for --migrate (default: rag_index.duckdb)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> IncrementalStats | None:
    args = _parse_args(argv)
    if args.migrate:
        db_path = Path(args.db)
        if not db_path.exists():
            raise SystemExit(f"Index not found: {db_path}")
        result = migrate_index(db_path)
        if result.migrated:
            console.print(
                f"[green]Migrated[/green] {db_path} to index schema v2: "
                f"{result.chunks} chunks, {result.documents} documents, "
                f"{result.cache_rows} cached embeddings, "
                f"{result.seconds:.2f}s"
            )
        else:
            console.print(
                f"{db_path} is already using index schema v{result.to_version}; "
                "nothing to migrate"
            )
        return None
    _auth, _noauth = _read_sources()
    if args.rebuild:
        index_docs(_auth, _noauth)
        return None
    return index_incremental(sys.modules[__name__], _auth, _noauth)


if __name__ == "__main__":
    main()
