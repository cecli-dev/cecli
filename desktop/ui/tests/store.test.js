import assert from 'node:assert/strict';
import test from 'node:test';

import { handle_event } from '../src/core/events.js';
import { apply_snapshot } from '../src/core/snapshot.js';
import { group_context_files, voice_span } from '../src/core/format.js';
import { create_initial_state } from '../src/core/state.js';
import { Store, selectors } from '../src/core/store.js';

function create_store() {
  return new Store(create_initial_state());
}

test('identical session and workspace polls keep references and skip emits', async () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1', status: 'ready' }], 8);
  store.set_workspaces([{ path: '/tmp/one' }]);
  await Promise.resolve();

  let emits = 0;
  const sessions = store.sessions;
  const workspaces = store.workspaces;
  store.subscribe(() => {
    emits += 1;
  });

  store.set_sessions([{ bridgeId: 's1', status: 'ready' }], 8);
  store.set_workspaces([{ path: '/tmp/one' }]);
  await Promise.resolve();

  assert.equal(emits, 0);
  assert.equal(store.sessions, sessions);
  assert.equal(store.workspaces, workspaces);
});

test('repeated details and snapshots do not bump the bridge revision', async () => {
  const store = create_store();
  store.set_active('s1');
  const details = {
    type: 'details',
    bridgeId: 's1',
    details: { skills: [], mcpServers: [], workflows: [], contextFiles: [], usage: {} },
    subagents: [],
  };
  const snapshot = {
    status: 'ready',
    busy: false,
    activity: 'idle',
    subagents: [],
    skills: [],
    mcpServers: [],
    hooks: [],
    workflows: [],
    contextFiles: [],
  };

  handle_event(store, details);
  apply_snapshot(store, snapshot, 's1');
  await Promise.resolve();
  const before = store.revision('s1');

  handle_event(store, JSON.parse(JSON.stringify(details)));
  apply_snapshot(store, JSON.parse(JSON.stringify(snapshot)), 's1');
  await Promise.resolve();

  assert.equal(store.revision('s1'), before);
});

test('no-op reducers do not bump the bridge revision', () => {
  const store = create_store();
  store.set_active('s1');
  const before = store.revision('s1');

  store.update((state) => state);
  store.update((state) => ({ ...state }));

  assert.equal(store.revision('s1'), before);
});

test('background events survive until the sessions frame arrives', () => {
  const store = create_store();
  store.update_for('s9', (state) => ({ ...state, status: 'ready', session_id: 'acp-9' }));

  store.set_sessions([{ bridgeId: 's9', status: 'ready', sessionId: 'acp-9' }], 8);

  assert.equal(store.active_bridge_id, 's9');
  assert.equal(store.state.status, 'ready');
  assert.equal(store.state.session_id, 'acp-9');
});

test('switching seeds a new view from the sidebar summary', () => {
  const store = create_store();
  store.set_sessions(
    [
      { bridgeId: 's1', title: 'one', status: 'ready', sessionId: 'a', busy: false },
      { bridgeId: 's2', title: 'two', status: 'ready', sessionId: 'b', busy: true },
    ],
    8,
  );

  store.set_active('s2');

  assert.equal(store.state.bridge_id, 's2');
  assert.equal(store.state.title, 'two');
  assert.equal(store.state.session_id, 'b');
  assert.equal(store.state.busy, true);
});

test('unknown bridges get a blank view instead of the active one', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1', status: 'ready', sessionId: 'a' }], 8);

  assert.equal(store.state_for('missing').status, 'starting');
  assert.notEqual(store.state_for('missing').bridge_id, 's1');
});

test('a permission arriving during a snapshot fetch survives the prune', () => {
  const store = create_store();
  store.set_active('s1');
  store.update((state) => ({ ...state, session_id: 's1' }));
  const prune_keys = new Set(store.state.permissions.map((entry) => entry.key));
  handle_event(store, {
    type: 'permission',
    bridgeId: 's1',
    requestId: 7,
    sessionId: 's1',
    toolCall: {},
    options: [],
  });

  apply_snapshot(
    store,
    { status: 'ready', busy: true, sessionId: 's1', permissions: [] },
    's1',
    prune_keys,
  );

  assert.equal(store.state.permissions.length, 1);
});

