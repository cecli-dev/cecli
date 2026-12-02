import assert from 'node:assert/strict';
import test from 'node:test';

import { parent_activity } from '../src/components/session-sidebar.js';

function parent_state(overrides = {}) {
  return {
    activity: 'idle',
    busy: false,
    turn_state: 'idle',
    subagents: [],
    ...overrides,
  };
}

test('a running sub-agent never marks the parent running', () => {
  const state = parent_state({
    subagents: [{ sessionId: 'child', state: 'running', running: true }],
  });

  assert.equal(parent_activity(state, { status: 'ready' }, true), 'idle');
});

test('the parent running badge comes from the parent busy flag', () => {
  const state = parent_state({ activity: 'running', busy: true, turn_state: 'running' });

  assert.equal(parent_activity(state, { status: 'ready' }, true), 'running');
});

test('only the parent turn_state shows requires action', () => {
  const state = parent_state({ turn_state: 'requires_action', busy: true });
  assert.equal(parent_activity(state, { status: 'ready' }, true), 'requires action');

  const child_pending = parent_state({
    subagents: [{ sessionId: 'child', state: 'requires_action', running: false }],
  });
  assert.equal(parent_activity(child_pending, { status: 'ready' }, true), 'idle');
});

test('inactive sessions report their own backend activity', () => {
  const state = parent_state({ busy: true, turn_state: 'running' });

  assert.equal(parent_activity(state, { activity: 'running' }, false), 'running');
  assert.equal(parent_activity(state, { status: 'stopped' }, false), 'stopped');
  assert.equal(parent_activity(state, {}, false), 'idle');
});

test('an active parent without activity falls back to the item', () => {
  assert.equal(parent_activity(parent_state({ activity: '' }), { activity: 'ready' }, true), 'ready');
  assert.equal(
    parent_activity(parent_state({ activity: 'starting' }), { status: 'ready' }, true),
    'ready',
  );
});
