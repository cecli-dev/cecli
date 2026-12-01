import assert from 'node:assert/strict';
import test from 'node:test';

import { MarkdownStreamRenderer, escape_html, markdown_to_html } from '../src/core/markdown.js';
import { create_diff_line_cache, window_diff_lines } from '../src/streaming/diff-window.js';
import { IncrementalLines } from '../src/core/incremental-lines.js';
import { CoalescingScheduler } from '../src/streaming/render-scheduler.js';
import {
  observe_near_viewport,
  should_defer_until_visible,
  should_skip_hidden_stream_update,
  supports_near_viewport,
  unobserve_near_viewport,
} from '../src/streaming/visibility.js';

test('incremental lines matches escaping the full buffer', () => {
  const buffer = new IncrementalLines(escape_html);
  const chunks = ['# Ti', 'tle\n\nA <b>', 'old</b> line\n', '\n- one\n- two'];
  let text = '';

  for (const chunk of chunks) {
    text += chunk;
    const change = buffer.update(text);

    assert.equal(change, 'append');
    assert.deepEqual(buffer.lines, escape_html(text).split('\n'));
  }

  assert.equal(buffer.update(text), 'none');

  assert.equal(buffer.update('replacement'), 'reset');
  assert.deepEqual(buffer.lines, ['replacement']);
});

test('stream renderer matches full rendering for every character prefix', () => {
  const document = [
    '# Title',
    '',
    'A paragraph with **bold**, `code`, and <tags>.',
    '',
    '- one',
    '- two',
    '',
    '```js',
    'const a = 1;',
    'const b = 2;',
    '```',
    '',
    '| a | b |',
    '| --- | --- |',
    '| 1 | 2 |',
    '',
    '$$',
    'x + 1',
    '$$',
    '',
    '> quote',
    '',
    'closing paragraph',
  ].join('\n');
  const renderer = new MarkdownStreamRenderer();

  for (let index = 1; index <= document.length; index += 1) {
    const prefix = document.slice(0, index);
    const blocks = renderer.render(prefix);

    assert.equal(
      blocks.map((block) => block.html).join(''),
      markdown_to_html(prefix),
      `prefix at ${index}: ${JSON.stringify(prefix)}`,
    );
  }
});

test('stream renderer reuses settled blocks after appending a new paragraph', () => {
  const renderer = new MarkdownStreamRenderer();
  const first = renderer.render('intro\n\n```js\nconst a = 1;\n```\n\n');
  const second = renderer.render('intro\n\n```js\nconst a = 1;\n```\n\nnext');

  assert.equal(second[0], first[0]);
  assert.equal(second[1], first[1]);
  assert.equal(second[2].html, '<p>next</p>');
});

test('stream renderer resumes a paragraph that can still grow', () => {
  const renderer = new MarkdownStreamRenderer();
  const first = renderer.render('intro\n\nopen paragraph');
  const second = renderer.render('intro\n\nopen paragraph continues');

  assert.equal(second[0], first[0]);
  assert.notEqual(second[1], first[1]);
  assert.match(second[1].html, /continues/);
});

test('stream renderer keeps working after compact releases its line buffer', () => {
  const renderer = new MarkdownStreamRenderer();
  const blocks = renderer.render('alpha\n\nbeta');

  const final = renderer.compact();

  assert.deepEqual(
    final.map((block) => block.html),
    blocks.map((block) => block.html),
  );
  assert.equal(final[0], blocks[0], 'compact reuses blocks parsed from the start');
  assert.equal(renderer.render('alpha\n\nbeta'), final);

  const grown = renderer.render('alpha\n\nbeta\n\ngamma');

  assert.equal(grown.map((block) => block.html).join(''), markdown_to_html('alpha\n\nbeta\n\ngamma'));
});

test('scheduler coalesces calls and adapts its delay to render cost', () => {
  const scheduled = [];
  const cancelled = [];
  const runs = [];
  const scheduler = new CoalescingScheduler({
    min_delay: 60,
    max_delay: 250,
    scale: 2,
    run: () => runs.push(true),
    timer: (callback, delay) => {
      scheduled.push({ callback, delay });
      return scheduled.length;
    },
    cancel: (handle) => cancelled.push(handle),
  });

  scheduler.schedule();
  scheduler.schedule();

  assert.equal(scheduled.length, 1);
  assert.equal(scheduled[0].delay, 60);

  scheduled[0].callback();
  assert.equal(runs.length, 1);
  assert.equal(scheduler.pending, false);

  scheduler.note_cost(100);
  scheduler.schedule();
  assert.equal(scheduled[1].delay, 200);

  scheduler.flush();
  assert.deepEqual(cancelled, [2]);
  assert.equal(runs.length, 2);
});

test('diff window mounts a bounded slice and expands on demand', () => {
  const lines = Array.from({ length: 100 }, (_, index) => ({ kind: 'ctx', text: String(index) }));

  assert.deepEqual(window_diff_lines(lines, 40), {
    visible: lines.slice(0, 40),
    hidden: 60,
  });
  assert.deepEqual(window_diff_lines(lines, Infinity), { visible: lines, hidden: 0 });
  assert.deepEqual(window_diff_lines(lines, 0), { visible: lines, hidden: 0 });
});