test('root patch_session defaults to the active bridge', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1', activity: 'idle' }], 8);

  store.patch_session({ activity: 'running', busy: true });

  assert.equal(store.sessions[0].activity, 'running');
  assert.equal(store.sessions[0].busy, true);
});

test('connection state is shared across bridge views', () => {
  const store = create_store();
  store.update((state) => ({ ...state, connected: true, had_connection: true }));
  store.set_sessions(
    [{ bridgeId: 's1' }, { bridgeId: 's2' }],
    8,
  );

  assert.equal(store.state.connected, true);
  assert.equal(store.state.had_connection, true);

  store.set_active('s2');
  assert.equal(store.state.connected, true);

  store.update((state) => ({ ...state, connected: false }));
  assert.equal(store.state_for('s1').connected, false);
  assert.equal(store.state_for('s2').connected, false);
});

test('reconnect updates the shared connection after switching bridges', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1' }, { bridgeId: 's2' }], 8);
  store.update((state) => ({ ...state, connected: true, had_connection: true }));

  store.set_active('s2');
  store.update((state) => ({ ...state, connected: false }));
  store.set_active('s1');

  const revision = store.revision('s1');
  store.update((state) => ({
    ...state,
    connected: true,
    had_connection: true,
    disconnect_notified: false,
  }));

  assert.equal(store.state.connected, true);
  assert.equal(store.state.had_connection, true);
  assert.equal(store.revision('s1'), revision);
});

test('composer status labels a running main agent as running', () => {
  const store = create_store();

  store.update((state) => ({
    ...state,
    busy: true,
    turn_state: 'running',
    busy_message: 'cecli is working…',
  }));

  assert.deepEqual(selectors.composer_status(store.state), {
    turn_state: 'running',
    label: 'running',
    kind: 'state',
  });
});

test('composer status reflects the active sub-agent instead of the main turn', () => {
  const store = create_store();

  store.update((state) => ({
    ...state,
    busy: true,
    turn_state: 'idle',
    subagents: [{ sessionId: 'agent-1', running: true, state: 'running' }],
    active_agent_session_id: 'agent-1',
  }));

  assert.deepEqual(selectors.composer_status(store.state), {
    turn_state: 'running',
    label: 'running',
    kind: 'state',
  });
});

test('composer status keeps the stopping message while the turn winds down', () => {
  const store = create_store();

  store.update((state) => ({
    ...state,
    busy: true,
    stopping: true,
    turn_state: 'running',
    busy_message: 'Stopping…',
  }));

  assert.deepEqual(selectors.composer_status(store.state), {
    turn_state: 'running',
    label: 'Stopping…',
    kind: 'message',
  });
});

test('composer status keeps an approval prompt on the amber state', () => {
  const store = create_store();

  store.update((state) => ({
    ...state,
    busy: true,
    turn_state: 'requires_action',
    busy_message: 'Waiting for your approval',
  }));

  assert.deepEqual(selectors.composer_status(store.state), {
    turn_state: 'requires_action',
    label: 'Waiting for your approval',
    kind: 'message',
  });
});


test('active context files follow the selected agent', () => {
  const store = create_store();
  store.update((state) => ({
    ...state,
    context_files: [{ path: 'README.md' }],
    subagents: [{ sessionId: 'agent-1', contextFiles: [{ path: 'src/app.js' }] }],
    active_agent_session_id: null,
  }));

  assert.deepEqual(selectors.active_context_files(store.state), [{ path: 'README.md' }]);

  store.update((state) => ({ ...state, active_agent_session_id: 'agent-1' }));
  assert.deepEqual(selectors.active_context_files(store.state), [{ path: 'src/app.js' }]);
});

test('context files group into rules, text, and artifacts', () => {
  const groups = group_context_files([
    { path: 'AGENTS.md' },
    { path: 'src/app.js' },
    { path: 'diagram.png' },
    { path: 'notes.txt', kind: 'rules' },
  ]);

  assert.deepEqual(
    groups.map((group) => group.items.map((item) => item.path)),
    [
      ['AGENTS.md', 'notes.txt'],
      ['src/app.js'],
      ['diagram.png'],
    ],
  );
});

