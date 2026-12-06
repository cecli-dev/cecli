"""Tests for the self-improving memory system, tools, observations wiring, and default workflows."""

from __future__ import annotations

import asyncio

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cecli.helpers.memory import utils as memory_utils
from cecli.helpers.memory import vector_store


class _FakeCoder:
    def __init__(self, **attrs):
        self.__dict__.update(attrs)


def _make_coder(root: Path, **extra):
    defaults = {
        "uuid": f"test-coder-{root.name}",
        "root": str(root),
        "auto_memory": True,
        "edit_format": "agent",
        "last_user_message": "",
        "io": MagicMock(),
        "allowed_context_blocks": {"memory_facts"},
    }
    defaults.update(extra)
    return _FakeCoder(**defaults)


@pytest.fixture(autouse=True)
def _reset_vector_cache():
    vector_store.reset_cache()
    yield
    vector_store.reset_cache()


def test_db_migration_and_dual_write_search_sample_topic(tmp_path):
    """Facts persist to SQLite (with score/access_count), search, sample, and group by topic."""
    coder = _make_coder(tmp_path)

    id1 = memory_utils.add_fact(
        coder,
        "Always run pytest via /home/dwash/cecli/venv/bin/python3 -m pytest",
        tags=["preferences", "failures"],
        score=2.5,
    )
    id2 = memory_utils.add_fact(
        coder,
        "Avoid bare python3 in WSL because system python lacks project dependencies",
        tags=["failures"],
        score=2.0,
    )
    id3 = memory_utils.add_fact(
        coder,
        "Workflow defaults live under cecli/helpers/workflows/defaults/",
        tags=["structures"],
        score=1.5,
    )

    assert id1 < id2 < id3

    # Keyword search works
    kw_hits = memory_utils.search_facts(coder, words=["pytest"], mode="keyword")
    assert any(h["id_fact"] == id1 for h in kw_hits)

    # Tag-only browse works and orders by score DESC
    failure_hits = memory_utils.search_facts(coder, tags=["failures"])
    assert [h["id_fact"] for h in failure_hits] == [id1, id2]

    # Touching a fact bumps access_count and score
    touched = memory_utils.touch_facts(coder, [id2], score_boost=1.0)
    assert touched == 1
    refreshed = memory_utils.get_facts_by_ids(coder, [id2])[0]
    assert refreshed["access_count"] == 1
    assert refreshed["score"] == pytest.approx(3.0)

    # Topic grouping orders by score DESC, date DESC
    by_topic = memory_utils.get_top_facts_by_topic(coder, per_topic=5)
    assert "failures" in by_topic
    assert by_topic["failures"][0]["id_fact"] == id2

    # Maintenance sampling returns entries
    samples = memory_utils.sample_facts(coder, limit=10, include_similar=True)
    assert {s["id_fact"] for s in samples} == {id1, id2, id3}

    # Deleting removes from SQLite cleanly
    removed = memory_utils.remove_facts(coder, [id3])
    assert removed == 1
    assert memory_utils.get_facts_by_ids(coder, [id3]) == []


def test_db_isolates_multiple_roots(tmp_path):
    """Switching project roots in the same thread uses distinct SQLite DBs."""
    root_a = tmp_path / "repo_a"
    root_b = tmp_path / "repo_b"
    root_a.mkdir()
    root_b.mkdir()

    coder_a = _make_coder(root_a)
    coder_b = _make_coder(root_b)

    memory_utils.add_fact(coder_a, "Repo A uses FastAPI", tags=["structures"])
    memory_utils.add_fact(coder_b, "Repo B uses Django", tags=["structures"])

    hits_a = memory_utils.search_facts(coder_a, words=["FastAPI"], mode="keyword")
    hits_b = memory_utils.search_facts(coder_b, words=["FastAPI"], mode="keyword")

    assert len(hits_a) == 1
    assert hits_b == []


