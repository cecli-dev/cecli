import { LitElement, html, nothing } from 'lit';

import './markdown-view.js';
import { start_voice, stop_voice } from '../core/api.js';
import { STOP_ICON, TOOL_ICONS } from '../core/constants.js';
import { is_pill_part } from '../core/format.js';
import { session } from '../core/session.js';
import { StoreController, selectors, store } from '../core/store.js';
import {
  OVERLAY_ACTIVITY_HEIGHT,
  OVERLAY_BAR_HEIGHT,
  OVERLAY_BAR_WIDTH,
  OVERLAY_DRAWER_HEIGHT,
  set_native_overlay,
  start_native_overlay_drag,
} from '../core/window-overlay.js';

const DRAWER_BOTTOM_SLACK_PX = 24;

const RECORD_ICON = html`<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
  <circle cx="8" cy="8" r="5" fill="currentColor"></circle>
</svg>`;

const MAXIMIZE_ICON = html`<svg viewBox="0 0 16 16" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M9.5 2.5h4v4"></path>
  <path d="M6.5 13.5h-4v-4"></path>
  <path d="M13.5 2.5L9 7"></path>
  <path d="M2.5 13.5L7 9"></path>
</svg>`;

const THOUGHT_BUBBLE_ICON = html`<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M5.2 10.75H4.4a2.4 2.4 0 0 1-.25-4.78A3.3 3.3 0 0 1 10.5 4.9a2.5 2.5 0 0 1 1.15 4.72"></path>
  <path d="M5.2 10.75h5.7a2.1 2.1 0 0 0 .75-1.13"></path>
  <circle cx="4.3" cy="12.9" r="0.85" fill="currentColor" stroke="none"></circle>
  <circle cx="2.7" cy="14.3" r="0.55" fill="currentColor" stroke="none"></circle>
</svg>`;

export class VoiceOverlayBar extends LitElement {
  static properties = {
    standalone: { type: Boolean },
  };

  constructor() {
    super();
    this._store = new StoreController(this, store);
    this.standalone = false;
    this._voice_pending = false;
    this._sending = false;
    this._draft = '';
    this._transcript_open = false;
    this._was_voice_active = false;
    this._last_user_turns = 0;
    this._last_overlay_height = OVERLAY_BAR_HEIGHT;
    this._stick_drawer_bottom = true;
    this._drawer_observer = null;
    this._observed_drawer = null;
    this._drawer_scroll_raf = null;
  }

  disconnectedCallback() {
    this._disconnect_drawer_observer();
    if (this._drawer_scroll_raf != null) {
      cancelAnimationFrame(this._drawer_scroll_raf);
      this._drawer_scroll_raf = null;
    }
    super.disconnectedCallback();
  }

  createRenderRoot() {
    return this;
  }

  updated() {
    const state = this._store.state;
    const busy = Boolean(selectors.visible_busy(state));
    const voice_active = Boolean(state.voice?.active);
    const transcript = selectors.visible_transcript(state);
    const user_turns = this._count_user_turns(transcript);

    this._sync_turn_draft(state, voice_active, user_turns);
    this._scroll_listening_text(voice_active);
    this._sync_standalone_height(busy);
    this._sync_drawer_observer();

    if (this._transcript_open && this._stick_drawer_bottom) {
      this._scroll_drawer_to_bottom();
    }
  }

  render() {
    const state = this._store.state;
    const voice = state.voice || {};
    const voice_active = Boolean(voice.active);
    const ready = state.status === 'ready';
    const busy = Boolean(selectors.visible_busy(state));
    const transcript = selectors.visible_transcript(state);
    const logo_url = `${import.meta.env.BASE_URL}cecli-temp-logo-favicon.svg`;
    const voice_label = this._voice_status_label(voice);
    const activity_pill = busy && !this._transcript_open ? this._latest_activity_pill(transcript) : null;
    const placeholder = this._placeholder(ready, busy);

    return html`
      <div class="voice-overlay-shell">
        <div class="voice-overlay-bar" role="toolbar" aria-label="cecli voice overlay">
          ${this._render_drag_button(busy, logo_url)}
          ${this._render_center(voice_active, ready, placeholder, voice_label)}
          ${this._render_stop_button(busy)}
          ${this._render_mic_button(voice_active, ready)}
          ${this._render_transcript_button()}
          ${this._render_max_button()}
        </div>

        ${this._render_activity(activity_pill)}

        ${this._transcript_open ? this._render_slim_transcript(transcript, busy) : nothing}
      </div>
    `;
  }

