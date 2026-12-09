import { LitElement, html } from 'lit';

import './browser-panel.js';
import './cli-panel.js';

export class WorkbenchPanel extends LitElement {
  static properties = {
    fullscreenPane: { type: String },
  };

  createRenderRoot() {
    return this;
  }

  render() {
    return html`
      <aside
        class="workbench-panel"
        aria-label="Browser and command line"
        data-fullscreen-pane=${this.fullscreenPane || 'none'}
      >
        <browser-panel .fullscreen=${this.fullscreenPane === 'browser'}></browser-panel>
        <cli-panel .fullscreen=${this.fullscreenPane === 'cli'}></cli-panel>
      </aside>
    `;
  }
}

customElements.define('workbench-panel', WorkbenchPanel);
