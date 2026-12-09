"""sqlite-vec vector helpers for the Memorizer fact database.

Provides transactional vector upserts/deletes, batch backfill sync, and
cosine-similarity neighbor discovery over the ``facts_vec`` virtual table
inside the shared SQLite database.

All operations degrade gracefully when ``sqlite-vec`` or the ONNX embedding
model is unavailable so SQLite memory operations are never disrupted.
"""

import logging
import sqlite3
from pathlib import Path

from cecli.helpers.embeddings import (
    embed_text,
    embed_texts,
    reset_embedder,
    serialize_f32,
)
from cecli.helpers.memory.db import _get_connection, init_db, is_vec_enabled

logger = logging.getLogger(__name__)

_SYNC_BATCH_SIZE = 100


def upsert_fact_vector(
    conn: sqlite3.Connection,
    id_fact: int,
    fact: str,
    vec_enabled: bool = True,
    embedding=None,
) -> bool:
    """Embed *fact* and upsert its vector into ``facts_vec`` on *conn*.

    Does not commit; the caller owns the enclosing transaction. Callers may
    supply a pre-computed *embedding* (``np.ndarray`` or serialized ``bytes``)
    to avoid running ONNX inference while holding a SQLite write lock.

    Args:
        conn: Open SQLite connection participating in the caller's transaction.
        id_fact: SQLite primary key of the fact.
        fact: Fact text to embed and index.
        vec_enabled: Whether ``sqlite-vec`` is active on *conn*.
        embedding: Optional pre-computed embedding array or float32 bytes.

    Returns:
        ``True`` if the vector was upserted, ``False`` otherwise.
    """
    if not vec_enabled or (not fact and embedding is None):
        return False

    try:
        if isinstance(embedding, (bytes, bytearray, memoryview)):
            blob = bytes(embedding)
        else:
            vec = embed_text(fact) if embedding is None else embedding

            if vec is None:
                return False

            blob = serialize_f32(vec)

        conn.execute("DELETE FROM facts_vec WHERE id_fact = ?", (id_fact,))
        conn.execute(
            "INSERT INTO facts_vec (id_fact, embedding) VALUES (?, ?)",
            (id_fact, blob),
        )

        return True
    except Exception:
        logger.debug("Failed to upsert vector for fact #%s", id_fact, exc_info=True)

        return False


def delete_fact_vectors(
    conn: sqlite3.Connection,
    id_facts: list[int],
    vec_enabled: bool = True,
) -> bool:
    """Delete vectors for *id_facts* from ``facts_vec`` on *conn*.

    Does not commit; the caller owns the enclosing transaction.

    Args:
        conn: Open SQLite connection participating in the caller's transaction.
        id_facts: List of SQLite ``id_fact`` values to remove.
        vec_enabled: Whether ``sqlite-vec`` is active on *conn*.

    Returns:
        ``True`` if the delete succeeded (or *id_facts* is empty), ``False``
        otherwise.
    """
    if not id_facts:
        return True

    if not vec_enabled:
        return False

    try:
        placeholders = ",".join("?" for _ in id_facts)
        conn.execute(
            f"DELETE FROM facts_vec WHERE id_fact IN ({placeholders})",
            list(id_facts),
        )

        return True
    except Exception:
        logger.debug("Failed to delete %d fact vector(s)", len(id_facts), exc_info=True)

        return False


def sync_missing_vectors(root: Path | str | None = None) -> int:
    """Backfill ``facts_vec`` for any ``Facts`` rows missing a vector.

    Embeddings are computed before opening the write transaction so the
    SQLite write lock is not held during ONNX inference.

    Args:
        root: Project root used to locate the SQLite database.

    Returns:
        Count of newly indexed fact vectors.
    """
    init_db(root=root)

    if not is_vec_enabled(root):
        return 0

    conn = _get_connection(root)

    try:
        missing = conn.execute("""
            SELECT f.id_fact, f.fact
            FROM Facts f
            LEFT JOIN facts_vec fv ON fv.id_fact = f.id_fact
            WHERE fv.id_fact IS NULL
            ORDER BY f.id_fact ASC
            """).fetchall()

        if not missing:
            return 0

        pairs: list[tuple[int, bytes]] = []

        for start in range(0, len(missing), _SYNC_BATCH_SIZE):
            batch = missing[start : start + _SYNC_BATCH_SIZE]
            texts = [row["fact"] for row in batch]
            vectors = embed_texts(texts)

            if vectors is None:
                return 0

            for row, vec in zip(batch, vectors):
                pairs.append((int(row["id_fact"]), serialize_f32(vec)))

        if not pairs:
            return 0

        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        for fid, blob in pairs:
            cursor.execute("DELETE FROM facts_vec WHERE id_fact = ?", (fid,))
            cursor.execute(
                "INSERT INTO facts_vec (id_fact, embedding) VALUES (?, ?)",
                (fid, blob),
            )

        conn.commit()
        logger.debug("Synced %d missing fact vector(s) into facts_vec", len(pairs))

        return len(pairs)
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        logger.debug("Failed to sync missing fact vectors", exc_info=True)

        return 0


