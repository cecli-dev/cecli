/** Map decoded SSE payloads and ACP updates onto store transitions. */
import { extract_content_text, parse_message_text, update_kind } from './format.js';
import { push_log, push_toast } from './notices.js';
import { push_cli_event } from './cli-bus.js';
import { push_terminal_log } from './log-bus.js';
import {
  add_permission,
  append_diff_part,
  append_text_chunk,
  append_context_message,
  append_user_message,
  append_thought_chunk,
  append_tool_chunk,
  clear_permissions,
  finalize_assistant,
  has_pending_permissions,
  mark_permission_resolved,
  reset_transcript,
  set_plan,
  upsert_tool,
} from './transcript.js';

import { same_json } from './equality.js';

/** Route one decoded SSE payload. */
export function handle_event(store, payload, hooks = {}) {
  if (!payload || typeof payload !== 'object') return;

  switch (payload.type) {
    case 'status':
      handle_status_event(store, payload);
      break;
    case 'session':
      handle_session_event(store, payload);
      break;
    case 'update':
      if (!update_matches_session(store, payload)) break;
      if (payload.update?.sessionUpdate === 'active_agent_update') {
        if (typeof hooks.on_active_agent === 'function') {
          hooks.on_active_agent(payload.update.agentSessionId || null, payload);
        }
        break;
      }
      if (payload.update?.sessionUpdate === 'command_complete') {
        handle_command_complete(payload.update, hooks);
        break;
      }
      handle_update(store, payload.update || {}, payload.sessionId, payload.bridgeId);
      break;
    case 'permission':
      if (!permission_matches_session(store, payload)) break;
      store.update((state) => show_permission(state, payload));
      break;
    case 'permission_resolved':
      handle_permission_resolved(store, payload, hooks);
      break;
    case 'prompt_done':
      handle_prompt_done(store, payload, hooks);
      break;
    case 'log':
      push_log(store, payload.message, payload.level || 'info');
      push_terminal_log({
        level: payload.level || 'info',
        message: payload.message,
        source: payload.source || payload.level || 'info',
        bridge_id: payload.bridgeId || payload.bridge_id || null,
        ts: payload.ts,
      });
      break;
    case 'details':
      apply_details(store, payload);
      break;
    case 'cli':
      push_cli_event(payload);
      break;
    case 'subagents':
      apply_subagents(store, payload);
      break;
    case 'error':
      handle_error_event(store, payload);
      break;
    default:
      break;
  }
}

/** Add a permission request and put the turn into requires_action. */
function show_permission(state, payload) {
  const next = add_permission(state, payload);
  if (next === state) return state;

  return {
    ...next,
    busy: true,
    turn_state: 'requires_action',
    busy_message: 'Waiting for your approval',
  };
}

/** Status transitions from the bridge. */
function handle_status_event(store, payload) {
  if (store.patch_session) {
    store.patch_session({
      status: payload.status,
      activity: payload.activity,
      activityDetail: payload.detail,
    });
  }
  if (payload.agent) store.update((state) => apply_agent(state, payload.agent));
  if (payload.detail) push_log(store, String(payload.detail), 'info');

  if (payload.status === 'exited') {
    reset_voice(store);
    store.update((state) => {
      const finalized = finalize_assistant(state);
      return {
        ...clear_permissions(finalized),
        busy: false,
        stopping: false,
        busy_message: '',
        turn_state: 'idle',
        retry_available: Boolean(state.last_prompt),
      };
    });
    push_toast(store, 'cecli exited', 'error');
  }

  apply_status(store, payload.status);
}

/** Session creation/replacement resets stale transcript contents. */
function handle_session_event(store, payload) {
  adopt_session(store, payload.sessionId);
  reset_voice(store);
  if (payload.modes) store.update((state) => ({ ...state, modes: payload.modes }));
  if (Array.isArray(payload.configOptions)) {
    replace_config_options(store, payload.configOptions);
  }
}

