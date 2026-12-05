"""High-level utilities for the Memorizer sub-agent.

Public API
----------

- ``add_fact(coder, fact=..., tags=[...], score=1.0)`` – insert a fact
- ``remove_facts(coder, id_facts=[...])`` – delete facts by id
- ``search_facts(coder, words=..., tags=..., limit=20, query=..., mode="hybrid")``
  – hybrid FTS5 + semantic search over the fact store
- ``touch_facts(coder, id_facts=[...], score_boost=0.1)`` – record fact access
- ``get_facts_by_ids(coder, id_facts=[...])`` – fetch full fact records by id
- ``sample_facts(coder, limit=25, ...)`` – balanced corpus sample with neighbors
- ``get_top_facts_by_topic(coder, ...)`` – top facts grouped by tag
- ``sync_vector_store(coder)`` – backfill sqlite-vec from SQLite
- ``recent_tags(coder, limit=100)`` – most recently used tags + total count
- ``invoke_memorizer(coder, additional_context=..., force=False)`` – fire the
  memorizer sub-agent with current context
- ``find_relevant_memories_for_observation(coder, observation_text, ...)`` –
  retrieve candidate memories relevant to a runtime observation
- ``inject_memory_facts(coder, id_facts, ...)`` – attach facts to target coder
- ``invoke_memorizer_for_injection(coder, observation_text, candidates)`` –
  spawn memorizer in runtime injection mode
"""

import logging
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from cecli.helpers.embeddings import embed_text, serialize_f32
from cecli.helpers.memory import vector_store
from cecli.helpers.memory.db import (
    _ensure_tags,
    _get_connection,
    _link_fact_tags,
    init_db,
    is_vec_enabled,
)

logger = logging.getLogger(__name__)

_RRF_K = 60
_MAX_FACT_SCORE = 10.0

_ONLY_ACCESSED_FILTER_SQL = (
    "(f.window_access_count >= 1 OR f.access_count >= 1"
    " OR EXISTS ("
    "     SELECT 1 FROM FactTags ft2"
    "     JOIN Tags t2 ON t2.id_tag = ft2.id_tag"
    "     WHERE ft2.id_fact = f.id_fact AND t2.tag = 'failures'"
    "))"
)


def add_fact(
    coder,
    fact: str,
    tags: Optional[list[str]] = None,
    score: float = 1.0,
) -> int:
    """Insert a fact with optional tags and score.  Returns the new fact id.

    Writes to SQLite and upserts the fact vector into ``facts_vec`` within
    the same ``BEGIN IMMEDIATE`` transaction.

    Args:
        coder: The active Coder instance (used to locate the project root).
        fact: The textual fact to store.
        tags: Optional list of tag strings to associate with the fact.
        score: Initial relevance/importance score (default ``1.0``).

    Returns:
        The ``id_fact`` primary key of the newly inserted row.
    """
    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    tags = tags or []
    date_str = datetime.now(timezone.utc).isoformat()
    vec_enabled = is_vec_enabled(coder.root)
    vec = None

    if vec_enabled and fact:
        try:
            vec = embed_text(fact)
        except Exception:
            logger.debug("Failed to embed fact prior to insert", exc_info=True)

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        cursor.execute(
            "INSERT INTO Facts (date, fact, score) VALUES (?, ?, ?)",
            (date_str, fact, float(score)),
        )
        id_fact = cursor.lastrowid

        if tags:
            tag_ids = _ensure_tags(cursor, tags)
            _link_fact_tags(cursor, id_fact, tags, tag_ids)

        if vec is not None:
            vector_store.upsert_fact_vector(
                conn,
                id_fact,
                fact,
                vec_enabled=vec_enabled,
                embedding=vec,
            )
        conn.commit()

        logger.debug("Added fact #%d with %d tag(s)", id_fact, len(tags))
    except sqlite3.OperationalError:
        conn.rollback()

        raise

    return id_fact


def remove_facts(coder, id_facts: list[int]) -> int:
    """Delete facts by their primary keys from SQLite and ``facts_vec``.

    Also cleans up orphaned FactTags rows explicitly for hygiene, all within
    the same ``BEGIN IMMEDIATE`` transaction.

    Args:
        coder: The active Coder instance (used to locate the project root).
        id_facts: List of ``id_fact`` values to delete.

    Returns:
        Number of rows deleted from the Facts table.
    """
    if not id_facts:
        return 0

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    vec_enabled = is_vec_enabled(coder.root)

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        placeholders = ",".join("?" for _ in id_facts)

        cursor.execute(
            f"DELETE FROM FactTags WHERE id_fact IN ({placeholders})",
            id_facts,
        )

        vector_store.delete_fact_vectors(conn, id_facts, vec_enabled=vec_enabled)

        cursor.execute(
            f"DELETE FROM Facts WHERE id_fact IN ({placeholders})",
            id_facts,
        )

        deleted = cursor.rowcount
        conn.commit()

        logger.debug("Removed %d fact(s)", deleted)
    except sqlite3.OperationalError:
        conn.rollback()

        raise

    return deleted


