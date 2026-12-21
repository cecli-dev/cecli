import { LitElement, html } from 'lit';

import './app-backdrop.js';
import './app-header.js';
import './composer-bar.js';
import './control-strip.js';
import './onboarding-dialog.js';
import './permission-region.js';
import './session-sidebar.js';
import './toast-stack.js';
import './transcript-view.js';
import './voice-overlay-bar.js';
import './workbench-panel.js';
import './workspace-dialog.js';
import './workspace-settings-dialog.js';

import { matches_key_binding } from '../core/key-bindings.js';
import { session } from '../core/session.js';
import { StoreController, store } from '../core/store.js';
import {
  OVERLAY_BAR_HEIGHT,
  OVERLAY_BAR_WIDTH,
  is_overlay_window,
  is_tauri_desktop,
  set_native_overlay,
} from '../core/window-overlay.js';

export class CecliApp extends LitElement {
  constructor() {
    super();
    this._store = new StoreController(this, store);
    this._workspace_dialog_open = false;
    this._editing_workspace = null;
    this._chat_collapsed = false;
    this._sidebar_collapsed = false;
    this._workbench_collapsed = false;
    this._fullscreen_pane = null;
    this._overlay_mode = false;
    this._is_overlay_window = is_overlay_window();
  }

  createRenderRoot() {
    return this;
  }

  connectedCallback() {
    super.connectedCallback();
    this._on_global_keydown = this._on_global_keydown.bind(this);
    document.addEventListener('keydown', this._on_global_keydown);
    this._on_pane_fullscreen = this._on_pane_fullscreen.bind(this);
    document.addEventListener('cecli:pane-fullscreen', this._on_pane_fullscreen);
  }

  disconnectedCallback() {
    document.removeEventListener('keydown', this._on_global_keydown);
    document.removeEventListener('cecli:pane-fullscreen', this._on_pane_fullscreen);
    if (this._overlay_mode) {
      this._clear_overlay_document_state();
    }
    super.disconnectedCallback();
  }

  render() {
    if (this._is_overlay_window) {
      return html`<voice-overlay-bar .standalone=${true}></voice-overlay-bar>`;
    }
    return html`
      <app-backdrop></app-backdrop>
      <div class="app-shell" data-overlay=${String(this._overlay_mode)}>
        ${this._overlay_mode
          ? html`<voice-overlay-bar @exit-overlay=${this._on_exit_overlay}></voice-overlay-bar>`
          : ''}
        <app-header
          .chatCollapsed=${this._chat_collapsed}
          .sidebarCollapsed=${this._sidebar_collapsed}
          .workbenchCollapsed=${this._workbench_collapsed}
          @toggle-pane=${this._on_toggle_pane}
          @enter-overlay=${this._on_enter_overlay}
        ></app-header>
        <div
          class="workspace-shell"
          data-chat-collapsed=${String(this._chat_collapsed)}
          data-sidebar-collapsed=${String(this._sidebar_collapsed)}
          data-workbench-collapsed=${String(this._workbench_collapsed)}
          data-fullscreen-pane=${this._fullscreen_pane || 'none'}
        >
          <session-sidebar
            @add-workspace=${this._on_add_workspace}
            @edit-workspace=${this._on_edit_workspace}
          ></session-sidebar>
          <main class="chat-panel">
            <transcript-view></transcript-view>
            <div class="chat-dock">
              <permission-region></permission-region>
              <div class="composer-dock">
                <composer-bar></composer-bar>
                <control-strip @open-onboarding=${this._open_onboarding}></control-strip>
              </div>
            </div>
          </main>
          <workbench-panel
            .fullscreenPane=${this._fullscreen_pane || ''}
          ></workbench-panel>
        </div>
      </div>
      <toast-stack></toast-stack>
      <workspace-dialog
        .open=${this._workspace_dialog_open}
        @close=${this._on_workspace_dialog_close}
      ></workspace-dialog>
      <workspace-settings-dialog
        .open=${Boolean(this._editing_workspace)}
        .workspace=${this._editing_workspace}
        @close=${this._on_workspace_settings_close}
      ></workspace-settings-dialog>
      <onboarding-dialog .open=${Boolean(this._store.state.onboarding_open)}></onboarding-dialog>
    `;
  }