/** One ACP update, passed through by the bridge. */
function handle_update(store, update, session_id = null, bridge_id = null) {
  if (!update || typeof update !== 'object') return;

  const kind = update_kind(update);
  const quiet = store.state.suppress_transcript;
  const non_transcript = [
    'usage_update',
    'config_option_update',
    'current_mode_update',
    'state_update',
    'subagent_update',
    'voice_update',
  ];
  if (quiet && !non_transcript.includes(kind)) return;

  if (update_kind(update) === 'subagent_update') {
    apply_subagent_update(store, update, bridge_id);
    return;
  }

  const agent_id = agent_for_session(store.state, session_id);

  if (update_kind(update) === 'session_message') {
    const recipient = update.recipientSessionId || session_id;
    const target_session = update.userMessage ? recipient : session_id;
    apply_session_message(store, update, agent_for_session(store.state, target_session));
    return;
  }

  switch (update_kind(update)) {
    case 'agent_message_chunk':
      store.update((state) =>
        append_text_chunk(state, extract_content_text(update.content), agent_id),
      );
      break;
    case 'agent_thought_chunk':
      store.update((state) =>
        append_thought_chunk(state, extract_content_text(update.content), agent_id),
      );
      break;
    case 'tool_call':
      store.update((state) => upsert_tool(state, update, true, agent_id));
      break;
    case 'tool_call_update':
      store.update((state) => upsert_tool(state, update, false, agent_id));
      break;
    case 'tool_call_content_chunk':
      store.update((state) => append_tool_chunk(state, update, agent_id));
      break;
    case 'plan':
      store.update((state) => set_plan(state, update.entries, agent_id));
      break;
    case 'diff':
      store.update((state) => append_diff_part(state, update, agent_id));
      break;
    case 'usage_update':
      store.update((state) => apply_usage(state, update));
      break;
    case 'config_option_update':
      replace_config_options(store, update.configOptions, agent_id);
      break;
    case 'current_mode_update':
      store.update((state) => set_mode(state, update.currentModeId, agent_id));
      break;
    case 'state_update':
      handle_state_update(store, update, agent_id);
      break;
    case 'voice_update':
      handle_voice_update(store, update);
      break;
  }
}

/** Mirror state_update into the composer status line. */
function handle_state_update(store, update, agent_id = null) {
  const next = update.state;

  if (agent_id) {
    store.update((state) => upsert_subagent_state(state, agent_id, next));
    if (next === 'idle') {
      store.update((state) => finalize_assistant(state, agent_id));
    }
    return;
  }

  if (next === 'requires_action') {
    store.update((state) => ({
      ...state,
      activity: 'requires_action',
      busy: true,
      turn_state: 'requires_action',
      busy_message: 'Waiting for your approval',
    }));
  } else if (next === 'running') {
    store.update((state) => ({
      ...state,
      activity: 'running',
      busy: true,
      turn_state: 'running',
      busy_message: 'cecli is working\u2026',
    }));
  } else if (next === 'idle') {
    store.update((state) => {
      const finalized = finalize_assistant(state);
      return {
        ...finalized,
        activity: 'idle',
        busy: false,
        stopping: false,
        turn_state: 'idle',
        busy_message: '',
      };
    });
  }
}

/** Return a recording's UI state to idle without wiping the draft. */
function reset_voice(store) {
  store.update((state) => {
    const voice = state.voice || {};
    if (!voice.active && !voice.partial && voice.phase === 'idle') return state;

    return {
      ...state,
      voice: {
        ...voice,
        active: false,
        phase: 'idle',
        partial: '',
        message: '',
        revision: (voice.revision || 0) + 1,
      },
    };
  });
}

/** Mirror voice recording state and surface failures. */
function handle_voice_update(store, update) {
  const phase = typeof update.state === 'string' ? update.state : 'idle';
  const auto_submitted = Boolean(update.auto_submitted);
  const active = _voice_phase_active(phase, auto_submitted);
  const has_text = typeof update.text === 'string';

  store.update((state) => {
    const previous = state.voice || {};
    const partial = _next_voice_partial(update, phase, previous, has_text);
    const message = _next_voice_message(update, phase, previous, active);

    return {
      ...state,
      voice: {
        active,
        phase,
        partial,
        message,
        auto_submitted: phase === 'final' ? auto_submitted : false,
        language: update.language || previous.language || null,
        revision: (previous.revision || 0) + 1,
      },
    };
  });

  _surface_voice_update(store, update, phase);
}