@pytest.mark.asyncio
async def test_search_replace_sample_inject_tools(tmp_path):
    """Expanded memorizer tools work end-to-end."""
    from cecli.tools.inject_memory import Tool as InjectMemoryTool
    from cecli.tools.replace_facts import Tool as ReplaceFactsTool
    from cecli.tools.sample_facts import Tool as SampleFactsTool
    from cecli.tools.search_facts import Tool as SearchFactsTool

    primary = _make_coder(tmp_path)
    memorizer = _make_coder(tmp_path, parent_coder=primary, edit_format="subagent")

    # Insert via ReplaceFacts with score
    res = await ReplaceFactsTool.execute(
        memorizer,
        inserts=[
            {
                "fact": "Never mutate SQLite without BEGIN IMMEDIATE",
                "tags": ["failures"],
                "score": 2.0,
            },
            {"fact": "Temporary scratch note to delete", "tags": ["misc"], "score": 0.5},
        ],
    )
    res_data = res.to_dict()
    assert not res_data["errors"]
    inserted_ids = [
        item["content"]["id_fact"]
        for item in res_data["result"]
        if item["content"].get("action") == "inserted"
    ]
    assert len(inserted_ids) == 2

    # Delete-only ReplaceFacts (no inserts required)
    del_res = (await ReplaceFactsTool.execute(memorizer, deletes=[inserted_ids[1]])).to_dict()
    assert not del_res["errors"]
    assert del_res["result"][0]["content"]["count"] == 1

    # SearchFacts by tag only
    search_res = (await SearchFactsTool.execute(memorizer, tags=["failures"])).to_dict()
    assert not search_res["errors"]
    assert len(search_res["result"]) == 1
    assert search_res["result"][0]["content"]["id_fact"] == inserted_ids[0]

    # SampleFacts in by_topic mode
    topic_res = (
        await SampleFactsTool.execute(memorizer, mode="by_topic", by_topic={"per_topic": 3})
    ).to_dict()
    maint_res = (
        await SampleFactsTool.execute(
            memorizer,
            mode="maintenance",
            maintenance={"limit": 5, "include_similar": False},
        )
    ).to_dict()
    assert not maint_res["errors"]
    assert len(maint_res["result"]) == 1
    bad_mode_res = (await SampleFactsTool.execute(memorizer)).to_dict()
    assert bad_mode_res["errors"]
    assert not topic_res["errors"]
    assert any(item["content"]["topic"] == "failures" for item in topic_res["result"])

    # InjectMemory injects into parent primary coder and deduplicates
    inj_res = (
        await InjectMemoryTool.execute(
            memorizer,
            id_facts=[inserted_ids[0]],
            reason="Relevant to SQLite transaction work",
        )
    ).to_dict()
    assert not inj_res["errors"]
    assert len(primary._injected_memory_facts) == 1
    assert primary._injected_memory_facts[0]["id_fact"] == inserted_ids[0]

    # Second injection of the same fact is deduplicated
    inj_res_2 = (await InjectMemoryTool.execute(memorizer, id_facts=[inserted_ids[0]])).to_dict()
    assert inj_res_2["result"][0]["content"]["action"] == "skipped"
    assert len(primary._injected_memory_facts) == 1


@pytest.mark.asyncio
async def test_reflection_triggers_memorizer_and_observation_triggers_injection(tmp_path):
    """Reflection triggers invoke_memorizer(force=True); observation triggers candidate injection."""
    from cecli.helpers.observations.service import ObservationService

    coder = _make_coder(
        tmp_path,
        context_compaction_max_tokens=60000,
        gpt_prompts=SimpleNamespace(
            observation_prompt="Observe",
            reflection_prompt="Reflect",
        ),
        format_chat_chunks=lambda: [{"role": "user", "content": "hi"}],
        _rate_limit_sleep=AsyncMock(),
        summarizer=SimpleNamespace(
            summarize_all_as_text=AsyncMock(return_value="Condensed reflection summary"),
            count_tokens=MagicMock(return_value=100),
        ),
    )

    obs_service = ObservationService.get_instance(coder)
    obs_service.observations = ["[2026-12-04 10:00] Initial observation"]

    fake_manager = SimpleNamespace(get_messages_dict=lambda: [{"role": "user", "content": "msg"}])

    with (
        patch(
            "cecli.helpers.observations.service.ConversationService.get_manager",
            return_value=fake_manager,
        ),
        patch("cecli.helpers.memory.utils.invoke_memorizer", new_callable=AsyncMock) as mock_inv,
        patch("cecli.helpers.observations.service.fire_and_forget") as mock_faf,
    ):
        await obs_service.run_reflection()
        assert mock_faf.called
        coro = mock_faf.call_args[0][0]
        await coro
        mock_inv.assert_awaited_once()
        kwargs = mock_inv.call_args.kwargs
        assert kwargs["force"] is True
        assert "Condensed reflection summary" in kwargs["additional_context"]

    # Post-observation injection skips spawning memorizer when no candidates match
    with (
        patch(
            "cecli.helpers.memory.utils.find_relevant_memories_for_observation",
            return_value=[],
        ),
        patch(
            "cecli.helpers.memory.utils.invoke_memorizer_for_injection",
            new_callable=AsyncMock,
        ) as mock_inj,
    ):
        await obs_service._maybe_inject_post_observation_memories(coder, "Unrelated chatter")
        mock_inj.assert_not_awaited()

    # Post-observation injection spawns memorizer when candidates match
    candidate = {"id_fact": 1, "fact": "Use WAL mode", "tags": ["failures"], "score": 2.0}
    with (
        patch(
            "cecli.helpers.memory.utils.find_relevant_memories_for_observation",
            return_value=[candidate],
        ),
        patch(
            "cecli.helpers.memory.utils.invoke_memorizer_for_injection",
            new_callable=AsyncMock,
        ) as mock_inj,
    ):
        await obs_service._maybe_inject_post_observation_memories(coder, "SQLite lock error")
        mock_inj.assert_awaited_once_with(coder, "SQLite lock error", [candidate])


