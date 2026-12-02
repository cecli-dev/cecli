/**
 * Coalesces streaming renders into one timer whose delay grows with the last render cost.
 *
 * Token bursts collapse into a single render, and a slow render (large markdown block) widens the
 * next delay so the main thread keeps time for input, scrolling, and paint. Call `flush()` when a
 * render is needed right away, such as a view becoming visible.
 */
export class CoalescingScheduler {
  constructor({ min_delay = 60, max_delay = 250, scale = 2, run, timer, cancel } = {}) {
    this.min_delay = min_delay;
    this.max_delay = max_delay;
    this.scale = scale;
    this.run = run;
    this._timer = timer || ((callback, delay) => setTimeout(callback, delay));
    this._cancel = cancel || ((handle) => clearTimeout(handle));
    this._handle = null;
    this._cost_ms = 0;
  }

  get pending() {
    return this._handle !== null;
  }

  /** Record the duration of the last render so the next delay can adapt to it. */
  note_cost(duration_ms) {
    this._cost_ms = Number.isFinite(duration_ms) && duration_ms > 0 ? duration_ms : 0;
  }

  schedule() {
    if (this._handle !== null) return;

    this._handle = this._timer(() => {
      this._handle = null;
      this.run();
    }, this._delay());
  }

  flush() {
    this.cancel();
    this.run();
  }

  cancel() {
    if (this._handle !== null) this._cancel(this._handle);
    this._handle = null;
  }

  _delay() {
    return Math.min(this.max_delay, Math.max(this.min_delay, Math.ceil(this._cost_ms * this.scale)));
  }
}
