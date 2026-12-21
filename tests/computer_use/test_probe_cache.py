"""Tests for the daily LALC probe cache and manager wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from cecli.helpers.computer_use.config import ComputerUseSettings
from cecli.helpers.computer_use.grounding import probe_cache
from cecli.helpers.computer_use.grounding.probe_cache import (
    DEFAULT_CACHE_PATH,
    DEFAULT_TTL_S,
    load_cached_mode_family,
    save_cached_mode_family,
)
from cecli.helpers.computer_use.manager import ComputerGoalManager, ManagedGoal
from cecli.helpers.computer_use.types import GoalRequest


def test_defaults_match_contract():
    assert DEFAULT_CACHE_PATH == Path.home() / ".cecli" / "computer_use" / "probe_cache.json"
    assert DEFAULT_TTL_S == 24 * 3600


def test_save_load_roundtrip_with_rmse(tmp_path):
    cache_path = tmp_path / "cache" / "probe_cache.json"

    save_cached_mode_family(
        "openai",
        "gpt-vision",
        "distribution",
        rmse_pct={"choice": 1.2, "distribution": 0.4},
        cache_path=cache_path,
    )

    assert load_cached_mode_family("openai", "gpt-vision", cache_path=cache_path) == "distribution"

    data = json.loads(cache_path.read_text(encoding="utf-8"))
    entry = next(iter(data["entries"].values()))

    assert entry["mode_family"] == "distribution"
    assert entry["rmse_pct"] == {"choice": 1.2, "distribution": 0.4}
    assert isinstance(entry["timestamp"], float)


def test_load_expires_entries_after_ttl(tmp_path, monkeypatch):
    cache_path = tmp_path / "probe_cache.json"
    now = [1_700_000_000.0]
    monkeypatch.setattr(probe_cache, "time", SimpleNamespace(time=lambda: now[0]))

    save_cached_mode_family("openai", "m", "choice", ttl_s=100, cache_path=cache_path)

    assert load_cached_mode_family("openai", "m", ttl_s=100, cache_path=cache_path) == "choice"

    now[0] += 101

    assert load_cached_mode_family("openai", "m", ttl_s=100, cache_path=cache_path) is None


def test_entries_are_keyed_by_api_and_model_name(tmp_path):
    cache_path = tmp_path / "probe_cache.json"

    save_cached_mode_family("openai", "shared-model", "choice", cache_path=cache_path)
    save_cached_mode_family("gemini", "shared-model", "distribution", cache_path=cache_path)
    save_cached_mode_family("openai", "other-model", "distribution", cache_path=cache_path)

    assert load_cached_mode_family("openai", "shared-model", cache_path=cache_path) == "choice"
    assert (
        load_cached_mode_family("gemini", "shared-model", cache_path=cache_path) == "distribution"
    )
    assert load_cached_mode_family("openai", "other-model", cache_path=cache_path) == "distribution"
    assert load_cached_mode_family("gemini", "other-model", cache_path=cache_path) is None


def test_missing_corrupt_and_wrong_shape_files_return_none(tmp_path):
    missing = tmp_path / "missing.json"
    corrupt = tmp_path / "corrupt.json"
    wrong_shape = tmp_path / "wrong_shape.json"

    corrupt.write_text("{not json", encoding="utf-8")
    wrong_shape.write_text(json.dumps(["not", "a", "mapping"]), encoding="utf-8")

    assert load_cached_mode_family("api", "model", cache_path=missing) is None
    assert load_cached_mode_family("api", "model", cache_path=corrupt) is None
    assert load_cached_mode_family("api", "model", cache_path=wrong_shape) is None

    save_cached_mode_family("api", "model", "choice", cache_path=corrupt)

    assert load_cached_mode_family("api", "model", cache_path=corrupt) == "choice"


def test_save_creates_parent_dirs_and_leaves_no_temp_files(tmp_path):
    cache_path = tmp_path / "nested" / "dir" / "probe_cache.json"

    save_cached_mode_family("api", "model", "choice", cache_path=cache_path)

    assert cache_path.exists()
    assert [path.name for path in cache_path.parent.iterdir()] == ["probe_cache.json"]


def test_save_failure_preserves_existing_cache(tmp_path, monkeypatch):
    cache_path = tmp_path / "probe_cache.json"

    save_cached_mode_family("api", "model", "choice", cache_path=cache_path)
    original = cache_path.read_text(encoding="utf-8")

    def fail_replace(source, destination):
        raise OSError("disk full")

    monkeypatch.setattr(probe_cache.os, "replace", fail_replace)
    save_cached_mode_family("api", "model", "distribution", cache_path=cache_path)

    assert cache_path.read_text(encoding="utf-8") == original
    assert load_cached_mode_family("api", "model", cache_path=cache_path) == "choice"
    assert [path.name for path in cache_path.parent.iterdir()] == ["probe_cache.json"]


def _make_settings(api="openai", model_name="gpt-decisions"):
    return ComputerUseSettings(
        enabled=True,
        planner_model=None,
        planner_role="model",
        decisions_config=SimpleNamespace(api=api, model_name=model_name),
    )


class _FakeLoop:
    """Minimal loop stand-in returned by the patched goal-loop factory."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FakeAppClient:
    """Minimal app-harness client with a cleanup transport."""

    def __init__(self, bridge=None):
        self.bridge = bridge
        self.closed = False

    def state(self):
        return {"platform": "linux"}

    def close_transport(self):
        self.closed = True