def test_default_workflows_loaded_registered_and_overridable(tmp_path, monkeypatch):
    """Default 4h memory workflows load at lowest precedence, inherit base_agent, and can be disabled."""
    from cecli.helpers.agents.service import AgentService
    from cecli.helpers.workflows.config import load_workflows
    from cecli.helpers.workflows.subagents import register_workflow_subagents

    home = tmp_path / "home"
    (home / ".cecli" / "workflows").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.chdir(repo)

    workflows = load_workflows()
    by_name = {wf.name: wf for wf in workflows}

    assert "memory" in by_name
    assert "self_improvement" in by_name

    maint = by_name["memory"]
    improve = by_name["self_improvement"]

    assert maint.schedule == "@every 4h"
    assert maint.catch_up is False
    assert maint.base_agent == "memorizer"

    assert improve.schedule == "@every 4h"
    assert improve.catch_up is False
    assert improve.base_agent == "creator"

    # Registering workflow sub-agents inherits memorizer and creator configs
    register_workflow_subagents(workflows)
    registry = AgentService.get_registry()

    assert "wf:memory" in registry
    assert "wf:self_improvement" in registry

    maint_agent = registry["wf:memory"]
    improve_agent = registry["wf:self_improvement"]

    assert "Memorizer" in maint_agent.prompt
    assert "Creator" in improve_agent.prompt
    excl = improve_agent.metadata["agent-config"]["tools_excludelist"]
    assert "searchfacts" not in excl
    assert "samplefacts" not in excl
    assert "replacefacts" in excl

    # User can opt out with a 2-line disabled stub (no tasks required)
    (repo / ".cecli" / "workflows").mkdir(parents=True)
    (repo / ".cecli" / "workflows" / "disable-maint.yml").write_text(
        "name: memory\nenabled: false\n",
        encoding="utf-8",
    )

    overridden = {wf.name: wf for wf in load_workflows()}
    assert overridden["memory"].enabled is False
    assert overridden["self_improvement"].enabled is True


@pytest.mark.asyncio
async def test_compact_context_triggers_observations_when_compaction_disabled():
    """auto_memory keeps observation checks active even when compaction is disabled."""
    from cecli.coders.base_coder import Coder

    coder = SimpleNamespace(enable_context_compaction=False, auto_memory=True)
    observation_service = MagicMock()
    observation_service.check_and_trigger = AsyncMock()

    with patch(
        "cecli.coders.base_coder.ObservationService.get_instance",
        return_value=observation_service,
    ):
        await Coder.compact_context_if_needed(coder)

    observation_service.check_and_trigger.assert_awaited_once()


@pytest.mark.asyncio
async def test_compact_context_skips_observations_when_compaction_and_memory_disabled():
    """Without compaction or auto_memory, compact_context_if_needed is a no-op."""
    from cecli.coders.base_coder import Coder

    coder = SimpleNamespace(enable_context_compaction=False, auto_memory=False)

    with patch("cecli.coders.base_coder.ObservationService.get_instance") as get_instance:
        await Coder.compact_context_if_needed(coder)

    get_instance.assert_not_called()


def test_sqlite_vec_hybrid_rrf_neighbors_and_no_chroma_dir(tmp_path):
    """sqlite-vec stores vectors inside cache.db (no chroma/ dir) and powers hybrid RRF + neighbors."""
    import numpy as np

    from cecli.helpers.embeddings import EMBEDDING_DIM
    from cecli.helpers.memory import db as memory_db

    coder = _make_coder(tmp_path)

    def _fake_embed(text: str):
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        lower = text.lower()

        if "pytest" in lower or "testing" in lower:
            vec[0] = 1.0
            vec[1] = 0.1 if "testing" in lower else 0.0
        else:
            vec[2] = 1.0

        norm = float(np.linalg.norm(vec))

        return vec / norm if norm > 0 else vec

    def _fake_embed_batch(texts: list[str]):
        return [_fake_embed(t) for t in texts]

    with (
        patch.object(vector_store, "embed_text", side_effect=_fake_embed),
        patch.object(vector_store, "embed_texts", side_effect=_fake_embed_batch),
        patch.object(memory_utils, "embed_text", side_effect=_fake_embed),
    ):
        id1 = memory_utils.add_fact(
            coder,
            "Always run pytest inside the project virtualenv",
            tags=["preferences", "testing"],
            score=2.0,
        )
        id2 = memory_utils.add_fact(
            coder,
            "Automated testing suites should use the repo venv",
            tags=["testing"],
            score=1.5,
        )
        id3 = memory_utils.add_fact(
            coder,
            "SQLite WAL mode improves concurrent readers",
            tags=["database"],
            score=1.0,
        )

        db_path = memory_db.get_db_path(tmp_path)
        assert db_path.exists()
        assert not (db_path.parent / "chroma").exists()

        if not memory_db.is_vec_enabled(tmp_path):
            pytest.skip("sqlite-vec extension not available in this environment")

        # Hybrid single-SQL RRF search returns both FTS5 and semantic matches with similarity
        hybrid_hits = memory_utils.search_facts(
            coder,
            query="pytest virtualenv",
            mode="hybrid",
            limit=5,
        )
        assert len(hybrid_hits) >= 2
        assert hybrid_hits[0]["id_fact"] == id1
        assert "similarity" in hybrid_hits[0]
        assert hybrid_hits[0]["similarity"] > 0.9

        # Tag-filtered hybrid search preserves all tags on matched facts
        tagged_hits = memory_utils.search_facts(
            coder,
            query="pytest",
            tags=["preferences"],
            mode="hybrid",
            limit=5,
        )
        assert [h["id_fact"] for h in tagged_hits] == [id1]
        assert set(tagged_hits[0]["tags"]) == {"preferences", "testing"}

        # Semantic-only search finds near-identical vector even without shared keywords
        sem_hits = memory_utils.search_facts(
            coder,
            query="testing",
            mode="semantic",
            limit=2,
        )
        assert {h["id_fact"] for h in sem_hits} == {id1, id2}
        assert all("similarity" in h for h in sem_hits)

        # Neighbor discovery pairs id1 and id2 while excluding unrelated id3
        neighbors = vector_store.find_similar_neighbors(
            tmp_path,
            id_facts=[id1, id3],
            facts_by_id={
                id1: "Always run pytest inside the project virtualenv",
                id3: "SQLite WAL mode improves concurrent readers",
            },
            top_k=3,
            max_distance=0.45,
        )
        assert any(n["id_fact"] == id2 for n in neighbors.get(id1, []))
        assert all(n["id_fact"] != id3 for n in neighbors.get(id1, []))
        assert neighbors.get(id3, []) == []

        # Deleting a fact removes its vector in the same transaction
        assert memory_utils.remove_facts(coder, [id2]) == 1
        conn = memory_db._get_connection(tmp_path)
        remaining_vec_ids = {
            row["id_fact"] for row in conn.execute("SELECT id_fact FROM facts_vec").fetchall()
        }
        assert remaining_vec_ids == {id1, id3}

        # Clearing facts_vec and calling sync_vector_store backfills missing vectors
        conn.execute("DELETE FROM facts_vec")
        conn.commit()
        assert memory_utils.sync_vector_store(coder) == 2
        synced_vec_ids = {
            row["id_fact"] for row in conn.execute("SELECT id_fact FROM facts_vec").fetchall()
        }
        assert synced_vec_ids == {id1, id3}