  _placeholder(ready, busy) {
    if (!ready) return 'Connecting…';
    if (busy) return 'Working… type to steer';
    return 'What do you need?';
  }

  _render_drag_button(busy, logo_url) {
    return html`
      <button
        class="voice-overlay-btn voice-overlay-logo"
        type="button"
        data-busy=${busy ? 'true' : 'false'}
        aria-label="Drag cecli overlay (double-click to expand)"
        title=${busy ? 'cecli is working… (drag to move, double-click to expand)' : 'Drag to move (double-click to expand)'}
        @mousedown=${this._on_drag_mousedown}
        @dblclick=${this._on_maximize}
      >
        <img class="voice-overlay-mark" src=${logo_url} alt="" aria-hidden="true" draggable="false" />
      </button>
    `;
  }

  _render_center(voice_active, ready, placeholder, voice_label) {
    return html`
      <div class="voice-overlay-center" data-recording=${voice_active ? 'true' : 'false'}>
        ${voice_active
          ? html`
              <div class="voice-overlay-listening" aria-live="polite" title=${voice_label}>
                <span class="voice-overlay-live-dot" aria-hidden="true"></span>
                <span class="voice-overlay-listening-text">${voice_label}</span>
              </div>
            `
          : html`
              <input
                class="voice-overlay-input"
                type="text"
                .value=${this._draft}
                placeholder=${placeholder}
                aria-label="Prompt cecli"
                autocomplete="off"
                spellcheck="true"
                ?disabled=${!ready || this._sending}
                @input=${this._on_input}
                @keydown=${this._on_keydown}
              />
            `}
      </div>
    `;
  }

  _render_stop_button(busy) {
    if (!busy) return nothing;

    return html`
      <button
        class="voice-overlay-btn voice-overlay-stop"
        type="button"
        aria-label="Stop current turn"
        title="Stop current turn"
        @click=${this._on_stop}
      >${STOP_ICON}</button>
    `;
  }

  _render_mic_button(voice_active, ready) {
    return html`
      <button
        class="voice-overlay-btn voice-overlay-mic"
        type="button"
        data-recording=${voice_active ? 'true' : 'false'}
        aria-pressed=${voice_active}
        aria-label=${voice_active ? 'Stop voice recording' : 'Start voice recording'}
        title=${voice_active ? 'Stop voice recording' : 'Start voice recording'}
        ?disabled=${this._voice_pending || !ready}
        @click=${this._on_toggle_voice}
      >${RECORD_ICON}</button>
    `;
  }

  _render_transcript_button() {
    return html`
      <button
        class="voice-overlay-btn voice-overlay-transcript-btn"
        type="button"
        data-active=${this._transcript_open ? 'true' : 'false'}
        aria-pressed=${this._transcript_open}
        aria-label=${this._transcript_open ? 'Hide transcript' : 'Show transcript'}
        title=${this._transcript_open ? 'Hide transcript' : 'Show transcript'}
        @click=${this._on_toggle_transcript}
      >${THOUGHT_BUBBLE_ICON}</button>
    `;
  }

  _render_max_button() {
    return html`
      <button
        class="voice-overlay-btn voice-overlay-max"
        type="button"
        aria-label="Expand cecli window"
        title="Expand cecli window"
        @click=${this._on_maximize}
      >${MAXIMIZE_ICON}</button>
    `;
  }

  _render_activity(activity_pill) {
    if (!activity_pill) return nothing;

    return html`
      <div class="voice-overlay-activity" role="status" aria-live="polite" title=${activity_pill.label}>
        <span
          class="voice-overlay-activity-dot"
          data-status=${activity_pill.status || 'in_progress'}
          aria-hidden="true"
        ></span>
        <span class="voice-overlay-activity-text">${activity_pill.label}</span>
      </div>
    `;
  }

  _count_user_turns(transcript) {
    return transcript.reduce((count, item) => count + (item.type === 'user' ? 1 : 0), 0);
  }