def search_facts(
    coder,
    words: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    limit: int = 20,
    query: Optional[str] = None,
    mode: str = "hybrid",
) -> list[dict]:
    """Search facts using keyword (FTS5), semantic (sqlite-vec), or hybrid RRF.

    Backward-compatible with ``search_facts(coder, words=[...], tags=...)``.

    Args:
        coder: The active Coder instance (used to locate the project root).
        words: Optional list of keyword search terms.
        tags: Optional tag filter.  If provided, only facts that have at
            least one of these tags are returned.
        limit: Maximum number of results (default 20).
        query: Optional natural-language query string.
        mode: Search mode: ``"keyword"``, ``"semantic"``, or ``"hybrid"``.

    Returns:
        A list of dicts with keys ``id_fact``, ``fact``, ``date``, ``tags``,
        ``score``, ``access_count``, and optional ``similarity``.
    """
    if limit <= 0:
        return []

    init_db(root=coder.root)

    cleaned_words = [w.strip() for w in words or [] if w and w.strip()]
    cleaned_query = (query or "").strip()

    if not cleaned_words and not cleaned_query:
        if tags:
            return _fetch_facts_by_tags(coder, tags=tags, limit=limit)

        return []

    fts_words = cleaned_words if cleaned_words else _tokenize_query(cleaned_query)
    fts_query = _build_fts_query(fts_words)
    semantic_query = cleaned_query if cleaned_query else " ".join(cleaned_words)

    if mode in ("hybrid", "semantic") and is_vec_enabled(coder.root) and semantic_query:
        _ensure_vector_store_synced(coder)
        query_vec = embed_text(semantic_query)

        if query_vec is not None:
            query_blob = serialize_f32(query_vec)

            if mode == "hybrid" and fts_query:
                hybrid_hits = _hybrid_rrf_search(
                    coder,
                    fts_query=fts_query,
                    query_blob=query_blob,
                    tags=tags,
                    limit=limit,
                )

                if hybrid_hits is not None:
                    return hybrid_hits
            else:
                semantic_hits = _semantic_sql_search(
                    coder,
                    query_blob=query_blob,
                    tags=tags,
                    limit=limit,
                )

                if semantic_hits is not None:
                    return semantic_hits

    if not fts_words:
        return []

    fts_ids = _fts_search_ids(coder, words=fts_words, tags=tags, limit=limit)

    return get_facts_by_ids(coder, fts_ids)


def touch_facts(
    coder,
    id_facts: list[int],
    score_boost: float = 0.05,
) -> int:
    """Increment access windows, update timestamps, and boost scores.

    Score is capped at ``10.0``.

    Args:
        coder: The active Coder instance.
        id_facts: List of ``id_fact`` values to touch.
        score_boost: Amount to add to each fact's score (default ``0.05``).

    Returns:
        Number of rows updated in SQLite.
    """
    if not id_facts:
        return 0

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        placeholders = ",".join("?" for _ in id_facts)
        cursor.execute(
            f"""
            UPDATE Facts
            SET access_count = access_count + 1,
                window_access_count = window_access_count + 1,
                first_accessed = COALESCE(first_accessed, ?),
                last_accessed = ?,
                score = MIN(?, score + ?)
            WHERE id_fact IN ({placeholders})
            """,
            [now_iso, now_iso, _MAX_FACT_SCORE, float(score_boost)] + list(id_facts),
        )
        updated = cursor.rowcount
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        raise

    return updated


