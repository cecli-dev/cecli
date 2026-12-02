import { LitElement, html } from 'lit';
import { repeat } from 'lit/directives/repeat.js';
import { unsafeHTML } from 'lit/directives/unsafe-html.js';

import {
  MARKDOWN_RENDER_SCALE,
  MARKDOWN_THROTTLE_MAX_MS,
  MARKDOWN_THROTTLE_MS,
} from '../core/constants.js';
import { MarkdownStreamRenderer } from '../core/markdown.js';
import {
  CoalescingScheduler,
  observe_near_viewport,
  should_defer_until_visible,
  should_skip_hidden_stream_update,
  supports_near_viewport,
  unobserve_near_viewport,
} from '../streaming/index.js';

export class MarkdownView extends LitElement {
  static properties = {
    text: { type: String },
    streaming: { type: Boolean },
  };

  constructor() {
    super();
    this.text = '';
    this.streaming = false;
    this._renderer = new MarkdownStreamRenderer();
    this._blocks = [];
    this._render_revision = 0;
    this._scheduler = new CoalescingScheduler({
      min_delay: MARKDOWN_THROTTLE_MS,
      max_delay: MARKDOWN_THROTTLE_MAX_MS,
      scale: MARKDOWN_RENDER_SCALE,
      run: () => this._on_scheduled_render(),
    });
    this._caret_for = null;
    this._render_started = null;
    this._deferred = false;
    this._markdown_ready = false;
    this._visible = false;
  }

  createRenderRoot() {
    return this;
  }

  connectedCallback() {
    super.connectedCallback();

    if (!this._markdown_ready && this._can_defer()) {
      observe_near_viewport(this, () => this._on_visible());
    }
  }

  shouldUpdate() {
    return !should_skip_hidden_stream_update({
      deferred: this._deferred,
      streaming: this.streaming,
      visible: this._visible,
    });
  }

  willUpdate(changed) {
    if (!changed.has('text') && !changed.has('streaming')) return;

    if (this.streaming) {
      if (
        should_defer_until_visible({
          ready: this._markdown_ready,
          supported: this._can_defer(),
          visible: this._visible,
        })
      ) {
        this._deferred = true;
        observe_near_viewport(this, () => this._on_visible());
        return;
      }

      this._deferred = false;
      this._schedule_render();
      return;
    }

    const defer =
      this._deferred ||
      should_defer_until_visible({
        ready: this._markdown_ready,
        supported: this._can_defer(),
        visible: this._visible,
      });

    if (defer) {
      this._deferred = true;
      if (this._can_defer()) observe_near_viewport(this, () => this._on_visible());
      return;
    }

    this._render_now();
  }

  updated() {
    if (this._render_started !== null) {
      this._scheduler.note_cost(performance.now() - this._render_started);
      this._render_started = null;
    }

    if (this._deferred) return;

    if (this.streaming) {
      this._attach_caret();
      return;
    }

    this._remove_caret();
  }

  disconnectedCallback() {
    this._scheduler.cancel();
    unobserve_near_viewport(this);
    super.disconnectedCallback();
  }

  render() {
    return html`
      <div
        class="md ${this.streaming ? 'is-streaming' : ''}"
        @click=${this._on_click}
      >${this._deferred
        ? html`<div class="md-pending">${this.text}</div>`
        : repeat(
          this._blocks,
          (block, index) => index,
          (block) => unsafeHTML(block.html),
        )}</div>
    `;
  }

  _schedule_render() {
    this._scheduler.schedule();
  }

  _render_now() {
    this._scheduler.cancel();
    this._render_blocks();
  }

  _on_scheduled_render() {
    this._render_blocks();
    if (!this.streaming) this._deferred = false;
    this.requestUpdate();
  }

  _render_blocks() {
    const started = performance.now();
    const text = this.text || '';
    let blocks = this._renderer.render(text);

    if (!this.streaming) blocks = this._renderer.compact();
    const changed =
      blocks.length !== this._blocks.length ||
      blocks.some((block, index) => block.html !== this._blocks[index].html);

    this._blocks = blocks;
    if (changed) this._render_revision += 1;

    this._render_started = started;
    this._markdown_ready = true;
  }

  _attach_caret() {
    if (this._caret_for === this._render_revision) return;

    const container = this.querySelector('.md');
    if (!container) return;

    this._remove_caret();

    const caret = document.createElement('span');
    caret.className = 'stream-caret';
    caret.setAttribute('aria-hidden', 'true');

    const last = container.lastElementChild;

    if (last && /^(P|LI|H1|H2|H3|BLOCKQUOTE)$/.test(last.tagName)) {
      last.appendChild(caret);
    } else {
      container.appendChild(caret);
    }

    this._caret_for = this._render_revision;
  }

  _remove_caret() {
    for (const caret of this.querySelectorAll('.stream-caret')) caret.remove();
    this._caret_for = null;
  }

  _can_defer() {
    return supports_near_viewport();
  }

  _on_visible() {
    this._visible = true;
    unobserve_near_viewport(this);

    if (!this._deferred) return;

    this._deferred = false;
    this._scheduler.flush();
  }

  _on_click(event) {
    const button = event.target.closest('.code-copy');
    if (button) this._copy_code(button);
  }

  async _copy_code(button) {
    const block = button.closest('.code-block');
    const code = block ? block.querySelector('code') : null;
    if (!code) return;

    try {
      await navigator.clipboard.writeText(code.textContent);
    } catch (error) {
      copy_fallback(code.textContent);
    }

    flash_button(button, 'Copied');
  }
}


/** Clipboard fallback for non-secure contexts. */
function copy_fallback(text) {
  const helper = document.createElement('textarea');
  helper.value = text;
  helper.setAttribute('readonly', 'readonly');
  helper.style.position = 'fixed';
  helper.style.opacity = '0';
  document.body.appendChild(helper);
  helper.select();

  try {
    document.execCommand('copy');
  } catch (error) {
    return;
  } finally {
    helper.remove();
  }
}

/** Briefly swap a button label to confirm a copy. */
function flash_button(button, label) {
  const original = button.textContent;
  button.textContent = label;

  setTimeout(() => {
    if (button.isConnected) button.textContent = original;
  }, 1400);
}

customElements.define('markdown-view', MarkdownView);