  _sync_turn_draft(state, voice_active, user_turns) {
    const voice_auto_submitted = Boolean(state.voice?.auto_submitted);
    const has_new_user_turn = user_turns > this._last_user_turns;
    if (voice_auto_submitted || (this._was_voice_active && !voice_active) || has_new_user_turn) {
      if (this._draft) {
        this._draft = '';
        const input = this.querySelector('.voice-overlay-input');
        if (input) input.value = '';
        this.requestUpdate();
      }
    }

    if (has_new_user_turn || voice_auto_submitted) {
      this._stick_drawer_bottom = true;
    }

    this._was_voice_active = voice_active;
    this._last_user_turns = user_turns;
  }

  _scroll_listening_text(voice_active) {
    if (!voice_active) return;

    const listening_text = this.querySelector('.voice-overlay-listening-text');
    if (listening_text) listening_text.scrollLeft = listening_text.scrollWidth;
  }

  _sync_standalone_height(busy) {
    if (!this.standalone) return;

    const target_height = this._transcript_open
      ? OVERLAY_DRAWER_HEIGHT
      : busy
        ? OVERLAY_ACTIVITY_HEIGHT
        : OVERLAY_BAR_HEIGHT;

    if (target_height !== this._last_overlay_height) {
      this._last_overlay_height = target_height;
      set_native_overlay(true, {
        width: OVERLAY_BAR_WIDTH,
        height: target_height,
      });
    }
  }

  _latest_activity_pill(transcript) {
    for (let i = transcript.length - 1; i >= 0; i -= 1) {
      const item = transcript[i];
      if (item.type === 'user') break;
      if (item.type === 'context' || !Array.isArray(item.parts)) continue;

      for (let j = item.parts.length - 1; j >= 0; j -= 1) {
        const part = item.parts[j];
        if (!is_pill_part(part)) continue;

        if (part.type === 'thought') {
          return this._thinking_pill();
        }

        if (part.type === 'diff') {
          return { label: `Edited ${part.file}`, status: 'completed' };
        }

        return this._activity_pill_for_part(part);
      }
    }

    return this._thinking_pill();
  }

  _thinking_pill() {
    return { label: 'Thinking…', status: 'in_progress' };
  }

  _activity_pill_for_part(part) {
    return {
      label: part.title || 'Working…',
      status: part.status || 'in_progress',
    };
  }

  _render_slim_transcript(transcript, busy) {
    const visible_items = transcript.filter((item) => item.type !== 'context');

    return html`
      <div
        class="voice-overlay-drawer"
        role="log"
        aria-live="polite"
        @scroll=${this._on_drawer_scroll}
      >
        ${visible_items.length === 0
          ? html`<div class="voice-overlay-drawer-empty">
              ${busy ? 'Working…' : 'No messages yet'}
            </div>`
          : visible_items.map((item) => this._render_slim_item(item))}
      </div>
    `;
  }

  _render_slim_item(item) {
    if (item.type === 'user') {
      return html`
        <div class="voice-overlay-turn voice-overlay-turn--user">
          <div class="voice-overlay-user-bubble">${item.text}</div>
        </div>
      `;
    }

    const parts = Array.isArray(item.parts) ? item.parts : [];
    const pills = parts.filter(is_pill_part);
    const text_parts = parts.filter((part) => part.type === 'text' && String(part.text || '').trim());
    const latest_pill = pills.length ? pills[pills.length - 1] : null;

    if (!latest_pill && text_parts.length === 0) return nothing;

    const pill_label = this._slim_pill_label(latest_pill);
    const pill_icon = this._slim_pill_icon(latest_pill);

    return html`
      <div class="voice-overlay-turn voice-overlay-turn--assistant">
        ${this._render_slim_pill(latest_pill, pill_label, pill_icon)}
        ${text_parts.map(
          (part) => html`
            <div class="voice-overlay-slim-text">
              <markdown-view .text=${part.text} .streaming=${part.streaming}></markdown-view>
            </div>
          `,
        )}
      </div>
    `;
  }

  _slim_pill_label(pill) {
    if (!pill) return '';
    if (pill.type === 'thought') return 'Thinking';
    if (pill.type === 'diff') return `Edited ${pill.file}`;
    return pill.title || 'Working…';
  }

  _slim_pill_icon(pill) {
    if (!pill) return null;
    if (pill.type === 'diff') return TOOL_ICONS.edit;
    if (pill.type !== 'thought') return TOOL_ICONS[pill.kind] || TOOL_ICONS.other;
    return null;
  }