def test_multiprocess_concurrent_add_touch_search(tmp_path):
    """Multiple processes concurrently adding, touching, and searching facts never hit lock errors."""
    import subprocess
    import sys

    num_workers = 4
    facts_per_worker = 10
    worker_code = """
import sys
from types import SimpleNamespace
import numpy as np
from cecli.helpers.embeddings import EMBEDDING_DIM
from cecli.helpers.memory import utils as memory_utils
from cecli.helpers.memory import vector_store

root = sys.argv[1]
worker_id = int(sys.argv[2])
count = int(sys.argv[3])

def _fast_embed(text: str):
    vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
    vec[worker_id % EMBEDDING_DIM] = 1.0
    return vec

memory_utils.embed_text = _fast_embed
vector_store.embed_text = _fast_embed

coder = SimpleNamespace(root=root)

for idx in range(count):
    fact_text = f"worker-{worker_id} fact-{idx} concurrent sqlite wal test"
    fact_id = memory_utils.add_fact(
        coder,
        fact_text,
        tags=[f"worker_{worker_id}", "concurrency"],
        score=1.0,
    )
    touched = memory_utils.touch_facts(coder, [fact_id], score_boost=0.25)
    assert touched == 1
    hits = memory_utils.search_facts(
        coder,
        words=[f"worker-{worker_id}"],
        mode="keyword",
        limit=20,
    )
    assert any(h["id_fact"] == fact_id for h in hits)
"""

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(tmp_path), str(wid), str(facts_per_worker)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(num_workers)
    ]

    failures = []

    for wid, proc in enumerate(procs):
        stdout, stderr = proc.communicate(timeout=60)

        if proc.returncode != 0:
            failures.append(f"worker {wid} exited {proc.returncode}: {stderr or stdout}")

    assert not failures, "\n".join(failures)

    coder = _make_coder(tmp_path)
    all_hits = memory_utils.search_facts(
        coder,
        tags=["concurrency"],
        limit=num_workers * facts_per_worker + 10,
    )

    assert len(all_hits) == num_workers * facts_per_worker
    assert all(h["access_count"] == 1 for h in all_hits)
    assert all(h["score"] == pytest.approx(1.25) for h in all_hits)


