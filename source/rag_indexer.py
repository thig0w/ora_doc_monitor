import json
import os
from pathlib import Path

import duckdb
import pymupdf4llm
from fastembed import TextEmbedding
from interface import console, logger, progressbar

DB_PATH = "rag_index.duckdb"
DB_BUILDING_PATH = "rag_index_building.duckdb"
AUTH_FOLDER = "func_docs"
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384
MIN_CHUNK_CHARS = 50
MAX_CHUNK_CHARS = 1500
TARGET_CHUNK_CHARS = 1000
CHUNK_OVERLAP_CHARS = 200


def _read_sources() -> tuple[list[dict], list[dict]]:
    sources_path = Path(__file__).parent / "doc_sources.json"
    with open(sources_path, encoding="utf-8") as f:
        data = json.load(f)
    return data["auth_req"], data["noauth_req"]


def _setup_db(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("INSTALL vss")
    conn.execute("LOAD vss")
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
    conn.execute(
        "CREATE INDEX chunks_hnsw ON chunks USING HNSW (embedding)"
        " WITH (metric = 'cosine')"
    )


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


def _index_folder(
    folder_path: Path,
    source_desc: str,
    source_type: str,
    doc_id: str,
    model: TextEmbedding,
    conn: duckdb.DuckDBPyConnection,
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

    total = 0
    task = progressbar.add_task(f"[cyan]{source_desc}", total=len(pdf_files))
    for pdf_path in pdf_files:
        records = _pdf_to_chunk_records(pdf_path, source_desc, source_type, doc_id)
        if records:
            _embed_records(model, records)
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
            total += len(records)
        progressbar.advance(task)
    return total


def index_docs(sources_auth: list[dict], sources_noauth: list[dict]) -> None:
    cwd = Path(os.getcwd())
    db_path = cwd / DB_PATH
    building_path = cwd / DB_BUILDING_PATH

    if building_path.exists():
        building_path.unlink()

    conn = duckdb.connect(str(building_path))
    try:
        _setup_db(conn)

        console.print("[bold]Loading embedding model...[/bold]")
        model = TextEmbedding(model_name=EMBEDDING_MODEL)

        with progressbar:
            total_sources = 1 + len(sources_noauth)
            sources_task = progressbar.add_task(
                "[bold white]Sources", total=total_sources
            )

            auth_doc_id = ",".join(s["doc_id"] for s in sources_auth)
            auth_chunks = _index_folder(
                cwd / AUTH_FOLDER, AUTH_FOLDER, "auth", auth_doc_id, model, conn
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
                )
                progressbar.advance(sources_task)
                logger.info(f"{source['desc']}: {n} chunks indexed")
                noauth_total += n

        console.print("[bold]Building HNSW index...[/bold]")
        _finalize_index(conn)

        total = auth_chunks + noauth_total
        conn.close()

        if db_path.exists():
            db_path.unlink()
        building_path.rename(db_path)

        console.print(f"[green]Index complete:[/green] {total} chunks → {db_path}")
    except Exception:
        logger.critical(f"Indexing failed — partial database at: {building_path}")
        conn.close()
        raise


if __name__ == "__main__":
    _auth, _noauth = _read_sources()
    index_docs(_auth, _noauth)