def _make_record():
    return ManagedGoal(
        goal_id="goal-test",
        request=GoalRequest(
            goal="do it",
            success_criteria="done",
            max_steps=1,
            timeout_s=5.0,
        ),
    )


def test_build_loop_forwards_cached_mode_family_and_probe_cache_key(monkeypatch):
    calls = {}

    def fake_load(api, model_name, **kwargs):
        calls["load"] = (api, model_name)
        return "distribution"

    class FakeLookAndLookCloser:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.mode_family = kwargs.get("mode_family")
            calls["lalc"] = kwargs

    class FakeLalcLocator:
        def __init__(self, **kwargs):
            calls["locator"] = kwargs

    class FakeDecisionsClient:
        def __init__(self, config):
            calls["client"] = config

    def fake_create_goal_loop(**kwargs):
        calls["loop"] = kwargs
        return _FakeLoop(**kwargs)

    monkeypatch.setattr(probe_cache, "load_cached_mode_family", fake_load)
    monkeypatch.setattr(
        "cecli.helpers.computer_use.grounding.lalc.LookAndLookCloser",
        FakeLookAndLookCloser,
    )
    monkeypatch.setattr(
        "cecli.helpers.computer_use.goal_loop.LalcLocator",
        FakeLalcLocator,
    )
    monkeypatch.setattr("cecli.helpers.decisions.DecisionsClient", FakeDecisionsClient)
    monkeypatch.setattr("cecli.helpers.app_harness.client.AppClient", _FakeAppClient)
    monkeypatch.setattr(
        "cecli.helpers.app_harness.computer.create_goal_loop",
        fake_create_goal_loop,
    )

    settings = _make_settings(api="gemini", model_name="gemini-decision-1")
    manager = ComputerGoalManager(settings=settings)
    monkeypatch.setattr(manager, "_get_planner", lambda: SimpleNamespace())

    loop, cleanup = manager._build_loop(_make_record(), lambda event, fields=None, **extra: None)

    assert isinstance(loop, _FakeLoop)
    assert calls["load"] == ("gemini", "gemini-decision-1")
    assert calls["client"].api == "gemini"
    assert calls["lalc"]["mode_family"] == "distribution"
    assert isinstance(calls["lalc"]["client"], FakeDecisionsClient)
    assert calls["locator"]["lalc"].mode_family == "distribution"
    assert calls["locator"]["session_id"] == "computer-use"
    assert calls["locator"]["probe_cache_key"] == ("gemini", "gemini-decision-1")
    assert calls["loop"]["locator"] is manager._locator

    cleanup()


def test_build_loop_omits_mode_family_when_cache_is_empty(monkeypatch):
    calls = {}

    class FakeLookAndLookCloser:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.mode_family = kwargs.get("mode_family")
            calls["lalc"] = kwargs

    class FakeLalcLocator:
        def __init__(self, **kwargs):
            calls["locator"] = kwargs

    monkeypatch.setattr(
        probe_cache,
        "load_cached_mode_family",
        lambda api, model_name, **kwargs: None,
    )
    monkeypatch.setattr(
        "cecli.helpers.computer_use.grounding.lalc.LookAndLookCloser",
        FakeLookAndLookCloser,
    )
    monkeypatch.setattr(
        "cecli.helpers.computer_use.goal_loop.LalcLocator",
        FakeLalcLocator,
    )
    monkeypatch.setattr(
        "cecli.helpers.decisions.DecisionsClient",
        lambda config: SimpleNamespace(config=config),
    )
    monkeypatch.setattr("cecli.helpers.app_harness.client.AppClient", _FakeAppClient)
    monkeypatch.setattr(
        "cecli.helpers.app_harness.computer.create_goal_loop",
        lambda **kwargs: _FakeLoop(**kwargs),
    )

    manager = ComputerGoalManager(settings=_make_settings())
    monkeypatch.setattr(manager, "_get_planner", lambda: SimpleNamespace())

    manager._build_loop(_make_record(), lambda event, fields=None, **extra: None)

    assert "mode_family" not in calls["lalc"]
    assert calls["locator"]["probe_cache_key"] == ("openai", "gpt-decisions")


def test_build_loop_falls_back_when_locator_lacks_probe_cache_key(monkeypatch):
    calls = {}

    class FakeLalcLocator:
        def __init__(self, lalc=None, session_id="default"):
            self.lalc = lalc
            self.session_id = session_id
            calls["locator"] = {"lalc": lalc, "session_id": session_id}

    monkeypatch.setattr(
        probe_cache,
        "load_cached_mode_family",
        lambda api, model_name, **kwargs: None,
    )
    monkeypatch.setattr(
        "cecli.helpers.computer_use.grounding.lalc.LookAndLookCloser",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(
        "cecli.helpers.computer_use.goal_loop.LalcLocator",
        FakeLalcLocator,
    )
    monkeypatch.setattr(
        "cecli.helpers.decisions.DecisionsClient",
        lambda config: SimpleNamespace(config=config),
    )
    monkeypatch.setattr("cecli.helpers.app_harness.client.AppClient", _FakeAppClient)
    monkeypatch.setattr(
        "cecli.helpers.app_harness.computer.create_goal_loop",
        lambda **kwargs: _FakeLoop(**kwargs),
    )

    manager = ComputerGoalManager(settings=_make_settings())
    monkeypatch.setattr(manager, "_get_planner", lambda: SimpleNamespace())

    manager._build_loop(_make_record(), lambda event, fields=None, **extra: None)

    assert calls["locator"]["session_id"] == "computer-use"