def test_maintenance_score_decay_respects_recency_and_interval(tmp_path):
    """Only stale untouched facts decay, and repeated passes are throttled."""
    from datetime import datetime, timedelta, timezone

    from cecli.helpers.memory import db as memory_db

    coder = _make_coder(tmp_path)
    id_stale = memory_utils.add_fact(coder, "Stale untouched fact", tags=["decay"], score=1.0)
    id_touched = memory_utils.add_fact(coder, "Recently touched fact", tags=["decay"], score=1.0)

    old_iso = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    conn = memory_db._get_connection(coder.root)
    conn.execute(
        "UPDATE Facts SET date = ? WHERE id_fact IN (?, ?)",
        (old_iso, id_stale, id_touched),
    )
    conn.commit()

    memory_utils.touch_facts(coder, [id_touched], score_boost=0.0)
    touched_score = memory_utils.get_facts_by_ids(coder, [id_touched])[0]["score"]

    memory_utils.sample_facts(coder, limit=10, include_similar=False)

    scores = {
        item["id_fact"]: item["score"]
        for item in memory_utils.get_facts_by_ids(coder, [id_stale, id_touched])
    }
    assert scores[id_stale] == pytest.approx(0.9)
    assert scores[id_touched] == pytest.approx(touched_score)

    # An immediate second pass is throttled by last_decay_at, so no double decay.
    assert memory_utils.decay_stale_fact_scores(coder) == 0
    memory_utils.sample_facts(coder, limit=10, include_similar=False)
    assert memory_utils.get_facts_by_ids(coder, [id_stale])[0]["score"] == pytest.approx(0.9)

    # Once the throttle interval has elapsed since last_decay_at, decay runs again.
    past_hour_iso = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    memory_db.set_meta(coder.root, "last_decay_at", past_hour_iso)
    assert memory_utils.decay_stale_fact_scores(coder) == 1
    assert memory_utils.get_facts_by_ids(coder, [id_stale])[0]["score"] == pytest.approx(0.81)


@pytest.mark.asyncio
async def test_self_improvement_watermark_only_unreviewed_and_reaccess(tmp_path):
    """Reviewed facts are skipped until re-accessed after their review."""
    from cecli.tools.sample_facts import Tool as SampleFactsTool

    coder = _make_coder(tmp_path)
    id_a = memory_utils.add_fact(coder, "Prefer dataclasses for value objects", tags=["patterns"])
    id_b = memory_utils.add_fact(coder, "Keep helpers at the bottom of modules", tags=["patterns"])

    from cecli.helpers.memory.hooks import mark_self_improvement_reviewed

    first = (
        await SampleFactsTool.execute(
            coder,
            mode="by_topic",
            by_topic={"only_unreviewed": True},
        )
    ).to_dict()
    assert not first["errors"]
    first_ids = {fact["id_fact"] for item in first["result"] for fact in item["content"]["facts"]}
    assert first_ids == {id_a, id_b}

    await mark_self_improvement_reviewed(coder, SimpleNamespace(status="ok"))

    second = (
        await SampleFactsTool.execute(
            coder,
            mode="by_topic",
            by_topic={"only_unreviewed": True},
        )
    ).to_dict()
    assert second["result"] == []

    # Let the clock advance so the re-access timestamp is strictly newer than
    # the review watermark, even on coarse-grained CI clocks.
    await asyncio.sleep(0.05)
    memory_utils.touch_facts(coder, [id_a])

    third = (
        await SampleFactsTool.execute(
            coder,
            mode="by_topic",
            by_topic={"only_unreviewed": True},
        )
    ).to_dict()
    third_ids = {fact["id_fact"] for item in third["result"] for fact in item["content"]["facts"]}
    assert third_ids == {id_a}


def test_inject_memory_eviction_archives_to_cur_and_allows_reinjection(tmp_path):
    """Evicted injected facts are archived into CUR and may be re-injected."""
    from cecli.helpers.conversation import MessageTag
    from cecli.helpers.observations.service import ObservationService

    coder = _make_coder(tmp_path, context_compaction_max_tokens=60000)
    id_oldest = memory_utils.add_fact(coder, "Oldest injected fact", tags=["inject"])
    id_middle = memory_utils.add_fact(coder, "Middle injected fact", tags=["inject"])
    id_newest = memory_utils.add_fact(coder, "Newest injected fact", tags=["inject"])

    manager = MagicMock()
    manager.add_message = MagicMock()

    with patch("cecli.helpers.conversation.ConversationService.get_manager", return_value=manager):
        memory_utils.inject_memory_facts(
            coder,
            [id_oldest, id_middle, id_newest],
            max_active=2,
        )

    active_ids = [item["id_fact"] for item in coder._injected_memory_facts]
    assert active_ids == [id_middle, id_newest]
    assert id_oldest not in coder._injected_memory_ids

    manager.add_message.assert_called_once()
    call_kwargs = manager.add_message.call_args.kwargs
    assert call_kwargs["tag"] == MessageTag.CUR
    assert call_kwargs["priority"] == 200
    assert call_kwargs["message_dict"]["role"] == "user"
    assert "Oldest injected fact" in call_kwargs["message_dict"]["content"]

    with patch("cecli.helpers.conversation.ConversationService.get_manager", return_value=manager):
        memory_utils.inject_memory_facts(coder, [id_oldest], max_active=2)

    reinjected_ids = [item["id_fact"] for item in coder._injected_memory_facts]
    assert reinjected_ids == [id_newest, id_oldest]

    assert manager.add_message.call_count == 2
    reinject_kwargs = manager.add_message.call_args.kwargs
    assert reinject_kwargs["tag"] == MessageTag.CUR
    assert reinject_kwargs["priority"] == 200
    assert "Oldest injected fact" in reinject_kwargs["message_dict"]["content"]

    ObservationService.get_instance(coder).reset()
    assert coder._injected_memory_facts == []
    assert coder._injected_memory_ids == set()


