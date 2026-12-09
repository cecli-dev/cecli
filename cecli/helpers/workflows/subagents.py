"""Implicit ``wf:{name}`` workflow sub-agents.

Each *enabled* workflow becomes a ``wf:{name}`` worker sub-agent, mirroring
the ``ws:`` workspace registration (:mod:`cecli.helpers.workspaces.subagents`).
The declarative ``skills`` / ``servers`` / ``root`` fields map onto the
sub-agent's ``metadata["agent-config"]``; a workflow ``metadata`` block supplies
workspace-style overrides (``model`` / ``hooks`` / ``auto_reap`` plus arbitrary
metadata), and ``approvals`` defaults to ``mode: auto, behavior: block`` so
unattended workflow workers never block on interactive confirmations while
still guarding destructive commands (a custom ``base_agent`` or workflow
``agent-config`` can override this, e.g. to ``mode: yolo``). ``persist``
workers are never auto-reaped.

The most recent configs are cached module-level (``_workflow_configs_by_agent``
 including disabled workflows) so ``/workflows`` and session restore can look
the definitions back up without re-reading YAML.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# agent name ("wf:{name}") -> WorkflowConfig, populated by register. Cached for
# *all* configs (enabled or not) so list/enable/restore can find them again.
_workflow_configs_by_agent: Dict[str, Any] = {}


def register_workflow_subagents(workflow_configs) -> List[str]:
    """Create or replace a ``wf:{name}`` sub-agent for each enabled workflow.

    Idempotent: re-registering simply replaces the registry entry (running
    workers keep their own coders). Disabled workflows are not registered but
    are still cached. Returns the list of registered agent names.
    """
    from cecli.helpers.agents.config import SubAgentConfig
    from cecli.helpers.agents.service import AgentService

    registered: List[str] = []
    for wf in workflow_configs or []:
        agent_name = f"wf:{wf.name}"
        _workflow_configs_by_agent[agent_name] = wf

        if not wf.enabled:
            continue

        base = _resolve_base_agent(wf.base_agent, wf.name)
        metadata = dict(base.metadata) if base else {}
        agent_config = dict(metadata.get("agent-config") or {})

        # declarative mapping
        if wf.skills:
            agent_config["skills_init"] = list(wf.skills)
            agent_config.setdefault("skills_includelist", [])
        if wf.servers:
            agent_config["servers_includelist"] = [s.lower() for s in wf.servers]

        # A workflow may supply its own sub-agent setup under ``metadata``,
        # matching workspace projects and .md definitions.
        wf_metadata = dict(wf.metadata or {})
        # ``root``, ``name`` and ``description`` are derived from the workflow
        # definition and cannot be overridden by the metadata block.
        wf_metadata.pop("root", None)
        wf_metadata.pop("name", None)
        wf_metadata.pop("description", None)
        config_keys = {"model", "hooks", "auto_reap"}
        meta_agent_config = wf_metadata.pop("agent-config", None)
        if meta_agent_config is None:
            # from_dict normalizes nested keys, so ``agent-config`` arrives as
            # ``agent_config``.
            meta_agent_config = wf_metadata.pop("agent_config", None)
        for key, value in wf_metadata.items():
            if key in config_keys:
                continue
            metadata[key] = value

        model = (
            wf_metadata["model"]
            if "model" in wf_metadata
            else (wf.model or (base.model if base else None))
        )
        meta_hooks = wf_metadata.get("hooks")
        if isinstance(meta_hooks, dict):
            hooks = dict(meta_hooks)
        elif wf.hooks:
            hooks = dict(wf.hooks)
        else:
            hooks = dict(base.hooks) if base else {}

        auto_reap = wf_metadata["auto_reap"] if "auto_reap" in wf_metadata else False
        if wf.persist:
            # Persistent workers must survive the run so the next one can reuse them.
            auto_reap = False

        from cecli.helpers.approvals.agents import (
            merge_agent_approvals_config,
            normalize_agent_approvals,
        )

        if isinstance(meta_agent_config, dict):
            merged_approvals = merge_agent_approvals_config(agent_config, meta_agent_config)
            agent_config.update(meta_agent_config)
            if merged_approvals:
                agent_config["approvals"] = merged_approvals

        # workflows run unattended: default to auto + block so routine actions
        # auto-confirm and flagged commands fail closed without prompting;
        # a base_agent or workflow agent-config can still override to yolo.
        approvals = normalize_agent_approvals(agent_config)
        approvals.setdefault("mode", "auto")
        approvals.setdefault("behavior", "block")
        agent_config["approvals"] = approvals
        agent_config.pop("yolo", None)
        agent_config.pop("skip_cli_confirmations", None)
        # conversation (background operations stay out of its context).
        agent_config["detached"] = True

        if wf.root:
            metadata["root"] = str(Path(wf.root).expanduser().resolve())

        if wf.worktree is not None:
            worktree = wf.worktree if isinstance(wf.worktree, dict) else {}
            metadata["worktree"] = dict(worktree)

            source = _worktree_source(wf)
            if source:
                metadata["worktree_source"] = source
            else:
                logger.warning(
                    "Workflow '%s' enables worktree but no source repository could be inferred",
                    wf.name,
                )

        metadata["agent-config"] = agent_config
        metadata["description"] = f"Workflow sub-agent for '{wf.name}'"
        # ``allow_nested_delegation`` is intentionally NOT forced here: the
        # service-side wf: merge defaults it via setdefault so an explicit
        # opt-out in the metadata survives.

        AgentService.register_subagent(
            agent_name,
            SubAgentConfig(
                name=agent_name,
                prompt=base.prompt if base else "",
                model=model,
                hooks=hooks,
                auto_reap=auto_reap,  # persist for the run; the runner reaps at the end
                metadata=metadata,
            ),
        )
        registered.append(agent_name)
        logger.info("Registered workflow sub-agent '%s'", agent_name)

    return registered


def unregister_workflow_subagents(workflow_configs) -> List[str]:
    """Remove ``wf:{name}`` entries from the agent registry.

    Accepts a list of WorkflowConfig (or plain agent names). The configs stay
    in the module cache so ``/workflows enable`` / session restore can bring
    them back. Returns the names that were actually removed.
    """
    from cecli.helpers.agents.service import AgentService

    registry = AgentService.get_registry()
    removed: List[str] = []
    for item in workflow_configs or []:
        agent_name = item if isinstance(item, str) else f"wf:{item.name}"
        if registry.pop(agent_name, None) is not None:
            removed.append(agent_name)

    return removed


def ensure_wf_agent_registered(name: str) -> Any:
    """Re-register a cached ``wf:`` agent if the registry lost it.

    Used on session restore (analogue of ``ensure_ws_agent_registered``):
    resolves *name* (``wf:{workflow}`` or a bare workflow name) against the
    module cache populated by :func:`register_workflow_subagents`.
    """
    from cecli.helpers.agents.service import AgentService

    agent_name = name if name.startswith("wf:") else f"wf:{name}"
    if agent_name in AgentService.get_registry():
        return agent_name

    wf = _workflow_configs_by_agent.get(agent_name)
    if wf is None:
        return None

    register_workflow_subagents([wf])
    return agent_name if agent_name in AgentService.get_registry() else None


def get_workflow_configs() -> List[Any]:
    """Return the cached WorkflowConfigs from the most recent registrations."""
    return list(_workflow_configs_by_agent.values())


def _worktree_source(wf: Any) -> Optional[str]:
    """Resolve the worktree source repository for *wf*.

    Prefer an explicit ``repo``; otherwise use the normalized ``root``; as a
    last resort use the git top-level of the workflow definition file's
    directory. Returns None when nothing can be inferred.
    """

    if wf.repo:
        return str(wf.repo)

    if wf.root:
        return str(Path(wf.root).expanduser().resolve())

    return _git_toplevel(wf.source_path)


def _git_toplevel(source_path: Optional[str]) -> Optional[str]:
    """Return the git top-level containing *source_path*, if any."""

    if not source_path:
        return None

    directory = Path(source_path).expanduser().resolve().parent

    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if completed.returncode != 0:
        return None

    return completed.stdout.strip() or None


def _resolve_base_agent(base_agent_name: Optional[str], workflow_name: str) -> Any:
    """Resolve the base SubAgentConfig for a workflow, loading built-in defaults if needed."""
    from cecli.helpers.agents.service import AgentService

    target = base_agent_name or "worker"
    registry = AgentService.get_registry()

    if not registry:
        AgentService.build_registry([])
        registry = AgentService.get_registry()

    base = registry.get(target)
    if base is None and target != "worker":
        logger.warning(
            "Workflow '%s' references unknown base_agent '%s'; falling back to 'worker'",
            workflow_name,
            target,
        )
        base = registry.get("worker")

    return base