def decay_stale_fact_scores(
    coder,
    stale_after_days: float = 7.0,
    decay_factor: float = 0.9,
    min_score: float = 0.1,
    min_interval_hours: float = 3.5,
) -> int:
    """Decay the scores of stale, unaccessed facts.

    Throttled through ``MemoryMeta['last_decay_at']`` (default once per 3.5 hours)
    inside the write transaction so repeated or concurrent maintenance passes
    cannot double-decay. Returns the number of rows whose score was lowered.
    """
    init_db(root=coder.root)

    now = datetime.now(timezone.utc)
    cutoff_iso = (now - timedelta(days=stale_after_days)).isoformat()
    conn = _get_connection(root=coder.root)

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        if min_interval_hours > 0:
            row = cursor.execute(
                "SELECT value FROM MemoryMeta WHERE key = ?",
                ("last_decay_at",),
            ).fetchone()
            last_decay = row["value"] if row is not None else None

            if last_decay:
                last_dt: Optional[datetime] = None

                try:
                    last_dt = datetime.fromisoformat(last_decay)
                except ValueError:
                    last_dt = None

                if last_dt is not None:
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)

                    if (now - last_dt).total_seconds() < min_interval_hours * 3600:
                        conn.rollback()
                        return 0

        cursor.execute(
            """
            UPDATE Facts
            SET score = MAX(?, score * ?)
            WHERE COALESCE(last_accessed, date) <= ? AND score > ?
            """,
            (float(min_score), float(decay_factor), cutoff_iso, float(min_score)),
        )
        updated = cursor.rowcount
        cursor.execute(
            "INSERT OR REPLACE INTO MemoryMeta (key, value) VALUES (?, ?)",
            ("last_decay_at", now.isoformat()),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        raise

    return updated


def mark_facts_reviewed(coder, id_facts: list[int]) -> int:
    """Stamp ``last_reviewed`` on each fact in *id_facts*."""
    if not id_facts:
        return 0

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        placeholders = ",".join("?" for _ in id_facts)
        cursor.execute(
            f"UPDATE Facts SET last_reviewed = ? WHERE id_fact IN ({placeholders})",
            [now_iso] + list(id_facts),
        )
        updated = cursor.rowcount
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        raise

    return updated


def reset_fact_access_tracking(coder, id_facts: list[int]) -> int:
    """Reset the review watermark and access window, keeping lifetime counts."""

    if not id_facts:
        return 0

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        placeholders = ",".join("?" for _ in id_facts)
        cursor.execute(
            f"""
            UPDATE Facts
            SET last_reviewed = ?,
                window_access_count = 0,
                first_accessed = NULL
            WHERE id_fact IN ({placeholders})
            """,
            [now_iso] + list(id_facts),
        )
        updated = cursor.rowcount
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()

        raise

    return updated


def clear_injected_memory_facts(coder) -> None:
    """Forget active injected memory facts (used by ``/clear`` and ``/reset``)."""

    coder._injected_memory_facts = []
    coder._injected_memory_ids = set()

    if hasattr(coder, "_pending_reviewed_fact_ids"):
        coder._pending_reviewed_fact_ids = []


def get_facts_by_ids(coder, id_facts: list[int]) -> list[dict]:
    """Fetch full fact dicts from SQLite, preserving the input ID order.

    Args:
        coder: The active Coder instance.
        id_facts: Ordered list of ``id_fact`` values to fetch.

    Returns:
        List of dicts with keys ``id_fact``, ``fact``, ``date``, ``tags``,
        ``score``, ``access_count``.
    """
    if not id_facts:
        return []

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()

    unique_ids = list(dict.fromkeys(id_facts))
    placeholders = ",".join("?" for _ in unique_ids)

    cursor.execute(
        f"""
        SELECT f.id_fact, f.fact, f.date, f.score, f.access_count,
               f.last_accessed, f.last_reviewed, f.first_accessed,
               f.window_access_count,
               GROUP_CONCAT(t.tag, ',') AS tags
        FROM Facts f
        LEFT JOIN FactTags ft ON ft.id_fact = f.id_fact
        LEFT JOIN Tags t ON t.id_tag = ft.id_tag
        WHERE f.id_fact IN ({placeholders})
        GROUP BY f.id_fact
        """,
        unique_ids,
    )

    by_id: dict[int, dict] = {}

    for row in cursor.fetchall():
        by_id[row["id_fact"]] = _row_to_fact_dict(row)

    return [by_id[fid] for fid in unique_ids if fid in by_id]


def sample_facts(
    coder,
    limit: int = 25,
    tags: Optional[list[str]] = None,
    include_similar: bool = True,
    max_distance: float = 0.45,
) -> list[dict]:
    """Sample a balanced subset of facts across the corpus.

    Selects roughly 1/3 oldest, 1/3 newest, and 1/3 random from the remaining
    facts.  When *include_similar* is ``True``, attaches sqlite-vec semantic
    neighbors under the ``similar_facts`` key on each returned dict.

    Args:
        coder: The active Coder instance.
        limit: Maximum number of facts to sample (default 25).
        tags: Optional list of tags to restrict the candidate pool.
        include_similar: Whether to attach near-duplicate neighbors from sqlite-vec.
        max_distance: Maximum cosine distance for neighbor matches.

    Returns:
        List of fact dicts (with optional ``similar_facts`` list).
    """
    if limit <= 0:
        return []

    decay_stale_fact_scores(coder)

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()

    if tags:
        tag_placeholders = ",".join("?" for _ in tags)
        cursor.execute(
            f"""
            SELECT DISTINCT f.id_fact, f.score
            FROM Facts f
            JOIN FactTags ft ON ft.id_fact = f.id_fact
            JOIN Tags t ON t.id_tag = ft.id_tag
            WHERE t.tag IN ({tag_placeholders})
            ORDER BY f.id_fact ASC
            """,
            list(tags),
        )
    else:
        cursor.execute("SELECT id_fact, score FROM Facts ORDER BY id_fact ASC")

    rows = cursor.fetchall()
    all_ids = [row["id_fact"] for row in rows]
    score_by_id = {row["id_fact"]: float(row["score"]) for row in rows}

    if not all_ids:
        return []

    if len(all_ids) <= limit:
        selected_ids = all_ids
    else:
        oldest_n = limit // 3
        newest_n = limit // 3
        random_n = limit - oldest_n - newest_n

        oldest = sorted(all_ids, key=lambda fid: (score_by_id.get(fid, 0.0), fid))[:oldest_n]
        newest = all_ids[-newest_n:] if newest_n > 0 else []
        excluded = set(oldest) | set(newest)
        middle = [fid for fid in all_ids if fid not in excluded]
        sampled_random = random.sample(middle, min(random_n, len(middle)))

        selected_ids = oldest + sampled_random + newest

    facts = get_facts_by_ids(coder, selected_ids)

    if include_similar and facts:
        _ensure_vector_store_synced(coder)
        facts_by_id = {f["id_fact"]: f["fact"] for f in facts}
        neighbors_map = vector_store.find_similar_neighbors(
            coder.root,
            id_facts=[f["id_fact"] for f in facts],
            facts_by_id=facts_by_id,
            top_k=3,
            max_distance=max_distance,
        )

        neighbor_ids: list[int] = []

        for neighbor_list in neighbors_map.values():
            for neighbor in neighbor_list:
                neighbor_ids.append(neighbor["id_fact"])

        neighbor_facts = {f["id_fact"]: f for f in get_facts_by_ids(coder, neighbor_ids)}

        for fact_item in facts:
            similar_list: list[dict] = []

            for neighbor in neighbors_map.get(fact_item["id_fact"], []):
                detail = neighbor_facts.get(neighbor["id_fact"])

                if detail is not None:
                    similar_list.append(
                        {
                            "id_fact": detail["id_fact"],
                            "fact": detail["fact"],
                            "similarity": neighbor["similarity"],
                            "tags": detail["tags"],
                        }
                    )

            fact_item["similar_facts"] = similar_list

    return facts


def get_top_facts_by_topic(
    coder,
    per_topic: int = 5,
    only_unreviewed: bool = False,
    only_accessed: bool = False,
    use_frequency_filter: bool = False,
    top_limit: int = 25,
    track_pending: bool = False,
) -> dict[str, list[dict]]:
    """Group facts by tag topic, ranked by score or access frequency.

    Topics are ordered by most recent activity and fact count. Within each
    topic facts are ordered by ``score DESC, date DESC``; with
    *use_frequency_filter* all matching facts are ranked by access frequency
    before per-topic truncation.

    Args:
        coder: The active Coder instance.
        per_topic: Maximum facts to return per topic (default 5).
        only_unreviewed: Only consider facts not reviewed since their last access.
        only_accessed: Require at least one access (``failures`` exempt).
        use_frequency_filter: Rank candidates by accesses per day when True.
        top_limit: Maximum facts kept when frequency filtering (default 25).
        track_pending: When True, union returned IDs into
            ``coder._pending_reviewed_fact_ids`` for post-run review marking.

    Returns:
        Dict mapping ``tag_name -> list[fact_dict]``.
    """
    if per_topic <= 0:
        return {}

    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()

    conditions = ["1 = 1"]
    params: list = []

    if only_unreviewed:
        conditions.append(
            "(f.last_reviewed IS NULL OR"
            " (f.last_accessed IS NOT NULL AND f.last_accessed > f.last_reviewed))"
        )

    if only_accessed:
        conditions.append(_ONLY_ACCESSED_FILTER_SQL)

    now = datetime.now(timezone.utc)
    grouped: dict[str, list[dict]] = {}

    if use_frequency_filter:
        cursor.execute(
            f"""
            SELECT DISTINCT f.id_fact
            FROM Facts f
            JOIN FactTags ft ON ft.id_fact = f.id_fact
            JOIN Tags t ON t.id_tag = ft.id_tag
            WHERE {" AND ".join(conditions)}
            """,
            params,
        )

        candidate_ids = [row["id_fact"] for row in cursor.fetchall()]

        if not candidate_ids:
            return {}

        candidates = get_facts_by_ids(coder, candidate_ids)

        for fact in candidates:
            _attach_access_frequency(fact, now)

        selected = _select_frequent_facts(candidates, top_limit)
        grouped = _group_facts_by_topic(selected, per_topic)
    else:
        cursor.execute(
            f"""
            SELECT t.tag
            FROM Facts f
            JOIN FactTags ft ON ft.id_fact = f.id_fact
            JOIN Tags t ON t.id_tag = ft.id_tag
            WHERE {" AND ".join(conditions)}
            GROUP BY t.tag
            ORDER BY MAX(f.date) DESC, COUNT(f.id_fact) DESC
            """,
            params,
        )

        topics = [row["tag"] for row in cursor.fetchall()]

        if not topics:
            return {}

        for topic in topics:
            topic_conditions = ["t.tag = ?"]
            topic_params: list = [topic]

            if only_unreviewed:
                topic_conditions.append(
                    "(f.last_reviewed IS NULL OR"
                    " (f.last_accessed IS NOT NULL AND f.last_accessed > f.last_reviewed))"
                )

            if only_accessed:
                topic_conditions.append(_ONLY_ACCESSED_FILTER_SQL)

            topic_params.append(per_topic)

            cursor.execute(
                f"""
                SELECT f.id_fact
                FROM Facts f
                JOIN FactTags ft ON ft.id_fact = f.id_fact
                JOIN Tags t ON t.id_tag = ft.id_tag
                WHERE {" AND ".join(topic_conditions)}
                ORDER BY f.score DESC, f.date DESC
                LIMIT ?
                """,
                topic_params,
            )

            topic_ids = [row["id_fact"] for row in cursor.fetchall()]

            if topic_ids:
                grouped[topic] = get_facts_by_ids(coder, topic_ids)

        seen_facts: dict[int, dict] = {}

        for facts in grouped.values():
            for fact in facts:
                seen_facts.setdefault(fact["id_fact"], fact)

        for fact in seen_facts.values():
            _attach_access_frequency(fact, now)

    if track_pending:
        returned_ids = {fact["id_fact"] for facts in grouped.values() for fact in facts}
        existing_ids = set(getattr(coder, "_pending_reviewed_fact_ids", None) or [])
        coder._pending_reviewed_fact_ids = sorted(existing_ids | returned_ids)

    return grouped


def sync_vector_store(coder) -> int:
    """Backfill ``facts_vec`` for any SQLite facts missing a vector.

    Args:
        coder: The active Coder instance.

    Returns:
        Number of newly indexed facts in ``facts_vec``.
    """
    init_db(root=coder.root)

    return vector_store.sync_missing_vectors(coder.root)


def recent_tags(coder, limit: int = 100) -> dict:
    """Return the most recently used tags plus the total tag count.

    Tags are deduplicated and ordered by the recency of the most recent
    fact they are attached to (facts sorted by ``id_fact`` descending),
    then truncated to *limit* entries.

    Args:
        coder: The active Coder instance (used to locate the project root).
        limit: Maximum number of recent tags to return (default 100).

    Returns:
        A dict with keys ``tags`` (list of tag strings, most recent first)
        and ``total`` (int count of all distinct tags in the store).
    """
    init_db(root=coder.root)

    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT t.tag
        FROM Facts f
        JOIN FactTags ft ON ft.id_fact = f.id_fact
        JOIN Tags t ON t.id_tag = ft.id_tag
        GROUP BY t.tag
        ORDER BY MAX(f.id_fact) DESC
        LIMIT ?
        """,
        (limit,),
    )

    tags = [row["tag"] for row in cursor.fetchall()]

    cursor.execute("SELECT COUNT(*) AS total FROM Tags")

    total = cursor.fetchone()["total"]

    return {"tags": tags, "total": total}


def find_relevant_memories_for_observation(
    coder,
    observation_text: str,
    limit: int = 5,
    min_similarity: Optional[float] = None,
) -> list[dict]:
    """Find candidate facts relevant to a runtime observation.

    Excludes facts already recorded in ``coder._injected_memory_ids`` and
    filters semantic hits by *min_similarity* (retaining FTS-only matches
    when sqlite-vec is unavailable). When *min_similarity* is ``None``,
    estimates an adaptive threshold from random nearest-neighbor distances
    clamped to ``[0.30, 0.70]``.

    Args:
        coder: The active Coder instance.
        observation_text: Observation text to match against stored facts.
        limit: Maximum number of candidate facts to return (default 5).
        min_similarity: Optional explicit cosine similarity threshold.

    Returns:
        List of candidate fact dicts.
    """
    if not observation_text or not observation_text.strip() or limit <= 0:
        return []

    candidates = search_facts(
        coder,
        query=observation_text,
        limit=limit * 2,
        mode="hybrid",
    )

    if not candidates:
        return []

    threshold = (
        vector_store.estimate_similarity_threshold(coder.root)
        if min_similarity is None
        else float(min_similarity)
    )
    injected_ids = getattr(coder, "_injected_memory_ids", None) or set()
    filtered: list[dict] = []

    for fact_item in candidates:
        if fact_item["id_fact"] in injected_ids:
            continue

        if "similarity" in fact_item and fact_item["similarity"] < threshold:
            continue

        filtered.append(fact_item)

        if len(filtered) >= limit:
            break

    return filtered


def inject_memory_facts(
    coder,
    id_facts: list[int],
    reason: str = "",
    max_active: int = 25,
) -> list[dict]:
    """Inject selected memory facts onto the target coder for active context.

    Resolves the primary/parent coder, deduplicates against
    ``_injected_memory_ids``, appends to ``_injected_memory_facts`` (trimming
    oldest entries beyond *max_active*), and touches the newly injected facts.

    Args:
        coder: The calling Coder instance (primary or sub-agent).
        id_facts: List of ``id_fact`` values to inject.
        reason: Optional explanation of why these facts are relevant.
        max_active: Maximum number of active injected facts retained.

    Returns:
        List of newly injected fact dicts.
    """
    if not id_facts:
        return []

    target_coder = resolve_target_coder(coder)
    facts = get_facts_by_ids(target_coder, id_facts)

    if not facts:
        return []

    injected_ids = getattr(target_coder, "_injected_memory_ids", None)

    if injected_ids is None:
        injected_ids = set()
        target_coder._injected_memory_ids = injected_ids

    injected_facts = getattr(target_coder, "_injected_memory_facts", None)

    if injected_facts is None:
        injected_facts = []
        target_coder._injected_memory_facts = injected_facts

    added: list[dict] = []

    for fact_item in facts:
        fid = fact_item["id_fact"]

        if fid in injected_ids:
            continue

        injected_ids.add(fid)
        injected_facts.append(fact_item)
        added.append(fact_item)

    if max_active > 0 and len(injected_facts) > max_active:
        evicted = injected_facts[:-max_active]
        injected_facts[:] = injected_facts[-max_active:]

        for item in evicted:
            injected_ids.discard(item["id_fact"])

    if added:
        _add_memory_facts_message(target_coder, added)
        added_ids = [item["id_fact"] for item in added]
        touch_facts(target_coder, added_ids)

        logger.debug(
            "Injected %d memory fact(s) %s (reason=%s)",
            len(added),
            added_ids,
            reason,
        )

    return added


async def invoke_memorizer(
    coder,
    additional_context: str = "",
    force: bool = False,
) -> None:
    """Fire the memorizer sub-agent with the latest context.

    Gathers the most recent user message, any saved observations from
    ``ObservationService``, and the optional *additional_context* string,
    then spawns the memorizer as a fire-and-forget sub-agent.

    Args:
        coder: The active Coder instance.
        additional_context: Extra text (e.g. compaction / yield summary)
            to include for the memorizer to derive new facts from.
        force: If ``True``, bypass the 120-second cooldown rate limit.
    """
    from cecli.helpers.agents.service import AgentService
    from cecli.helpers.observations.service import ObservationService

    now = time.time()
    last_invoke = getattr(coder, "_last_memory_invoke_time", 0.0)
    elapsed = now - last_invoke

    if not force and elapsed < 120.0:
        logger.debug(
            "Skipping memorizer invocation (%.1fs since last, need >= 120s)",
            elapsed,
        )

        return

    agent_service = AgentService.get_instance(coder)

    if not agent_service:
        return

    parts: list[str] = []

    recent = recent_tags(coder)

    tag_list = ", ".join(recent["tags"]) if recent["tags"] else "(none)"

    parts.append(f"## Recent Tags\n\n{tag_list}\n\n## Total Tags in DB\n\n{recent['total']}")

    last_user = getattr(coder, "last_user_message", "")

    if last_user:
        parts.append(f"## Latest User Message\n\n{last_user}")

    obs_service = ObservationService.get_instance(coder)

    if obs_service and obs_service.observations:
        obs_text = "\n".join(f"- {o}" for o in obs_service.observations)

        parts.append(f"## Saved Observations\n\n{obs_text}")

    if additional_context:
        parts.append(f"## Additional Context\n\n{additional_context}")

    if not parts:
        return

    prompt = "\n\n".join(parts)

    logger.debug("Invoking memorizer with %d context part(s)", len(parts))

    # Update timestamp before spawning so concurrent calls are also rate-limited
    coder._last_memory_invoke_time = time.time()

    try:
        await agent_service.spawn(
            name="memorizer",
            prompt=prompt,
            independent=True,
        )
    except Exception:
        logger.debug("Failed to spawn memorizer sub-agent", exc_info=True)


async def invoke_memorizer_for_injection(
    coder,
    observation_text: str,
    candidates: list[dict],
) -> None:
    """Spawn the memorizer in runtime fact-injection mode for an observation.

    Presents the latest observation and candidate facts to the memorizer
    sub-agent so it can selectively call ``InjectMemory`` for genuinely
    relevant facts and immediately ``Yield``.

    Args:
        coder: The active Coder instance.
        observation_text: Latest runtime observation text.
        candidates: Candidate fact dicts retrieved for the observation.
    """
    from cecli.helpers.agents.service import AgentService

    # Light cooldown so rapid back-to-back observations do not spam memorizer spawns
    now = time.time()
    last_inject = getattr(coder, "_last_memory_inject_time", 0.0)

    if now - last_inject < 60.0:
        logger.debug(
            "Skipping memorizer injection (%.1fs since last, need >= 60s)", now - last_inject
        )

        return

    agent_service = AgentService.get_instance(coder)

    if not agent_service:
        return

    coder._last_memory_inject_time = now

    candidate_lines: list[str] = []

    for item in candidates:
        tags_str = ", ".join(item.get("tags") or []) or "(none)"
        score_val = item.get("score", 1.0)
        sim_val = item.get("similarity")
        sim_part = f", similarity={sim_val:.2f}" if sim_val is not None else ""
        candidate_lines.append(
            f"- [#{item['id_fact']}] (tags: {tags_str}; score={score_val:.2f}{sim_part}) "
            f"{item['fact']}"
        )

    candidates_block = "\n".join(candidate_lines) if candidate_lines else "(none)"

    prompt = (
        "## Mode: Runtime Fact Injection\n\n"
        f"## Latest Observation\n\n{observation_text}\n\n"
        f"## Candidate Facts\n\n{candidates_block}\n\n"
        "## Instructions\n\n"
        "Review the latest observation and candidate facts above. You may search "
        "for additional facts if needed. Call `InjectMemory` ONLY for facts that "
        "are genuinely relevant to the active task (especially `failures`, "
        "`preferences`, and `decisions`), then immediately call `Yield`."
    )

    try:
        await agent_service.spawn(
            name="memorizer",
            prompt=prompt,
            independent=True,
        )
    except Exception:
        logger.debug("Failed to spawn memorizer for runtime injection", exc_info=True)


def _row_to_fact_dict(row: sqlite3.Row) -> dict:
    """Convert a SQLite fact row into a normalized fact dictionary."""
    raw_tags = row["tags"]
    tag_list = [t for t in raw_tags.split(",") if t] if raw_tags else []

    data = {
        "id_fact": row["id_fact"],
        "fact": row["fact"],
        "date": row["date"],
        "tags": tag_list,
        "score": float(row["score"]),
        "access_count": int(row["access_count"]),
    }
    keys = row.keys()

    for key in ("last_accessed", "last_reviewed", "first_accessed"):
        if key in keys:
            data[key] = row[key]

    if "window_access_count" in keys:
        data["window_access_count"] = int(row["window_access_count"] or 0)

    return data


def _tokenize_query(query: str) -> list[str]:
    """Extract alphanumeric word tokens from a natural-language query."""
    return re.findall(r"\w+", query)


def _build_fts_query(words: list[str]) -> str:
    """Build a sanitized FTS5 prefix query string from *words*."""
    sanitized = [w.replace('"', '""') for w in words if w and w.strip()]

    if not sanitized:
        return ""

    return " ".join(f'"{w}"*' for w in sanitized)


def _hybrid_rrf_search(
    coder,
    fts_query: str,
    query_blob: bytes,
    tags: Optional[list[str]],
    limit: int,
) -> Optional[list[dict]]:
    """Run a single-SQL FTS5 + sqlite-vec Reciprocal Rank Fusion query."""
    conn = _get_connection(root=coder.root)
    fts_limit = limit * 2
    vec_k = limit * 4 if tags else limit * 2

    fts_tag_clause = ""
    outer_tag_clause = ""
    fts_tag_params: list = []
    outer_tag_params: list = []

    if tags:
        tag_placeholders = ",".join("?" for _ in tags)
        fts_tag_clause = (
            "AND EXISTS ("
            "SELECT 1 FROM FactTags ft2 "
            "JOIN Tags t2 ON t2.id_tag = ft2.id_tag "
            f"WHERE ft2.id_fact = fts.rowid AND t2.tag IN ({tag_placeholders})"
            ")"
        )
        outer_tag_clause = (
            "WHERE EXISTS ("
            "SELECT 1 FROM FactTags ft2 "
            "JOIN Tags t2 ON t2.id_tag = ft2.id_tag "
            f"WHERE ft2.id_fact = f.id_fact AND t2.tag IN ({tag_placeholders})"
            ")"
        )
        fts_tag_params = list(tags)
        outer_tag_params = list(tags)

    sql = f"""
        WITH fts_hits AS (
            SELECT fts.rowid AS id_fact,
                   ROW_NUMBER() OVER (ORDER BY bm25(facts_fts)) AS rnk
            FROM facts_fts fts
            WHERE facts_fts MATCH ?
              {fts_tag_clause}
            LIMIT ?
        ),
        vec_hits AS (
            SELECT id_fact,
                   distance,
                   ROW_NUMBER() OVER (ORDER BY distance) AS rnk
            FROM facts_vec
            WHERE embedding MATCH ? AND k = ?
        ),
        combined AS (
            SELECT id_fact, 1.0 / ({_RRF_K}.0 + rnk) AS rrf, NULL AS distance
            FROM fts_hits
            UNION ALL
            SELECT id_fact, 1.0 / ({_RRF_K}.0 + rnk) AS rrf, distance
            FROM vec_hits
        ),
        ranked AS (
            SELECT id_fact, SUM(rrf) AS rrf_score, MIN(distance) AS distance
            FROM combined
            GROUP BY id_fact
        )
        SELECT f.id_fact, f.fact, f.date, f.score, f.access_count,
               GROUP_CONCAT(t.tag, ',') AS tags,
               r.distance
        FROM ranked r
        JOIN Facts f ON f.id_fact = r.id_fact
        LEFT JOIN FactTags ft ON ft.id_fact = f.id_fact
        LEFT JOIN Tags t ON t.id_tag = ft.id_tag
        {outer_tag_clause}
        GROUP BY f.id_fact
        ORDER BY r.rrf_score DESC, f.id_fact DESC
        LIMIT ?
    """
    params = (
        [fts_query] + fts_tag_params + [fts_limit, query_blob, vec_k] + outer_tag_params + [limit]
    )

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        logger.debug("Hybrid RRF SQL search failed for query %r", fts_query, exc_info=True)

        return None

    results: list[dict] = []

    for row in rows:
        item = _row_to_fact_dict(row)

        if row["distance"] is not None:
            item["similarity"] = max(0.0, 1.0 - float(row["distance"]))

        results.append(item)

    return results


def _semantic_sql_search(
    coder,
    query_blob: bytes,
    tags: Optional[list[str]],
    limit: int,
) -> Optional[list[dict]]:
    """Run a single-SQL semantic KNN search on ``facts_vec`` joined to ``Facts``."""
    conn = _get_connection(root=coder.root)
    vec_k = limit * 4 if tags else limit

    outer_tag_clause = ""
    outer_tag_params: list = []

    if tags:
        tag_placeholders = ",".join("?" for _ in tags)
        outer_tag_clause = (
            "WHERE EXISTS ("
            "SELECT 1 FROM FactTags ft2 "
            "JOIN Tags t2 ON t2.id_tag = ft2.id_tag "
            f"WHERE ft2.id_fact = f.id_fact AND t2.tag IN ({tag_placeholders})"
            ")"
        )
        outer_tag_params = list(tags)

    sql = f"""
        WITH vec_hits AS (
            SELECT id_fact, distance
            FROM facts_vec
            WHERE embedding MATCH ? AND k = ?
        )
        SELECT f.id_fact, f.fact, f.date, f.score, f.access_count,
               GROUP_CONCAT(t.tag, ',') AS tags,
               v.distance
        FROM vec_hits v
        JOIN Facts f ON f.id_fact = v.id_fact
        LEFT JOIN FactTags ft ON ft.id_fact = f.id_fact
        LEFT JOIN Tags t ON t.id_tag = ft.id_tag
        {outer_tag_clause}
        GROUP BY f.id_fact
        ORDER BY v.distance ASC, f.id_fact DESC
        LIMIT ?
    """
    params = [query_blob, vec_k] + outer_tag_params + [limit]

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        logger.debug("Semantic SQL search failed", exc_info=True)

        return None

    results: list[dict] = []

    for row in rows:
        item = _row_to_fact_dict(row)
        item["similarity"] = max(0.0, 1.0 - float(row["distance"]))
        results.append(item)

    return results


def _fts_search_ids(
    coder,
    words: list[str],
    tags: Optional[list[str]],
    limit: int,
) -> list[int]:
    """Run an FTS5 prefix search and return ordered ``id_fact`` values."""
    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()

    sanitized = [w.replace('"', '""') for w in words if w.strip()]

    if not sanitized:
        return []

    fts_query = " ".join(f'"{w}"*' for w in sanitized)

    try:
        if tags:
            tag_placeholders = ",".join("?" for _ in tags)
            cursor.execute(
                f"""
                SELECT f.id_fact
                FROM facts_fts fts
                JOIN Facts f ON f.id_fact = fts.rowid
                JOIN FactTags ft ON ft.id_fact = f.id_fact
                JOIN Tags t ON t.id_tag = ft.id_tag
                WHERE facts_fts MATCH ?
                  AND t.tag IN ({tag_placeholders})
                GROUP BY f.id_fact
                ORDER BY rank, f.date DESC
                LIMIT ?
                """,
                [fts_query] + list(tags) + [limit],
            )
        else:
            cursor.execute(
                """
                SELECT f.id_fact
                FROM facts_fts fts
                JOIN Facts f ON f.id_fact = fts.rowid
                WHERE facts_fts MATCH ?
                ORDER BY rank, f.date DESC
                LIMIT ?
                """,
                [fts_query, limit],
            )

        return [row["id_fact"] for row in cursor.fetchall()]
    except sqlite3.OperationalError:
        logger.debug("FTS5 search failed for query %r", fts_query, exc_info=True)

        return []


def _fetch_facts_by_tags(coder, tags: list[str], limit: int) -> list[dict]:
    """Return top facts matching any of *tags*, ordered by score then recency."""
    conn = _get_connection(root=coder.root)
    cursor = conn.cursor()
    tag_placeholders = ",".join("?" for _ in tags)

    cursor.execute(
        f"""
        SELECT f.id_fact
        FROM Facts f
        JOIN FactTags ft ON ft.id_fact = f.id_fact
        JOIN Tags t ON t.id_tag = ft.id_tag
        WHERE t.tag IN ({tag_placeholders})
        GROUP BY f.id_fact
        ORDER BY f.score DESC, f.id_fact DESC
        LIMIT ?
        """,
        list(tags) + [limit],
    )

    fact_ids = [row["id_fact"] for row in cursor.fetchall()]

    return get_facts_by_ids(coder, fact_ids)


def _ensure_vector_store_synced(coder) -> None:
    """Lazily backfill ``facts_vec`` if it has fewer rows than ``Facts``."""
    if not is_vec_enabled(coder.root):
        return

    conn = _get_connection(root=coder.root)

    try:
        facts_count = conn.execute("SELECT COUNT(*) FROM Facts").fetchone()[0]
        vec_count = conn.execute("SELECT COUNT(*) FROM facts_vec").fetchone()[0]

        if vec_count < facts_count:
            vector_store.sync_missing_vectors(coder.root)
    except sqlite3.OperationalError:
        logger.debug("Failed to check facts_vec sync state", exc_info=True)


def resolve_target_coder(coder):
    """Resolve the primary/parent coder that should receive injected memories."""
    from cecli.helpers.agents.service import AgentService

    target = getattr(coder, "_memory_target_coder", None)

    if target is not None:
        return target

    parent = getattr(coder, "parent_coder", None)

    if parent is not None:
        return parent

    primary_uuid = AgentService.get_primary_uuid()

    if primary_uuid:
        ref = getattr(AgentService, "_uuid_coder_map", {}).get(primary_uuid)
        primary = ref() if ref is not None else None

        if primary is not None:
            return primary

    return coder


def _parse_fact_timestamp(value) -> Optional[datetime]:
    """Parse a stored fact timestamp into an aware UTC datetime, or ``None``."""

    if not value:
        return None

    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed


def _attach_access_frequency(fact: dict, now: datetime) -> None:
    """Annotate *fact* with its window access count and accesses per day.

    Uses elapsed time since ``first_accessed`` with a 4-hour floor so
    same-workday bursts stay high-signal while unrepeated touches decay
    naturally as time advances.
    """
    first = _parse_fact_timestamp(fact.get("first_accessed"))
    last = _parse_fact_timestamp(fact.get("last_accessed")) or now
    window = int(fact.get("window_access_count") or 0)

    if window > 0:
        if first is None:
            first = last

        span_days = max((now - first).total_seconds() / 86400.0, 4.0 / 24.0)
        frequency = window / span_days
    else:
        frequency = 0.0

    fact["window_access_count"] = window
    fact["access_frequency"] = round(frequency, 4)


def _select_frequent_facts(facts: list[dict], top_limit: int) -> list[dict]:
    """Keep statistically frequent facts (mean + 1σ), capped at *top_limit*."""
    from statistics import mean, pstdev

    if not facts or top_limit <= 0:
        return []

    def sort_key(fact):
        return (
            fact.get("access_frequency", 0.0),
            fact.get("score", 0.0),
            fact.get("date") or "",
        )

    frequencies = [float(fact.get("access_frequency") or 0.0) for fact in facts]
    average = mean(frequencies)
    spread = pstdev(frequencies)

    if spread > 0:
        threshold = average + spread
        preferred = [
            fact
            for fact in facts
            if fact.get("access_frequency", 0.0) >= threshold
            or "failures" in (fact.get("tags") or [])
        ]

        if preferred:
            return sorted(preferred, key=sort_key, reverse=True)[:top_limit]

    return sorted(facts, key=sort_key, reverse=True)[:top_limit]


def _group_facts_by_topic(facts: list[dict], per_topic: int) -> dict[str, list[dict]]:
    """Regroup ranked facts under their tags, capping per-topic size."""
    grouped: dict[str, list[dict]] = {}

    for fact in facts:
        for tag in fact.get("tags") or []:
            if tag not in grouped:
                grouped[tag] = []

            if len(grouped[tag]) < per_topic:
                grouped[tag].append(fact)

    return grouped


def _format_memory_facts_block(facts: list[dict]) -> str:
    """Render injected facts as a ``memory_facts`` harness context block."""
    from cecli.helpers.conversation import wrap_context

    lines = [
        "## Relevant Project Memories",
        "",
        "Facts surfaced from project memory for the current task:",
        "",
    ]

    for entry in facts:
        tags = entry.get("tags") or []
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"- (#{entry['id_fact']}){tag_str} {entry['fact']}")

    return wrap_context("memory_facts", "\n".join(lines) + "\n")


def _add_memory_facts_message(coder, facts: list[dict]) -> None:
    """Append injected facts to CUR at priority 200 so compaction keeps them."""
    from cecli.helpers.conversation import ConversationService, MessageTag
    from cecli.helpers.conversation.tags import DEFAULT_TAG_PRIORITY

    try:
        ConversationService.get_manager(coder).add_message(
            message_dict={"role": "user", "content": _format_memory_facts_block(facts)},
            tag=MessageTag.CUR,
            priority=DEFAULT_TAG_PRIORITY[MessageTag.CUR],
        )
    except Exception:
        logger.debug("Failed to append injected memory facts to CUR", exc_info=True)