@pytest.mark.asyncio
async def test_post_run_hook_marks_reviewed_only_on_success(tmp_path):
    """mark_self_improvement_reviewed stamps last_reviewed and resets window only when status=='ok'."""
    from cecli.helpers.memory import db as memory_db
    from cecli.helpers.memory.hooks import mark_self_improvement_reviewed

    coder = _make_coder(tmp_path)
    id_a = memory_utils.add_fact(coder, "Use WAL mode for multi-process SQLite", tags=["database"])
    memory_utils.touch_facts(coder, [id_a])

    # Stage pending ids via get_top_facts_by_topic without marking reviewed
    grouped = memory_utils.get_top_facts_by_topic(coder, only_unreviewed=True, track_pending=True)
    assert "database" in grouped
    assert coder._pending_reviewed_fact_ids == [id_a]

    # Failed step must NOT stamp last_reviewed or reset window_access_count
    err_ctx = SimpleNamespace(status="error")
    assert await mark_self_improvement_reviewed(coder, err_ctx) is True

    conn = memory_db._get_connection(coder.root)
    row = conn.execute(
        "SELECT last_reviewed, window_access_count, access_count FROM Facts WHERE id_fact = ?",
        (id_a,),
    ).fetchone()
    assert row["last_reviewed"] is None
    assert row["window_access_count"] == 1
    assert row["access_count"] == 1

    # Successful step stamps last_reviewed and resets window tracking while keeping lifetime access_count
    ok_ctx = SimpleNamespace(status="ok")
    assert await mark_self_improvement_reviewed(coder, ok_ctx) is True

    row = conn.execute(
        "SELECT last_reviewed, window_access_count, first_accessed, access_count FROM Facts WHERE id_fact = ?",
        (id_a,),
    ).fetchone()
    assert row["last_reviewed"] is not None
    assert row["window_access_count"] == 0
    assert row["first_accessed"] is None
    assert row["access_count"] == 1
    assert coder._pending_reviewed_fact_ids == []


def test_access_frequency_filter_min_access_and_failures_exemption(tmp_path):
    """only_accessed filters unaccessed facts except 'failures', and frequency filter ranks top accessed."""

    from cecli.helpers.memory import db as memory_db

    coder = _make_coder(tmp_path)
    id_unused = memory_utils.add_fact(coder, "Unused convention", tags=["style"])
    id_failure = memory_utils.add_fact(coder, "Avoid bare python3 in WSL", tags=["failures"])
    id_hot = memory_utils.add_fact(coder, "Always run venv pytest", tags=["testing"])

    memory_utils.touch_facts(coder, [id_hot])
    memory_utils.touch_facts(coder, [id_hot])

    grouped = memory_utils.get_top_facts_by_topic(
        coder,
        only_unreviewed=True,
        only_accessed=True,
        use_frequency_filter=True,
        top_limit=20,
    )
    returned_ids = {f["id_fact"] for facts in grouped.values() for f in facts}
    assert id_unused not in returned_ids
    assert id_failure in returned_ids
    assert id_hot in returned_ids

    # Reviewing the returned facts resets only the access window, keeping lifetime counts.
    memory_utils.reset_fact_access_tracking(coder, list(returned_ids))
    memory_utils.get_top_facts_by_topic(
        coder,
        only_unreviewed=True,
        only_accessed=True,
        use_frequency_filter=True,
        top_limit=20,
    )

    conn = memory_db._get_connection(coder.root)
    rows = {
        row["id_fact"]: row
        for row in conn.execute(
            "SELECT id_fact, last_reviewed, window_access_count, access_count FROM Facts"
        ).fetchall()
    }
    assert rows[id_hot]["last_reviewed"] is not None
    assert rows[id_hot]["window_access_count"] == 0
    assert rows[id_hot]["access_count"] == 2
    assert rows[id_failure]["window_access_count"] == 0


def test_observation_reset_clears_injected_memory_and_cur_priority_200(tmp_path):
    """Injected facts land in CUR at priority 200 and ObservationService.reset() clears them."""
    from cecli.helpers.conversation.tags import DEFAULT_TAG_PRIORITY, MessageTag
    from cecli.helpers.observations.service import ObservationService

    coder = _make_coder(tmp_path, context_compaction_max_tokens=60000)
    id_f = memory_utils.add_fact(coder, "Use sqlite-vec for hybrid RRF", tags=["architecture"])

    manager = MagicMock()
    manager.add_message = MagicMock()

    with patch("cecli.helpers.conversation.ConversationService.get_manager", return_value=manager):
        memory_utils.inject_memory_facts(coder, [id_f])

    call_kwargs = manager.add_message.call_args.kwargs
    assert call_kwargs["tag"] == MessageTag.CUR
    assert call_kwargs["priority"] == DEFAULT_TAG_PRIORITY[MessageTag.CUR] == 200
    assert len(coder._injected_memory_facts) == 1

    obs_service = ObservationService.get_instance(coder)
    obs_service.reset()
    assert coder._injected_memory_facts == []
    assert coder._injected_memory_ids == set()