function _voice_phase_active(phase, auto_submitted) {
  return (
    ['recording', 'preparing', 'transcribing', 'status', 'partial'].includes(phase) ||
    (phase === 'final' && auto_submitted)
  );
}

function _next_voice_partial(update, phase, previous, has_text) {
  if (has_text) return update.text;

  const cleared_for_next =
    phase === 'recording' && (previous.phase === 'final' || previous.auto_submitted);
  return cleared_for_next ? '' : previous.partial || '';
}

function _next_voice_message(update, phase, previous, active) {
  if (typeof update.message === 'string') return update.message;
  if (phase === 'recording') return '';
  return active ? previous.message || '' : '';
}

function _surface_voice_update(store, update, phase) {
  if (phase === 'error' && update.message) {
    push_toast(store, `Voice: ${update.message}`, 'error');
  } else if (phase === 'final' && !String(update.text || '').trim()) {
    push_toast(store, 'No speech detected', 'info');
  }
}

/** Finish a turn after prompt_done. */
function handle_prompt_done(store, payload, hooks) {
  store.update((state) => {
    const base = state.suppress_transcript ? reset_transcript(state) : finalize_assistant(state);
    const finalized = clear_permissions(base);
    return {
      ...finalized,
      activity: 'idle',
      busy: false,
      stopping: false,
      turn_state: 'idle',
      busy_message: '',
      suppress_transcript: false,
      retry_available:
        payload && payload.stopReason === 'cancelled'
          ? Boolean(state.last_prompt)
          : state.retry_available,
    };
  });

  if (payload && payload.stopReason === 'cancelled') push_log(store, 'turn cancelled', 'info');
  if (typeof hooks.on_prompt_done === 'function') hooks.on_prompt_done();
}

/** React to a generation-time command finishing. */
function handle_command_complete(update, hooks) {
  if (typeof hooks.on_command_complete === 'function') {
    hooks.on_command_complete(update.command || '', update);
  }
}

/** React to permission_resolved: keep the chosen card and other pending ones. */
function handle_permission_resolved(store, payload, hooks) {
  const bridge_id = payload.bridgeId || store.state.bridge_id || '';
  const key = bridge_id ? `${bridge_id}:${payload.requestId}` : String(payload.requestId);
  store.update((state) => restore_turn_state(mark_permission_resolved(state, key, payload.optionId)));

  if (typeof hooks.on_permission_resolved === 'function') hooks.on_permission_resolved(key);
}

/** Report bridge errors as toasts, never transcript spam. */
/** Replace registry/details state from one authoritative server snapshot. */
function apply_details(store, payload) {
  const details = payload.details || {};
  if (Array.isArray(payload.subagents)) apply_subagents(store, payload);
  store.update((state) => {
    const next = { ...state };

    if (Array.isArray(details.skills) && !same_json(details.skills, state.skills)) {
      next.skills = details.skills;
    }

    if (Array.isArray(details.mcpServers) && !same_json(details.mcpServers, state.mcp_servers)) {
      next.mcp_servers = details.mcpServers;
    }

    if (Array.isArray(details.workflows) && !same_json(details.workflows, state.workflows)) {
      next.workflows = details.workflows;
    }

    if (
      Array.isArray(details.contextFiles) &&
      !same_json(details.contextFiles, state.context_files)
    ) {
      next.context_files = details.contextFiles;
    }

    if (
      typeof details.voiceAutoSubmit === 'boolean' &&
      details.voiceAutoSubmit !== state.voice_auto_submit
    ) {
      next.voice_auto_submit = details.voiceAutoSubmit;
    }

    const changed =
      next.skills !== state.skills ||
      next.mcp_servers !== state.mcp_servers ||
      next.workflows !== state.workflows ||
      next.context_files !== state.context_files ||
      next.voice_auto_submit !== state.voice_auto_submit;

    if (!changed) return details.usage ? apply_usage(state, details.usage) : state;
    return details.usage ? apply_usage(next, details.usage) : next;
  });
}

