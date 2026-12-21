import assert from 'node:assert/strict';
import test from 'node:test';

import { Session } from '../src/core/session.js';
import { create_initial_state } from '../src/core/state.js';
import { Store } from '../src/core/store.js';

function response(body, ok = true, status = 200) {
  return { ok, status, json: async () => body };
}

function with_fast_timers(callback) {
  const real_raf = globalThis.requestAnimationFrame;
  const real_set_timeout = globalThis.setTimeout;
  globalThis.requestAnimationFrame = (fn) => fn();
  globalThis.setTimeout = (fn) => {
    fn();
    return 0;
  };

  return Promise.resolve()
    .then(callback)
    .finally(() => {
      globalThis.requestAnimationFrame = real_raf;
      globalThis.setTimeout = real_set_timeout;
    });
}

test('send_prompt appends the user turn and marks the session busy', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({ ...state, status: 'ready' }));
    const session = new Session(store);
    store.set_sessions([{ bridgeId: 'b1', status: 'ready' }], 8);
    globalThis.fetch = async () => response({ ok: true }, true, 202);

    assert.equal(await session.send_prompt('hello'), true);
    assert.equal(store.state.transcript.length, 1);
    assert.equal(store.state.transcript[0].text, 'hello');
    assert.equal(store.state.busy, true);
    assert.equal(store.state.last_prompt, 'hello');
    assert.equal(store.state.retry_available, false);
  });
});

test('send_prompt steers while the session is busy', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.set_sessions([{ bridgeId: 'b1', status: 'ready', busy: true }], 8);
    store.update((state) => ({ ...state, status: 'ready', busy: true }));
    const session = new Session(store);
    globalThis.fetch = async () => response({ ok: true, steered: true }, true, 202);

    assert.equal(await session.send_prompt('more'), true);
    assert.equal(store.state.busy, true);
    assert.equal(store.state.transcript.length, 0);
    assert.equal(store.state.last_prompt, 'more');
    assert.equal(store.state.retry_available, false);
  });
});

test('send_prompt with interrupt passes interrupt flag and starts a fresh turn', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.set_sessions([{ bridgeId: 'b1', status: 'ready', busy: true }], 8);
    store.update((state) => ({ ...state, status: 'ready', busy: true }));
    const session = new Session(store);
    let captured = null;
    globalThis.fetch = async (_url, init) => {
      captured = JSON.parse(init.body);
      return response({ ok: true, steered: false }, true, 202);
    };

    assert.equal(await session.send_prompt('new voice turn', { interrupt: true }), true);
    assert.deepEqual(captured, { bridgeId: 'b1', text: 'new voice turn', interrupt: true });
    assert.equal(store.state.busy, true);
    assert.equal(store.state.stopping, false);
    assert.equal(store.state.transcript.length, 1);
    assert.equal(store.state.transcript[0].text, 'new voice turn');
  });
});

test('a rejected prompt preserves retry state without adding a turn', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({ ...state, status: 'ready' }));
    const session = new Session(store);
    globalThis.fetch = async () => response({ ok: false, error: 'busy' }, false, 409);
    store.set_sessions([{ bridgeId: 'b1', status: 'ready' }], 8);

    assert.equal(await session.send_prompt('hello'), false);
    assert.equal(store.state.transcript.length, 0);
    assert.equal(store.state.busy, false);
    assert.equal(store.state.last_prompt, 'hello');
    assert.equal(store.state.retry_available, true);
  });
});

test('new_chat clears the transcript and session id', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({
      ...state,
      status: 'ready',
      workspace: '/tmp/project',
      session_id: 'old',
      transcript: [{ id: 'u', type: 'user', text: 'old' }],
    }));
    const session = new Session(store);
    globalThis.fetch = async () => response({ ok: true }, true, 202);

    await session.new_chat();
    assert.equal(store.state.session_id, null);
    assert.equal(store.state.transcript.length, 0);
    assert.equal(store.state.new_chat_pending, false);
  });
});

test('a workflow run uses the primary transcript', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.set_sessions([{ bridgeId: 'b1', title: 'one' }], 8);
    store.update((state) => ({
      ...state,
      status: 'ready',
      active_agent_session_id: 'child',
    }));
    const session = new Session(store);
    globalThis.fetch = async () => response({ ok: true }, true, 200);

    await session.registry_action('workflows', 'run', 'demo');

    assert.equal(store.state.active_agent_session_id, null);
    assert.equal(store.state.transcript.length, 1);
    assert.equal(store.state.transcript[0].text, '/workflows run demo');
    assert.equal(store.state.busy, true);
  });
});