@pytest.mark.asyncio
async def test_workflow_preflight_skips_when_db_empty(tmp_path):
    """execute_workflow skips with zero worker spawn when preflight returns False."""
    from cecli.helpers.workflows.config import load_workflows
    from cecli.helpers.workflows.runner import execute_workflow

    coder = _make_coder(tmp_path, parent_uuid=None)
    workflows = {wf.name: wf for wf in load_workflows()}
    maint_wf = workflows["memory"]
    improve_wf = workflows["self_improvement"]

    with (
        patch("cecli.helpers.agents.service.AgentService.get_instance", return_value=MagicMock()),
        patch("cecli.helpers.workflows.runner._obtain_worker") as mock_obtain,
    ):
        res_maint = await execute_workflow(coder, maint_wf, source="scheduler")
        res_improve = await execute_workflow(coder, improve_wf, source="scheduler")

    assert res_maint.status == "skipped"
    assert res_improve.status == "skipped"
    mock_obtain.assert_not_called()


def test_frequency_filter_ranks_before_per_topic_truncation_and_applies_sigma(tmp_path):
    """Frequency filter evaluates all matching facts before per-topic cap and keeps mean+1σ outliers."""
    coder = _make_coder(tmp_path)

    # 6 high-score facts touched once each in the same topic ("testing")
    low_freq_ids = []

    for idx in range(6):
        fid = memory_utils.add_fact(
            coder, f"Older convention #{idx}", tags=["testing"], score=5.0 - idx * 0.1
        )
        memory_utils.touch_facts(coder, [fid], score_boost=0.0)
        low_freq_ids.append(fid)

    # 1 lower-score fact touched 10 times — would be dropped if LIMIT per_topic ran first
    hot_id = memory_utils.add_fact(
        coder, "Hot frequently used convention", tags=["testing"], score=1.0
    )

    for _ in range(10):
        memory_utils.touch_facts(coder, [hot_id], score_boost=0.0)

    # 1 failure fact (exempt from frequency threshold)
    failure_id = memory_utils.add_fact(
        coder, "Critical failure to avoid", tags=["failures"], score=1.0
    )

    grouped = memory_utils.get_top_facts_by_topic(
        coder,
        per_topic=2,
        only_unreviewed=True,
        only_accessed=True,
        use_frequency_filter=True,
        top_limit=25,
    )

    testing_ids = [f["id_fact"] for f in grouped.get("testing", [])]
    failure_ids = [f["id_fact"] for f in grouped.get("failures", [])]

    assert testing_ids == [hot_id]
    assert failure_ids == [failure_id]
    assert not any(fid in testing_ids for fid in low_freq_ids)


def test_pending_reviewed_accumulates_and_preflight_is_read_only(tmp_path):
    """track_pending unions across calls while has_facts_for_self_improvement leaves coder clean."""
    from cecli.helpers.memory.hooks import has_facts_for_self_improvement

    primary = _make_coder(tmp_path)
    worker = _make_coder(tmp_path, parent_coder=primary, edit_format="subagent")

    id_a = memory_utils.add_fact(primary, "Fact A", tags=["alpha"])
    id_b = memory_utils.add_fact(primary, "Fact B", tags=["beta"])
    memory_utils.touch_facts(primary, [id_a, id_b])

    # Preflight check must not pollute primary coder with pending IDs
    assert has_facts_for_self_improvement(primary) is True
    assert not getattr(primary, "_pending_reviewed_fact_ids", None)

    # First tracked call records id_a and id_b
    memory_utils.get_top_facts_by_topic(worker, only_unreviewed=True, track_pending=True)
    assert set(worker._pending_reviewed_fact_ids) == {id_a, id_b}

    # Subsequent tracked call unions new IDs instead of wiping earlier ones
    id_c = memory_utils.add_fact(primary, "Fact C", tags=["gamma"])
    memory_utils.touch_facts(primary, [id_c])
    memory_utils.get_top_facts_by_topic(
        worker, per_topic=1, only_unreviewed=True, track_pending=True
    )
    assert set(worker._pending_reviewed_fact_ids) == {id_a, id_b, id_c}


def test_resolve_target_coder_finds_primary_for_independent_subagent(tmp_path):
    """Unified resolve_target_coder locates primary via AgentService for independent sub-agents."""
    import weakref

    from cecli.helpers.agents.service import AgentService

    primary = _make_coder(tmp_path, uuid="primary-uuid-1")
    independent_sub = _make_coder(tmp_path, uuid="sub-uuid-1", edit_format="subagent")

    with (
        patch.object(AgentService, "get_primary_uuid", return_value="primary-uuid-1"),
        patch.dict(AgentService._uuid_coder_map, {"primary-uuid-1": weakref.ref(primary)}),
    ):
        assert memory_utils.resolve_target_coder(independent_sub) is primary