function handle_error_event(store, payload) {
  const message = payload.message || 'Unknown bridge error';
  store.update((state) => ({ ...state, retry_available: Boolean(state.last_prompt) }));
  push_log(store, message, 'error');
  push_toast(store, message, 'error');
}

/** Adopt a session id, clearing stale transcript when it changes. */
export function adopt_session(store, session_id) {
  if (!session_id) return;

  let restarted = false;

  store.update((state) => {
    if (state.session_id && state.session_id !== session_id) {
      restarted = true;
      return { ...reset_transcript(state, false), session_id };
    }

    if (state.session_id === session_id) return state;
    return { ...state, session_id };
  });

  if (restarted) push_toast(store, 'Session restarted', 'info');
}

/** Set the visible bridge status, collapsing the turn when the child exits. */
export function apply_status(store, status) {
  store.update((state) => {
    const next_status = status || state.status;
    const exited = next_status === 'exited';

    if (state.status === next_status && (!exited || !state.busy)) return state;

    return {
      ...state,
      status: next_status,
      busy: exited ? false : state.busy,
      stopping: exited ? false : state.stopping,
      busy_message: exited ? '' : state.busy_message,
    };
  });
}

/** Update agent name/version. */
export function apply_agent(state, agent) {
  if (!agent) return state;

  const name = agent.name || state.agent.name;
  const version = agent.version || '';

  if (state.agent.name === name && state.agent.version === version) return state;
  return { ...state, agent: { name, version } };
}

/** Update the workspace path display. */
export function set_workspace(state, path) {
  if (typeof path !== 'string' || !path || state.workspace === path) return state;
  return { ...state, workspace: path };
}

/** Merge a usage_update payload. */
export function apply_usage(state, update) {
  if (!update || typeof update !== 'object') return state;

  const usage = { ...state.usage };
  let changed = false;

  for (const key of [
    'tokens_sent',
    'tokens_received',
    'tokens_cached',
    'context_used',
    'context_size',
  ]) {
    const value = Number(update[key]);
    if (Number.isFinite(value) && usage[key] !== value) {
      usage[key] = value;
      changed = true;
    }
  }

  const used = Number(update.used ?? update.context_used);
  const size = Number(update.size ?? update.context_size);
  if (Number.isFinite(used) && usage.used !== used) {
    usage.used = used;
    changed = true;
  }
  if (Number.isFinite(size) && usage.size !== size) {
    usage.size = size;
    changed = true;
  }
  if (update.cost !== undefined && usage.cost !== update.cost) {
    usage.cost = update.cost;
    changed = true;
  }
  if (update.model !== undefined && usage.model !== update.model) {
    usage.model = update.model;
    changed = true;
  }
  if (update.stats !== undefined && usage.stats !== update.stats) {
    usage.stats = update.stats;
    changed = true;
  }

  if (update.cache_hit_ratio !== undefined) {
    const ratio = update.cache_hit_ratio === null ? null : Number(update.cache_hit_ratio);
    const value = ratio !== null && Number.isFinite(ratio) ? ratio : null;
    if (usage.cache_hit_ratio !== value) {
      usage.cache_hit_ratio = value;
      changed = true;
    }
  }

  if (!changed) return state;
  return { ...state, usage };
}

/** Replace the config option list, scoped to an agent when one is given. */
export function replace_config_options(store, options, session_id = null) {
  if (!Array.isArray(options)) return;

  store.update((state) => {
    if (session_id) {
      const agent_config_options = {
        ...state.agent_config_options,
        [session_id]: options,
      };
      return state.agent_config_options?.[session_id] === options
        ? state
        : { ...state, agent_config_options };
    }

    return state.config_options === options ? state : { ...state, config_options: options };
  });
}