test('a rejected workflow leaves no phantom turn', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.set_sessions([{ bridgeId: 'b1', title: 'one' }], 8);
    store.update((state) => ({ ...state, status: 'ready' }));
    const session = new Session(store);
    globalThis.fetch = async () => response({ ok: false, error: 'busy' }, false, 409);

    await assert.rejects(session.registry_action('workflows', 'run', 'demo'));

    assert.equal(store.state.transcript.length, 0);
    assert.equal(store.state.busy, false);
  });
});

test('a /btw prompt opens the asides panel when the turn finishes', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({ ...state, status: 'ready' }));
    const session = new Session(store);
    store.set_sessions([{ bridgeId: 'b1', status: 'ready' }], 8);
    globalThis.fetch = async () => response({ ok: true }, true, 202);

    assert.equal(await session.send_prompt('/btw what is this?'), true);
    assert.equal(session.pending_asides, true);

    const opened = [];
    const original_document = globalThis.document;
    globalThis.document = { dispatchEvent: (event) => opened.push(event.detail) };
    try {
      session._open_pending_asides();
    } finally {
      globalThis.document = original_document;
    }

    assert.deepEqual(opened, [{ tab: 'asides' }]);
    assert.equal(session.pending_asides, false);
  });
});

test('active_agent changes select the sub-agent on the active bridge', () => {
  const store = new Store(create_initial_state());
  store.set_active('b1');
  const session = new Session(store);
  const calls = [];
  session.select_agent = async (bridge_id, session_id) => {
    calls.push([bridge_id, session_id]);
  };

  session._on_active_agent('b1', 'c1');
  session._on_active_agent('other', 'c2');

  assert.deepEqual(calls, [['b1', 'c1']]);
});

test('a generation-time /btw command opens the asides panel when it completes', () => {
  const store = new Store(create_initial_state());
  const session = new Session(store);
  const opened = [];
  const original_document = globalThis.document;
  globalThis.document = { dispatchEvent: (event) => opened.push(event.detail) };

  try {
    session._on_command_complete('btw', { ok: true });
    session._on_command_complete('btw', { ok: false });
    session._on_command_complete('spawn-agent', { ok: true });
  } finally {
    globalThis.document = original_document;
  }

  assert.deepEqual(opened, [{ tab: 'asides' }]);
});

test('a normal prompt leaves the asides panel closed', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({ ...state, status: 'ready' }));
    const session = new Session(store);
    store.set_sessions([{ bridgeId: 'b1', status: 'ready' }], 8);
    globalThis.fetch = async () => response({ ok: true }, true, 202);

    assert.equal(await session.send_prompt('hello'), true);
    assert.equal(session.pending_asides, false);
  });
});

test('change_config targets the selected sub-agent', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({
      ...state,
      status: 'ready',
      active_agent_session_id: 's2',
      config_options: [{ id: 'model', currentValue: 'parent' }],
      agent_config_options: { s2: [{ id: 'model', currentValue: 'child' }] },
    }));
    let body = null;
    globalThis.fetch = async (_path, options) => {
      body = JSON.parse(options.body);
      return response({ ok: true }, true, 202);
    };

    const session = new Session(store);
    assert.equal(await session.change_config('model', 'child-2'), true);
    assert.equal(body.sessionId, 's2');
    assert.equal(body.configId, 'model');
    assert.equal(store.state.config_options[0].currentValue, 'parent');
    assert.equal(
      store.state.agent_config_options.s2.find((item) => item.id === 'model').currentValue,
      'child-2',
    );
  });
});

test('change_config leaves the primary request unscoped', async () => {
  await with_fast_timers(async () => {
    const store = new Store(create_initial_state());
    store.update((state) => ({
      ...state,
      status: 'ready',
      config_options: [{ id: 'model', currentValue: 'parent' }],
    }));
    let body = null;
    globalThis.fetch = async (_path, options) => {
      body = JSON.parse(options.body);
      return response({ ok: true }, true, 202);
    };

    const session = new Session(store);
    assert.equal(await session.change_config('model', 'parent-2'), true);
    assert.equal('sessionId' in body, false);
    assert.equal(store.state.config_options[0].currentValue, 'parent-2');
  });
});