test('diff line cache follows part object identity', () => {
  const cache = create_diff_line_cache();
  const part = { diff: '+a\n-b\n c' };

  assert.equal(cache(part), cache(part));
  assert.deepEqual(cache(part).map((line) => line.kind), ['add', 'del', 'ctx']);

  const replacement = { diff: '+a' };

  assert.notEqual(cache(replacement), cache(part));
});

test('stream renderer merges an appended list item with the list above', () => {
  const renderer = new MarkdownStreamRenderer();
  const first = renderer.render('intro\n\n- one\n-');
  const second = renderer.render('intro\n\n- one\n- ');

  assert.equal(second[0], first[0]);
  assert.equal(second.map((block) => block.html).join(''), markdown_to_html('intro\n\n- one\n- '));
});

test('stream renderer merges an appended quote line with the quote above', () => {
  const renderer = new MarkdownStreamRenderer();
  const first = renderer.render('intro\n\n> quote\n>');
  const second = renderer.render('intro\n\n> quote\n> ');

  assert.equal(second[0], first[0]);
  assert.equal(second.map((block) => block.html).join(''), markdown_to_html('intro\n\n> quote\n> '));
});

test('stream renderer promotes a paragraph line into a table', () => {
  const renderer = new MarkdownStreamRenderer();
  const before = renderer.render('| a | b |');
  const after = renderer.render('| a | b |\n| --- | --- |\n| 1 | 2 |');

  assert.doesNotMatch(before[0].html, /<table/);
  assert.match(after[0].html, /<table/);
});

test('visibility observer runs a callback once near the viewport', () => {
  const original = globalThis.IntersectionObserver;
  const instances = [];

  class MockIntersectionObserver {
    constructor(callback, options) {
      this.callback = callback;
      this.options = options;
      this.targets = new Set();
      instances.push(this);
    }

    observe(target) {
      this.targets.add(target);
    }

    unobserve(target) {
      this.targets.delete(target);
    }

    fire() {
      for (const target of [...this.targets]) {
        this.callback([{ isIntersecting: true, target }], this);
      }
    }
  }

  globalThis.IntersectionObserver = MockIntersectionObserver;

  try {
    assert.equal(supports_near_viewport(), true);

    const element = {};
    let calls = 0;

    observe_near_viewport(element, () => {
      calls += 1;
    });

    const observer = instances[0];

    assert.equal(observer.targets.size, 1);
    assert.equal(observer.options.rootMargin, '800px 0px');

    observer.fire();
    observer.fire();

    assert.equal(calls, 1);
    assert.equal(observer.targets.size, 0);

    const skipped = {};
    let skipped_calls = 0;

    observe_near_viewport(skipped, () => {
      skipped_calls += 1;
    });
    unobserve_near_viewport(skipped);
    observer.fire();

    assert.equal(skipped_calls, 0);

    class SecondMock extends MockIntersectionObserver {}

    globalThis.IntersectionObserver = SecondMock;
    observe_near_viewport({}, () => {});

    assert.equal(instances.length, 2);
  } finally {
    if (original === undefined) {
      delete globalThis.IntersectionObserver;
    } else {
      globalThis.IntersectionObserver = original;
    }
  }
});

test('explicit diff expansion includes every line', () => {
  const lines = Array.from({ length: 5000 }, (_, index) => ({ kind: 'ctx', text: String(index) }));

  assert.deepEqual(window_diff_lines(lines, Infinity), { visible: lines, hidden: 0 });
});

test('diff line cache survives a turn with more than sixteen open diffs', () => {
  const cache = create_diff_line_cache();
  const parts = Array.from({ length: 40 }, (_, index) => ({
    id: `diff-${index}`,
    diff: `+line ${index}`,
  }));
  const first = parts.map((part) => cache(part));
  const second = parts.map((part) => cache(part));

  first.forEach((lines, index) => assert.equal(second[index], lines));

  cache.prune(new Set(parts.slice(0, 20)));
  assert.notEqual(cache(parts[30]), first[30]);

  cache.clear();
  assert.notEqual(cache(parts[0]), first[0]);
});

test('visibility policies skip offscreen streaming work', () => {
  assert.equal(
    should_defer_until_visible({ ready: false, supported: true, visible: false }),
    true,
  );
  assert.equal(
    should_defer_until_visible({ ready: true, supported: true, visible: false }),
    false,
  );
  assert.equal(
    should_defer_until_visible({ ready: false, supported: true, visible: true }),
    false,
  );

  assert.equal(
    should_skip_hidden_stream_update({ deferred: true, streaming: true, visible: false }),
    true,
  );
  assert.equal(
    should_skip_hidden_stream_update({ deferred: true, streaming: false, visible: false }),
    false,
  );
  assert.equal(
    should_skip_hidden_stream_update({ deferred: true, streaming: true, visible: true }),
    false,
  );
});

test('stream renderer handles lines that change block kind', () => {
  const documents = [
    'Some text\n***very important***',
    'para\n---x',
    'text\n$$x$$y',
    'h | h\n--- | ---\ntext | more',
    'text\n# heading continues',
  ];

  for (const document of documents) {
    const renderer = new MarkdownStreamRenderer();

    for (let index = 1; index <= document.length; index += 1) {
      const prefix = document.slice(0, index);

      assert.equal(
        renderer.render(prefix).map((block) => block.html).join(''),
        markdown_to_html(prefix),
        `prefix at ${index} of ${JSON.stringify(document)}`,
      );
    }
  }
});