/** Reflect current_mode_update into the matching option list. */
export function set_mode(state, current_mode_id, session_id = null) {
  if (current_mode_id === undefined || current_mode_id === null) return state;

  const value = String(current_mode_id);
  const source = session_id
    ? state.agent_config_options?.[session_id]
    : state.config_options;
  let changed = false;
  const config_options = (source || []).map((option) => {
    if (option.id !== 'mode') return option;
    if (String(option.currentValue) === value) return option;
    changed = true;
    return { ...option, currentValue: current_mode_id };
  });

  if (!changed) return state;
  if (session_id) {
    return {
      ...state,
      agent_config_options: { ...state.agent_config_options, [session_id]: config_options },
    };
  }

  return { ...state, config_options };
}

/** Store the per-agent registries and options carried by a subagent entry. */
export function apply_agent_details(state, agents) {
  let agent_config_options = state.agent_config_options;
  let agent_skills = state.agent_skills;
  let agent_mcp_servers = state.agent_mcp_servers;

  for (const agent of agents || []) {
    if (!agent?.sessionId) continue;

    if (
      Array.isArray(agent.configOptions) &&
      !same_json(agent.configOptions, agent_config_options?.[agent.sessionId])
    ) {
      if (agent_config_options === state.agent_config_options) {
        agent_config_options = { ...state.agent_config_options };
      }

      agent_config_options[agent.sessionId] = agent.configOptions;
    }

    if (Array.isArray(agent.skills) && !same_json(agent.skills, agent_skills?.[agent.sessionId])) {
      if (agent_skills === state.agent_skills) {
        agent_skills = { ...state.agent_skills };
      }

      agent_skills[agent.sessionId] = agent.skills;
    }

    if (
      Array.isArray(agent.mcpServers) &&
      !same_json(agent.mcpServers, agent_mcp_servers?.[agent.sessionId])
    ) {
      if (agent_mcp_servers === state.agent_mcp_servers) {
        agent_mcp_servers = { ...state.agent_mcp_servers };
      }

      agent_mcp_servers[agent.sessionId] = agent.mcpServers;
    }
  }

  return { agent_config_options, agent_skills, agent_mcp_servers };
}

/** The sub-agent session id an update belongs to, or null for the primary. */
function agent_for_session(state, session_id) {
  if (!session_id) return null;
  if (state.session_id && session_id === state.session_id) return null;
  return (state.subagents || []).some((agent) => agent.sessionId === session_id)
    ? session_id
    : null;
}

/** Merge one subagent announcement, state change or removal into the tree. */
function apply_subagent_update(store, update, bridge_id = null) {
  const session_id = update.sessionId;
  if (!session_id) return;

  store.update((state) => {
    const agents = state.subagents || [];
    const existing = agents.find((agent) => agent.sessionId === session_id) || {
      sessionId: session_id,
    };

    if (update.capabilities === null) {
      return {
        ...state,
        active_agent_session_id:
          state.active_agent_session_id === session_id ? null : state.active_agent_session_id,
        subagents: agents.map((agent) =>
          agent.sessionId === session_id
            ? { ...agent, removed: true, running: false, state: 'idle' }
            : agent,
        ),
      };
    }

    const next_agent = { ...existing, removed: false };
    if (update.title) next_agent.title = update.title;
    if (update.description) next_agent.description = update.description;
    if (update.capabilities) next_agent.announced = true;
    if (update.state && typeof update.state === 'object') {
      next_agent.state = update.state.state || 'idle';
      next_agent.running = next_agent.state === 'running';
      if (update.state.stopReason) next_agent.stopReason = update.state.stopReason;
      if (update.state.error) next_agent.error = update.state.error;
    }

    const next_agents = agents.some((agent) => agent.sessionId === session_id)
      ? agents.map((agent) => (agent.sessionId === session_id ? next_agent : agent))
      : [...agents, next_agent];

    return {
      ...state,
      subagents: next_agents,
      subagent_transcripts: state.subagent_transcripts[session_id]
        ? state.subagent_transcripts
        : { ...state.subagent_transcripts, [session_id]: [] },
    };
  });

  if (bridge_id && store.patch_session) {
    store.patch_session(bridge_id, {
      subagents: store.state.subagents,
    });
  }
}