test('background terminal updates stay out of the active view', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1' }, { bridgeId: 's2' }], 8);
  store.set_active('s1');
  store.update((state) => ({
    ...state,
    terminal: { ...state.terminal, terminals: [{ id: 'term:s1:1' }] },
  }));

  store.set_active('s2');
  store.update_for('s1', (state) => ({
    ...state,
    terminal: { ...state.terminal, terminals: [{ id: 'term:s1:2' }] },
  }));

  assert.deepEqual(store.state.terminal.terminals, []);
  assert.deepEqual(store.state_for('s1').terminal.terminals, [{ id: 'term:s1:2' }]);
});
test('closing a session forgets its cached view and revision', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1' }, { bridgeId: 's2' }], 8);
  store.set_active('s2');
  store.update((state) => ({ ...state, status: 'ready' }));
  assert.ok(store.revision('s2') > 0);

  store.remove_session('s2');

  assert.equal(store.revision('s2'), 0);
  assert.equal(store.state_for('s2').status, 'starting');
});

test('a sessions frame prunes views for bridges that disappeared', () => {
  const store = create_store();
  store.set_sessions([{ bridgeId: 's1' }, { bridgeId: 's2' }], 8);
  store.update_for('s2', (state) => ({ ...state, status: 'ready' }));
  assert.ok(store.revision('s2') > 0);

  store.set_sessions([{ bridgeId: 's1' }], 8);

  assert.equal(store.revision('s2'), 0);
  assert.equal(store.state_for('s2').status, 'starting');
});


test('voice updates patch phase, partial text and the active flag', async () => {
  const store = create_store();
  store.set_active('s1');
  store.update((state) => ({ ...state, session_id: 's1' }));

  handle_event(store, {
    type: 'update',
    bridgeId: 's1',
    update: { sessionUpdate: 'voice_update', state: 'partial', text: 'hello' },
  });
  await Promise.resolve();

  assert.equal(store.state.voice.phase, 'partial');
  assert.equal(store.state.voice.partial, 'hello');
  assert.equal(store.state.voice.active, true);
  assert.equal(store.state.voice.revision, 1);

  handle_event(store, {
    type: 'update',
    bridgeId: 's1',
    update: { sessionUpdate: 'voice_update', state: 'final', text: 'hello world' },
  });
  await Promise.resolve();

  assert.equal(store.state.voice.phase, 'final');
  assert.equal(store.state.voice.partial, 'hello world');
  assert.equal(store.state.voice.active, false);
  assert.equal(store.state.voice.revision, 2);
});


test('voice_span follows the live transcript through user edits', () => {
  assert.deepEqual(voice_span('hello', { start: 0, end: 0 }, ''), { start: 0, end: 0 });
  assert.deepEqual(voice_span('hello', { start: 0, end: 5 }, 'hello'), { start: 0, end: 5 });

  // Text deleted before the transcript shifts it left.
  assert.deepEqual(voice_span('90hello', { start: 10, end: 15 }, 'hello'), { start: 2, end: 7 });
  // Text inserted before the transcript shifts it right.
  assert.deepEqual(voice_span('pre hello post', { start: 0, end: 5 }, 'hello'), {
    start: 4,
    end: 9,
  });
  // Edited inside: keep the old span so the next partial replaces it instead of duplicating.
  assert.deepEqual(voice_span('hexlo', { start: 0, end: 5 }, 'hello'), { start: 0, end: 5 });
});

test('voiceAutoSubmit updates from snapshots and details events', () => {
  const store = create_store();

  assert.equal(store.state.voice_auto_submit, false);

  apply_snapshot(store, { bridgeId: 'b1', sessionId: 's1', voiceAutoSubmit: true });
  assert.equal(store.state.voice_auto_submit, true);

  handle_event(store, {
    type: 'details',
    details: { voiceAutoSubmit: false },
  });
  assert.equal(store.state.voice_auto_submit, false);

  handle_event(store, {
    type: 'details',
    details: { voiceAutoSubmit: true },
  });
  assert.equal(store.state.voice_auto_submit, true);
});
