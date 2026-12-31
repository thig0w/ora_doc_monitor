"""Embedding cache lookup and checkpointed batch embedding."""

from collections.abc import Callable

import duckdb
import numpy as np
from interface import logger

# Chunks embedded per checkpoint. Each batch is committed to embedding_cache.
EMBED_CHECKPOINT_BATCH = 256

# Test hook: called as hook(kind, count) after each committed cache batch
# ("batch") and after each committed document ("document"). Used by tests to
# simulate an interrupted run.
checkpoint_hook: Callable[[str, int], None] | None = None


def notify(kind: str, count: int) -> None:
    if checkpoint_hook is not None:
        checkpoint_hook(kind, count)


def lookup_cached(
    conn: duckdb.DuckDBPyConnection,
    hashes: list[str],
    model_name: str,
    dim: int,
) -> dict[str, np.ndarray]:
    """Return cached embeddings for the given chunk hashes and model."""
    wanted = sorted(set(hashes))
    if not wanted:
        return {}
    found: dict[str, np.ndarray] = {}
    step = 5000
    for i in range(0, len(wanted), step):
        part = wanted[i : i + step]
        placeholders = ", ".join("?" for _ in part)
        rows = conn.execute(
            f"""
            SELECT chunk_hash, embedding FROM embedding_cache
            WHERE model_name = ? AND dim = ? AND chunk_hash IN ({placeholders})
            """,
            [model_name, dim, *part],
        ).fetchall()
        for chunk_hash, emb in rows:
            found[chunk_hash] = np.asarray(emb, dtype=np.float32)
    return found


def store_cached(
    conn: duckdb.DuckDBPyConnection,
    items: list[tuple[str, np.ndarray]],
    model_name: str,
    dim: int,
) -> None:
    """Insert embeddings into the cache and commit (checkpoint)."""
    if not items:
        return
    conn.executemany(
        """
        INSERT OR REPLACE INTO embedding_cache (chunk_hash, model_name, dim, embedding)
        VALUES (?, ?, ?, ?)
        """,
        [
            (h, model_name, dim, np.asarray(v, dtype=np.float32).tolist())
            for h, v in items
        ],
    )


def embed_with_cache(
    ri,
    conn: duckdb.DuckDBPyConnection,
    records: list[dict],
    batch_size: int | None = None,
) -> tuple[np.ndarray, int, int]:
    """Return (embeddings aligned with records, embedded count, reused count).

    Chunks whose hash is cached for the current model and dimension reuse the
    cached vector. Identical hashes within the run are embedded once. Misses
    are embedded in batches, and each finished batch is written to
    embedding_cache and committed, so an interrupted run keeps them.
    """
    if batch_size is None:
        batch_size = EMBED_CHECKPOINT_BATCH
    dim = ri.EMBEDDING_DIM
    model_name = ri.EMBEDDING_MODEL
    n = len(records)
    out = np.empty((n, dim), dtype=np.float32)
    if n == 0:
        return out, 0, 0

    hashes = [r["chunk_hash"] for r in records]
    cached = lookup_cached(conn, hashes, model_name, dim)

    # Unique misses, in order of first appearance.
    miss_texts: dict[str, str] = {}
    for r in records:
        h = r["chunk_hash"]
        if h not in cached and h not in miss_texts:
            miss_texts[h] = r["chunk_text"]

    miss_hashes = list(miss_texts)
    embedded = 0
    for batches, start in enumerate(range(0, len(miss_hashes), batch_size), start=1):
        batch = miss_hashes[start : start + batch_size]
        vectors = ri._embed_texts([miss_texts[h] for h in batch])
        items = []
        for h, vec in zip(batch, vectors, strict=True):
            cached[h] = np.asarray(vec, dtype=np.float32)
            items.append((h, cached[h]))
        store_cached(conn, items, model_name, dim)
        embedded += len(batch)
        logger.info(
            f"embedding checkpoint batch={batches} embedded={embedded} "
            f"of={len(miss_hashes)}"
        )
        notify("batch", batches)

    for i, h in enumerate(hashes):
        out[i] = cached[h]
    reused = n - embedded
    return out, embedded, reused