/** Replace the sub-agent tree from a server snapshot/event. */
function apply_subagents(store, payload) {
  const incoming = Array.isArray(payload.subagents) ? payload.subagents : [];
  store.update((state) => {
    const by_id = new Map((state.subagents || []).map((agent) => [agent.sessionId, agent]));
    for (const agent of incoming) {
      if (!agent?.sessionId) continue;
      by_id.set(agent.sessionId, { ...by_id.get(agent.sessionId), ...agent, removed: false });
    }

    const next_subagents = [...by_id.values()];
    const subagents = same_json(next_subagents, state.subagents)
      ? state.subagents
      : next_subagents;
    const current_transcripts = state.subagent_transcripts || {};
    let subagent_transcripts = current_transcripts;

    for (const agent of incoming) {
      if (agent?.sessionId && !subagent_transcripts[agent.sessionId]) {
        subagent_transcripts = { ...subagent_transcripts, [agent.sessionId]: [] };
      }
    }

    const active_agent_session_id =
      state.active_agent_session_id && by_id.has(state.active_agent_session_id)
        ? state.active_agent_session_id
        : null;

    return {
      ...state,
      active_agent_session_id,
      subagents,
      ...apply_agent_details(state, incoming),
      subagent_transcripts,
    };
  });

  if (payload.bridgeId && store.patch_session) {
    store.patch_session(payload.bridgeId, { subagents: incoming });
  }
}

function upsert_subagent_state(state, session_id, next_state) {
  return {
    ...state,
    subagents: (state.subagents || []).map((agent) =>
      agent.sessionId === session_id
        ? { ...agent, state: next_state, running: next_state === 'running' }
        : agent,
    ),
  };
}

/** A message between agents, rendered in the receiving transcript. */
function apply_session_message(store, update, agent_id) {
  const raw = extract_content_text(update.content);
  const parsed = parse_message_text(raw);
  if (!parsed.text) return;

  const is_user = Boolean(update.userMessage) || parsed.is_user;
  const title = context_title(parsed.context_name);

  store.update((state) =>
    is_user
      ? append_user_message(state, parsed.text, agent_id)
      : append_context_message(
          state,
          parsed.text,
          agent_id,
          title,
          sender_label(state, update.senderSessionId) || parsed.from,
        ),
  );
}

/** Human title for a context envelope name such as ``sub_agent_result``. */
function context_title(name) {
  const value = String(name || '').trim();
  if (!value) return 'Agent message';

  const label = value.replace(/[_-]+/g, ' ').trim();
  return label.charAt(0).toUpperCase() + label.slice(1);
}

/** Human label for the session that sent an inter-agent message. */
function sender_label(state, sender_session_id) {
  if (!sender_session_id) return '';
  if (state.session_id && sender_session_id === state.session_id) return 'Main';

  const agent = (state.subagents || []).find(
    (item) => item.sessionId === sender_session_id,
  );
  return agent?.title || agent?.name || String(sender_session_id);
}

/** Whether an update belongs to the session currently on screen. */
function update_matches_session(store, payload) {
  if (!payload || !payload.update) return false;
  if (!payload.sessionId) return true;

  const state = store.state;
  if (!state.session_id) return false;
  if (payload.sessionId === state.session_id) return true;
  return state.subagents.some((agent) => agent.sessionId === payload.sessionId);
}

/** Whether a permission request belongs to the session currently on screen. */
function permission_matches_session(store, payload) {
  if (!payload || payload.requestId === undefined) return false;
  if (!payload.sessionId) return true;

  const state = store.state;
  if (!state.session_id || payload.sessionId === state.session_id) return true;
  return state.subagents.some((agent) => agent.sessionId === payload.sessionId);
}

/** Return to running/idle once no permission cards remain. */
export function restore_turn_state(state) {
  if (has_pending_permissions(state)) return state;

  const turn_state = state.busy ? 'running' : 'idle';
  const busy_message = state.busy ? 'cecli is working…' : '';

  if (state.turn_state === turn_state && state.busy_message === busy_message) return state;
  return { ...state, turn_state, busy_message };
}
