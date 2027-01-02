/** Merge an authoritative /api/state snapshot into one bridge view. */
import {
  apply_agent,
  apply_agent_details,
  apply_status,
  apply_usage,
  replace_config_options,
  restore_turn_state,
  set_workspace,
} from './events.js';
import { add_permission, has_pending_permissions } from './transcript.js';
import { same_json } from './equality.js';

export function apply_snapshot(store, snapshot, bridge_id = null, prune_keys = null) {
  if (!snapshot || typeof snapshot !== 'object') return;

  const target = bridge_id || snapshot.bridgeId || store.active_bridge_id || '';
  if (Array.isArray(snapshot.sessions)) {
    store.set_sessions(snapshot.sessions);
  }
  if (!store.active_bridge_id && target) store.set_active(target);

  const scoped = store.scoped(target);
  scoped.update((state) => set_workspace(state, snapshot.workspace));
  scoped.update((state) => (state.bridge_id === target ? state : { ...state, bridge_id: target }));
  if (snapshot.terminal) {
    scoped.update((state) => {
      const terminal = same_json(snapshot.terminal, state.terminal)
        ? state.terminal
        : snapshot.terminal;

      return terminal === state.terminal ? state : { ...state, terminal };
    });
  }
  if (snapshot.cliPane) {
    scoped.update((state) => {
      const cliPane = { ...state.cliPane, ...snapshot.cliPane };
      return same_json(cliPane, state.cliPane) ? state : { ...state, cliPane };
    });
  }
  if (snapshot.cli) {
    scoped.update((state) => {
      const current = state.cli || {};
      const terminals = prefer_unchanged(current.terminals, snapshot.cli.terminals);
      const background = prefer_unchanged(current.background, snapshot.cli.background);

      if (terminals === current.terminals && background === current.background) return state;
      return { ...state, cli: { terminals, background } };
    });
  }
  if (snapshot.sessionId !== undefined) {
    scoped.update((state) => ({ ...state, session_id: snapshot.sessionId }));
  }
  if (snapshot.title) scoped.update((state) => ({ ...state, title: snapshot.title }));
  if (typeof snapshot.cwd === 'string') {
    scoped.update((state) => ({ ...state, cwd: snapshot.cwd }));
  }
  if (typeof snapshot.gitBranch === 'string') {
    scoped.update((state) => ({ ...state, git_branch: snapshot.gitBranch }));
  }
  if (snapshot.agent) scoped.update((state) => apply_agent(state, snapshot.agent));
  if (snapshot.modes) {
    scoped.update((state) =>
      same_json(snapshot.modes, state.modes) ? state : { ...state, modes: snapshot.modes },
    );
  }
  if (Array.isArray(snapshot.configOptions)) {
    replace_config_options(scoped, snapshot.configOptions);
  }
  _apply_voice_snapshot(scoped, snapshot);

  scoped.update((state) => ({
    ...state,
    activity: snapshot.activity || state.activity,
    activity_detail:
      snapshot.activityDetail || (snapshot.status === 'exited' ? snapshot.detail || '' : ''),
    subagents: prefer_unchanged(state.subagents, snapshot.subagents),
    ...apply_agent_details(
      state,
      Array.isArray(snapshot.subagents) ? snapshot.subagents : state.subagents,
    ),
    skills: prefer_unchanged(state.skills, snapshot.skills),
    mcp_servers: prefer_unchanged(state.mcp_servers, snapshot.mcpServers),
    hooks: prefer_unchanged(state.hooks, snapshot.hooks),
    workflows: prefer_unchanged(state.workflows, snapshot.workflows),
    context_files: prefer_unchanged(state.context_files, snapshot.contextFiles),
    voice_auto_submit:
      typeof snapshot.voiceAutoSubmit === 'boolean'
        ? snapshot.voiceAutoSubmit
        : state.voice_auto_submit,
    details_supported:
      snapshot.detailsSupported === undefined
        ? state.details_supported
        : snapshot.detailsSupported,
  }));

  if (typeof snapshot.busy === 'boolean') {
    scoped.update((state) => {
      if (snapshot.busy) {
        const pending = has_pending_permissions(state);
        return {
          ...state,
          busy: true,
          stopping: state.stopping,
          turn_state: pending ? 'requires_action' : 'running',
          busy_message: state.stopping
            ? 'Stopping…'
            : pending
              ? 'Waiting for your approval'
              : 'cecli is working…',
        };
      }

      return { ...state, busy: false, stopping: false, turn_state: 'idle', busy_message: '' };
    });
  }

  if (snapshot.usage) scoped.update((state) => apply_usage(state, snapshot.usage));
  if (Array.isArray(snapshot.permissions)) {
    const permissions = snapshot.permissions;
    scoped.update((state) => {
      const keys = new Set(
        permissions.map((permission) =>
          permission.bridgeId || target
            ? `${permission.bridgeId || target}:${permission.requestId}`
            : String(permission.requestId),
        ),
      );
      const kept = state.permissions.filter(
        (entry) =>
          prune_keys === null
            ? keys.has(entry.key)
            : !prune_keys.has(entry.key) || keys.has(entry.key),
      );
      return kept.length === state.permissions.length
        ? state
        : { ...state, permissions: kept };
    });

    for (const permission of permissions) {
      scoped.update((state) => add_permission(state, { ...permission, bridgeId: target }));
    }
  }

  apply_status(scoped, snapshot.status);
  scoped.update((state) => (state.stopping ? state : restore_turn_state(state)));
}

function prefer_unchanged(current, incoming) {
  return Array.isArray(incoming) && !same_json(incoming, current) ? incoming : current;
}

function _apply_voice_snapshot(scoped, snapshot) {
  const voice_phases = ['recording', 'preparing', 'transcribing', 'status', 'partial'];
  if (
    !snapshot.voice ||
    typeof snapshot.voice !== 'object' ||
    !voice_phases.includes(snapshot.voice.state)
  ) {
    return;
  }

  scoped.update((state) => {
    const phase = snapshot.voice.state || state.voice.phase || 'idle';
    const partial =
      typeof snapshot.voice.text === 'string' ? snapshot.voice.text : state.voice.partial;
    const message = snapshot.voice.message || state.voice.message || '';
    if (state.voice.active && partial.length < (state.voice.partial || '').length) {
      return state;
    }

    if (
      state.voice.phase === phase &&
      state.voice.partial === partial &&
      state.voice.message === message
    ) {
      return state;
    }

    return {
      ...state,
      voice: {
        ...state.voice,
        ...snapshot.voice,
        phase,
        partial,
        message,
        active: voice_phases.includes(phase),
        revision: (state.voice.revision || 0) + 1,
      },
    };
  });
}