  _on_global_keydown(event) {
    const state = this._store.state;
    const bindings = state.key_bindings;

    if (matches_key_binding(bindings, 'next_agent', event)) {
      event.preventDefault();
      this._switch_agent(1);
      return;
    }

    if (matches_key_binding(bindings, 'prev_agent', event)) {
      event.preventDefault();
      this._switch_agent(-1);
      return;
    }

    if (matches_key_binding(bindings, 'main_agent', event)) {
      event.preventDefault();
      session.select_agent(state.active_bridge_id, null);
      return;
    }

    if (matches_key_binding(bindings, 'panel_cycle', event)) {
      event.preventDefault();
      document.dispatchEvent(new CustomEvent('cecli:cycle-session-panels'));
      return;
    }

    if (matches_key_binding(bindings, 'panels', event)) {
      event.preventDefault();
      document.dispatchEvent(new CustomEvent('cecli:cycle-registry'));
    }
  }

  _switch_agent(delta) {
    const state = this._store.state;
    const agents = [
      null,
      ...(state.subagents || [])
        .filter((agent) => !agent.removed)
        .map((agent) => agent.sessionId),
    ];
    const current = agents.indexOf(state.active_agent_session_id);
    const index = current === -1 ? 0 : current;
    const next = (index + delta + agents.length) % agents.length;
    session.select_agent(state.active_bridge_id, agents[next]);
  }

  _on_toggle_pane(event) {
    const pane = event.detail && event.detail.pane;
    this._fullscreen_pane = null;

    if (pane === 'sidebar') {
      this._sidebar_collapsed = !this._sidebar_collapsed;
    } else if (pane === 'chat') {
      this._chat_collapsed = !this._chat_collapsed;
      if (this._chat_collapsed) this._workbench_collapsed = false;
    } else if (pane === 'workbench') {
      this._workbench_collapsed = !this._workbench_collapsed;
      if (this._workbench_collapsed) this._chat_collapsed = false;
    }

    this.requestUpdate();
  }

  _on_pane_fullscreen(event) {
    const pane = event.detail && event.detail.pane;
    if (pane !== 'browser' && pane !== 'cli') return;

    this._fullscreen_pane = this._fullscreen_pane === pane ? null : pane;
    this.requestUpdate();
  }

  _on_add_workspace() {
    this._workspace_dialog_open = true;
    this.requestUpdate();
  }

  _on_workspace_dialog_close() {
    this._workspace_dialog_open = false;
    this.requestUpdate();
  }

  _on_edit_workspace(event) {
    this._editing_workspace = event.detail || null;
    this.requestUpdate();
  }

  _on_workspace_settings_close() {
    this._editing_workspace = null;
    this.requestUpdate();
  }

  async _on_enter_overlay() {
    if (is_tauri_desktop()) {
      const opened = await set_native_overlay(true, {
        width: OVERLAY_BAR_WIDTH,
        height: OVERLAY_BAR_HEIGHT,
      });
      if (opened) return;
    }

    if (this._overlay_mode) return;

    this._set_overlay_mode(true);
  }

  async _on_exit_overlay() {
    if (!this._overlay_mode) return;

    this._set_overlay_mode(false);

    if (is_tauri_desktop()) {
      await set_native_overlay(false);
    }
  }


  _set_overlay_mode(enabled) {
    this._overlay_mode = enabled;

    if (enabled) {
      document.documentElement.dataset.overlay = 'true';
      document.documentElement.dataset.overlayNative = 'false';
    } else {
      this._clear_overlay_document_state();
    }

    this.requestUpdate();
  }

  _clear_overlay_document_state() {
    delete document.documentElement.dataset.overlay;
    delete document.documentElement.dataset.overlayNative;
  }

  _open_onboarding() {
    session.open_onboarding();
  }
}

customElements.define('cecli-app', CecliApp);
