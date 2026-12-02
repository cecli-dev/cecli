/**
 * Append-only line buffer for markdown that is still being streamed.
 *
 * The buffer escapes only the newly appended text instead of re-escaping the whole reply on
 * every token, so parsing cost stays proportional to the tail rather than the full transcript.
 * A caller that jumps backwards (history replay, edited text) gets a full reset.
 *
 * `escape` must be context-free and per-character (HTML entity escaping qualifies): escaping an
 * appended chunk is only equivalent to escaping the whole buffer under that contract.
 */
export class IncrementalLines {
  constructor(escape) {
    this._escape = escape;
    this._text = '';
    this._lines = [''];
  }

  get text() {
    return this._text;
  }

  get lines() {
    return this._lines;
  }

  /** Append `text`, returning how the buffer changed: reset, append, or none. */
  update(text) {
    const next = stringify(text);

    if (next === this._text) return 'none';

    if (!next.startsWith(this._text)) {
      this._text = next;
      this._lines = this._escape(next).split('\n');
      return 'reset';
    }

    const escaped = this._escape(next.slice(this._text.length)).split('\n');
    const last = this._lines.length - 1;

    this._text = next;
    this._lines[last] += escaped[0];

    for (let index = 1; index < escaped.length; index += 1) {
      this._lines.push(escaped[index]);
    }

    return 'append';
  }
}

/** Normalize streamed values without treating `0` or `false` as empty. */
function stringify(value) {
  if (value === undefined || value === null) return '';
  return typeof value === 'string' ? value : String(value);
}
