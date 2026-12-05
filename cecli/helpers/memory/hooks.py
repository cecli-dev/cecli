"""Deterministic workflow hooks for memory maintenance and self-improvement."""


def has_facts_for_maintenance(coder, wf=None) -> bool:
    """Return True iff the memory DB exists and contains at least one fact."""

    from cecli.helpers.memory.db import _get_connection, get_db_path

    root = getattr(coder, "root", None)

    if not get_db_path(root).resolve().exists():
        return False

    try:
        row = _get_connection(root).execute("SELECT 1 FROM Facts LIMIT 1").fetchone()
    except Exception:
        return False

    return row is not None


def has_facts_for_self_improvement(coder, wf=None) -> bool:
    """Return True iff unreviewed, repeatedly accessed facts exist."""

    from cecli.helpers.memory.db import get_db_path
    from cecli.helpers.memory.utils import get_top_facts_by_topic

    root = getattr(coder, "root", None)

    if not get_db_path(root).resolve().exists():
        return False

    try:
        grouped = get_top_facts_by_topic(
            coder,
            only_unreviewed=True,
            only_accessed=True,
            use_frequency_filter=True,
            top_limit=25,
        )
    except Exception:
        return False

    return any(grouped.values())


async def mark_self_improvement_reviewed(coder, context) -> bool:
    """Workflow ``post_run`` hook: reset tracking only after a successful run."""

    from cecli.helpers.memory.utils import reset_fact_access_tracking

    if getattr(context, "status", "ok") != "ok":
        return True

    pending_ids = getattr(coder, "_pending_reviewed_fact_ids", None) or []

    if pending_ids:
        reset_fact_access_tracking(coder, pending_ids)

    coder._pending_reviewed_fact_ids = []

    return True