  _render_slim_pill(latest_pill, pill_label, pill_icon) {
    if (!latest_pill) return nothing;

    return html`
      <div class="voice-overlay-slim-pill" title=${pill_label}>
        ${pill_icon ? html`<span class="voice-overlay-slim-pill-icon" aria-hidden="true">${pill_icon}</span>` : nothing}
        <span class="voice-overlay-slim-pill-text">${pill_label}</span>
      </div>
    `;
  }

  _on_toggle_transcript() {
    this._transcript_open = !this._transcript_open;
    if (this._transcript_open) this._stick_drawer_bottom = true;
    this.requestUpdate();
  }

  _on_drawer_scroll(event) {
    const el = event.currentTarget;
    this._stick_drawer_bottom = el.scrollHeight - el.scrollTop - el.clientHeight < DRAWER_BOTTOM_SLACK_PX;
  }

  _sync_drawer_observer() {
    const drawer = this._transcript_open ? this.querySelector('.voice-overlay-drawer') : null;
    if (drawer === this._observed_drawer) return;

    this._disconnect_drawer_observer();
    if (!drawer) return;

    this._observed_drawer = drawer;
    this._drawer_observer = new MutationObserver(() => {
      if (this._stick_drawer_bottom) this._scroll_drawer_to_bottom();
    });
    this._drawer_observer.observe(drawer, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  }

  _disconnect_drawer_observer() {
    if (this._drawer_observer) {
      this._drawer_observer.disconnect();
      this._drawer_observer = null;
    }
    this._observed_drawer = null;
  }

  _scroll_drawer_to_bottom() {
    const drawer = this.querySelector('.voice-overlay-drawer');
    if (!drawer) return;

    drawer.scrollTop = drawer.scrollHeight;

    if (this._drawer_scroll_raf != null) cancelAnimationFrame(this._drawer_scroll_raf);
    this._drawer_scroll_raf = requestAnimationFrame(() => {
      this._drawer_scroll_raf = null;
      const current = this.querySelector('.voice-overlay-drawer');
      if (current && this._stick_drawer_bottom) {
        current.scrollTop = current.scrollHeight;
      }
    });
  }

  _voice_status_label(voice) {
    if (voice.phase === 'final' && voice.auto_submitted) return 'Listening…';

    const partial = String(voice.partial || '').trim();
    if (partial) return partial;

    const phase = voice.phase || 'recording';
    if (phase === 'transcribing') return 'Transcribing…';
    if (phase === 'preparing') return 'Preparing…';
    if (phase === 'status' && voice.message) return String(voice.message);
    return 'Listening…';
  }

  _on_drag_mousedown(event) {
    if (event.button !== 0 || event.detail > 1) return;
    start_native_overlay_drag();
  }

  _on_input(event) {
    this._draft = event.target.value;
  }

  async _on_keydown(event) {
    if (event.key === 'Escape') {
      if (this._draft) {
        this._draft = '';
        this.requestUpdate();
      } else {
        event.target.blur();
      }
      return;
    }

    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    event.preventDefault();

    const text = this._draft.trim();
    if (!text || this._sending) return;

    this._sending = true;
    this._draft = '';
    this._stick_drawer_bottom = true;
    if (event.target) event.target.value = '';
    this.requestUpdate();
    this._scroll_drawer_to_bottom();

    try {
      await session.send_prompt(text);
    } finally {
      this._sending = false;
      this.requestUpdate();
    }
  }

  async _on_stop() {
    await session.cancel_turn();
  }

  async _on_toggle_voice() {
    if (!this.standalone) {
      document.dispatchEvent(new CustomEvent('cecli:toggle-voice'));
      return;
    }

    if (this._voice_pending) return;
    const state = this._store.state;
    if (state.status !== 'ready') return;

    this._voice_pending = true;
    this.requestUpdate();
    const active = Boolean(state.voice?.active);

    try {
      await (active ? stop_voice(state.bridge_id) : start_voice(state.bridge_id));
    } catch {
      // Errors surface via SSE/main window toasts.
    } finally {
      this._voice_pending = false;
      this.requestUpdate();
    }
  }

  async _on_maximize() {
    if (this.standalone) {
      await set_native_overlay(false);
      return;
    }

    this.dispatchEvent(new CustomEvent('exit-overlay', { bubbles: true, composed: true }));
  }
}

customElements.define('voice-overlay-bar', VoiceOverlayBar);