def find_similar_neighbors(
    root: Path | str | None,
    id_facts: list[int],
    facts_by_id: dict[int, str],
    top_k: int = 3,
    max_distance: float = 0.45,
) -> dict[int, list[dict]]:
    """Find near-duplicate or semantically similar neighbors for given facts.

    Args:
        root: Project root used to locate the SQLite database.
        id_facts: List of fact IDs to find neighbors for.
        facts_by_id: Mapping of ``{id_fact: fact_text}``.
        top_k: Maximum number of neighbors per fact (excluding self).
        max_distance: Maximum cosine distance threshold for a neighbor match.

    Returns:
        Mapping ``{id_fact: [{"id_fact": other_id, "distance": float, "similarity": float}]}``.
    """
    if not id_facts or top_k <= 0:
        return {}

    init_db(root=root)

    if not is_vec_enabled(root):
        return {}

    conn = _get_connection(root)

    try:
        facts_count = conn.execute("SELECT COUNT(*) FROM Facts").fetchone()[0]
        vec_count = conn.execute("SELECT COUNT(*) FROM facts_vec").fetchone()[0]

        if vec_count < facts_count:
            sync_missing_vectors(root)
            vec_count = conn.execute("SELECT COUNT(*) FROM facts_vec").fetchone()[0]

        if vec_count <= 1:
            return {}

        fetch_k = min(vec_count, top_k + 1)
        neighbors_map: dict[int, list[dict]] = {}

        for fid in id_facts:
            query_blob = _get_or_embed_fact_blob(conn, fid, facts_by_id.get(fid))

            if query_blob is None:
                continue

            rows = conn.execute(
                """
                SELECT id_fact, distance
                FROM facts_vec
                WHERE embedding MATCH ? AND k = ?
                ORDER BY distance
                """,
                (query_blob, fetch_k),
            ).fetchall()

            neighbors: list[dict] = []

            for row in rows:
                other_id = int(row["id_fact"])

                if other_id == fid:
                    continue

                distance = float(row["distance"])

                if distance > max_distance:
                    continue

                neighbors.append(
                    {
                        "id_fact": other_id,
                        "distance": distance,
                        "similarity": max(0.0, 1.0 - distance),
                    }
                )

                if len(neighbors) >= top_k:
                    break

            neighbors_map[fid] = neighbors

        return neighbors_map
    except Exception:
        logger.debug("Finding similar neighbors failed in sqlite-vec", exc_info=True)

        return {}


def estimate_similarity_threshold(
    root: Path | str | None,
    sample_size: int = 5,
    min_threshold: float = 0.30,
    max_threshold: float = 0.70,
    default_threshold: float = 0.50,
) -> float:
    """Estimate an adaptive cosine-similarity threshold from nearest neighbors.

    Samples up to *sample_size* random vectors from ``facts_vec``, finds each
    fact's closest non-self neighbor, averages those similarities, and clamps
    the result to ``[min_threshold, max_threshold]``. Returns
    *default_threshold* when sqlite-vec is unavailable or fewer than 2 vectors
    exist.
    """
    import random

    init_db(root=root)

    if not is_vec_enabled(root):
        return default_threshold

    conn = _get_connection(root)

    try:
        rows = conn.execute("SELECT id_fact FROM facts_vec").fetchall()
        all_ids = [int(row["id_fact"]) for row in rows]

        if len(all_ids) < 2:
            return default_threshold

        sampled_ids = random.sample(all_ids, min(sample_size, len(all_ids)))
        similarities: list[float] = []

        for fid in sampled_ids:
            blob_row = conn.execute(
                "SELECT embedding FROM facts_vec WHERE id_fact = ?",
                (fid,),
            ).fetchone()

            if blob_row is None or blob_row["embedding"] is None:
                continue

            knn_rows = conn.execute(
                """
                SELECT id_fact, distance
                FROM facts_vec
                WHERE embedding MATCH ? AND k = 2
                ORDER BY distance
                """,
                (bytes(blob_row["embedding"]),),
            ).fetchall()

            for knn_row in knn_rows:
                if int(knn_row["id_fact"]) == fid:
                    continue

                similarities.append(max(0.0, 1.0 - float(knn_row["distance"])))
                break

        if not similarities:
            return default_threshold

        avg_similarity = sum(similarities) / len(similarities)

        return max(min_threshold, min(max_threshold, avg_similarity))
    except Exception:
        logger.debug("Adaptive similarity threshold estimation failed", exc_info=True)

        return default_threshold


def reset_cache() -> None:
    """Reset the shared embedding model cache (primarily for tests)."""
    try:
        reset_embedder()
    except Exception:
        logger.debug("Failed to reset embedder cache", exc_info=True)


def _get_or_embed_fact_blob(
    conn: sqlite3.Connection,
    id_fact: int,
    fact_text: str | None,
) -> bytes | None:
    """Fetch the stored embedding blob for *id_fact*, or embed *fact_text*."""
    row = conn.execute(
        "SELECT embedding FROM facts_vec WHERE id_fact = ?",
        (id_fact,),
    ).fetchone()

    if row is not None and row["embedding"] is not None:
        return bytes(row["embedding"])

    if not fact_text:
        return None

    vec = embed_text(fact_text)

    if vec is None:
        return None

    return serialize_f32(vec)