def test_access_frequency_uses_four_hour_floor_and_decays_over_time():
    """Frequency uses now - first_accessed with a 4h floor so bursts score high and fade over time."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    # Touched 3 times within the last 10 minutes -> clamped to 4h floor (3 / (4/24) = 18.0/day)
    burst_fact = {
        "window_access_count": 3,
        "first_accessed": (now - timedelta(minutes=10)).isoformat(),
        "last_accessed": now.isoformat(),
    }
    memory_utils._attach_access_frequency(burst_fact, now)
    assert burst_fact["access_frequency"] == pytest.approx(18.0)

    # Single touch 2 days ago -> decays to 0.5/day instead of staying frozen at the floor
    older_fact = {
        "window_access_count": 1,
        "first_accessed": (now - timedelta(days=2)).isoformat(),
        "last_accessed": (now - timedelta(days=2)).isoformat(),
    }
    memory_utils._attach_access_frequency(older_fact, now)
    assert older_fact["access_frequency"] == pytest.approx(0.5)


def test_adaptive_similarity_threshold_clamps_sparse_and_dense_corpora(tmp_path):
    """estimate_similarity_threshold adapts to corpus density and clamps to [0.30, 0.70]."""
    import numpy as np

    from cecli.helpers.embeddings import EMBEDDING_DIM
    from cecli.helpers.memory import db as memory_db

    # Sparse corpus: orthogonal vectors (similarity 0.0) -> clamped up to 0.30
    sparse_root = tmp_path / "sparse"
    sparse_root.mkdir()
    sparse_coder = _make_coder(sparse_root)

    if not memory_db.is_vec_enabled(sparse_root):
        pytest.skip("sqlite-vec extension not available in this environment")

    def _ortho_embed(text: str):
        idx = int(text.split("#")[-1])
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        vec[idx % EMBEDDING_DIM] = 1.0
        return vec

    with (
        patch.object(vector_store, "embed_text", side_effect=_ortho_embed),
        patch.object(memory_utils, "embed_text", side_effect=_ortho_embed),
    ):
        for i in range(6):
            memory_utils.add_fact(sparse_coder, f"Orthogonal topic #{i}", tags=["sparse"])

    assert vector_store.estimate_similarity_threshold(sparse_root) == pytest.approx(0.30)

    # Dense corpus: near-identical vectors (similarity ~1.0) -> clamped down to 0.70
    dense_root = tmp_path / "dense"
    dense_root.mkdir()
    dense_coder = _make_coder(dense_root)

    def _dense_embed(text: str):
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        vec[0] = 1.0
        return vec

    with (
        patch.object(vector_store, "embed_text", side_effect=_dense_embed),
        patch.object(memory_utils, "embed_text", side_effect=_dense_embed),
    ):
        for i in range(6):
            memory_utils.add_fact(dense_coder, f"Duplicate topic #{i}", tags=["dense"])

    assert vector_store.estimate_similarity_threshold(dense_root) == pytest.approx(0.70)

    # Medium corpus: vectors at ~0.50 cosine similarity -> adapts directly (~0.50)
    mid_root = tmp_path / "mid"
    mid_root.mkdir()
    mid_coder = _make_coder(mid_root)

    def _mid_embed(text: str):
        idx = int(text.split("#")[-1])
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        # Share base component (1/sqrt(2)) + unique orthogonal component (1/sqrt(2)) => dot = 0.5
        vec[0] = float(np.sqrt(0.5))
        vec[idx + 1] = float(np.sqrt(0.5))
        return vec

    with (
        patch.object(vector_store, "embed_text", side_effect=_mid_embed),
        patch.object(memory_utils, "embed_text", side_effect=_mid_embed),
    ):
        for i in range(6):
            memory_utils.add_fact(mid_coder, f"Related topic #{i}", tags=["mid"])

    assert vector_store.estimate_similarity_threshold(mid_root) == pytest.approx(0.50, abs=0.02)


def test_memorizer_agent_config_exposes_all_memory_tools():
    """Memorizer's tools_includelist supersedes the default excludelist and registers all memory tools."""
    from cecli.coders.agent_coder import AgentCoder
    from cecli.helpers.agents.service import AgentService
    from cecli.tools.utils.registry import ToolRegistry

    ToolRegistry.initialize_registry()
    memorizer_def = AgentService.get_registry()["memorizer"]

    dummy = SimpleNamespace(args=None, root=None)
    resolved = AgentCoder._get_agent_config(
        dummy, {"agent_config": dict(memorizer_def.metadata["agent-config"])}
    )
    registry = ToolRegistry.build_registry(resolved)

    expected = {
        "searchfacts",
        "replacefacts",
        "samplefacts",
        "injectmemory",
        "broadcast",
        "yield",
    }
    assert expected.issubset(set(ToolRegistry.list_tools()))
    assert set(registry.keys()) == expected
    included, excluded = ToolRegistry.resolve_tool_filters(
        resolved["tools_includelist"],
        resolved["tools_excludelist"],
    )
    assert included == expected
    assert not (expected & excluded)
    assert all(ToolRegistry.is_tool_allowed(name, included, excluded) for name in expected)
    assert "browser_automation" not in dummy.allowed_context_blocks
    assert "app_automation" not in dummy.allowed_context_blocks
