"""Print the latest indexing runs from a RAG index without changing it."""

import argparse
from pathlib import Path

import duckdb
from rag_schema import SchemaError, check_schema_supported


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return n


def render_status(db_path: Path, limit: int = 10) -> str:
    """Return metadata and the most recent ingestion runs, newest first."""
    if not db_path.exists():
        raise SystemExit(f"Index not found: {db_path}")
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        try:
            version = check_schema_supported(conn)
        except SchemaError as exc:
            raise SystemExit(str(exc)) from exc
        if version == 1:
            raise SystemExit(
                "Found an index built by app v1.4.0 (index schema v1); run "
                "python -m source.rag_indexer --migrate first"
            )
        if version is None:
            raise SystemExit(f"Database has no RAG index schema: {db_path}")
        meta = dict(conn.execute("SELECT key, value FROM index_meta").fetchall())
        docs = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        rows = conn.execute(
            """
            SELECT started_at, mode, status, docs_added, docs_changed,
                   docs_removed, docs_unchanged, chunks_embedded, chunks_reused
            FROM ingestion_runs
            ORDER BY started_at DESC, rowid DESC
            LIMIT ?
            """,
            [limit],
        ).fetchall()
    finally:
        conn.close()

    lines = [
        f"RAG index: {db_path}",
        f"  index_schema_version={meta.get('schema_version')} "
        f"model={meta.get('model_name')} "
        f"dim={meta.get('embedding_dim')} indexes_dirty={meta.get('indexes_dirty')}",
        f"  documents={docs} chunks={chunks}",
        "",
        f"Latest runs (up to {limit}, newest first):",
        f"{'started':<20} {'mode':<12} {'status':<12} {'added':>6} "
        f"{'changed':>7} {'removed':>7} {'unchanged':>9} "
        f"{'embedded':>8} {'reused':>8}",
    ]
    for row in rows:
        started = row[0].strftime("%Y-%m-%d %H:%M:%S") if row[0] else "-"
        counts = ["-" if v is None else str(v) for v in row[3:]]
        lines.append(
            f"{started:<20} {row[1] or '-':<12} {row[2]:<12} {counts[0]:>6} "
            f"{counts[1]:>7} {counts[2]:>7} {counts[3]:>9} "
            f"{counts[4]:>8} {counts[5]:>8}"
        )
    if not rows:
        lines.append("(no runs recorded)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m source.rag_status",
        description="Show the latest RAG indexing runs (read-only).",
    )
    parser.add_argument("--db", default="rag_index.duckdb", help="index file")
    parser.add_argument(
        "--limit", type=_positive, default=10, help="number of runs to show"
    )
    args = parser.parse_args(argv)
    print(render_status(Path(args.db), args.limit))


if __name__ == "__main__":
    main()
