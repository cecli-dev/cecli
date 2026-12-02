/**
 * Diff rendering strategies for transcript pills.
 *
 * A unified diff can be thousands of lines, and every streaming token re-renders the turn that
 * owns it. Classifying the diff once per part and limiting the mounted line count keeps DOM node
 * growth and repeated split work off the streaming path.
 */
import { diff_lines } from '../core/format.js';

/**
 * Classify each diff once for as long as it is mounted.
 *
 * There is deliberately no entry limit: a turn with many auto-opened edits would otherwise evict
 * every part before its next use and re-split all diffs on every token. The caller prunes to the
 * open parts and clears the cache when the turn unmounts. Keys are part objects; transcript
 * reducers replace only the parts that changed, so untouched parts keep their identity.
 */
export function create_diff_line_cache() {
  const cache = new Map();

  const read = (part) => {
    let lines = cache.get(part);

    if (lines === undefined) {
      lines = diff_lines(part.diff);
      cache.set(part, lines);
    }

    return lines;
  };

  read.prune = (parts) => {
    for (const part of cache.keys()) {
      if (!parts.has(part)) cache.delete(part);
    }
  };

  read.clear = () => cache.clear();

  return read;
}

/** Split lines into the mounted window and the hidden remainder. */
export function window_diff_lines(lines, limit) {
  if (!limit || lines.length <= limit) return { visible: lines, hidden: 0 };

  return { visible: lines.slice(0, limit), hidden: lines.length - limit };
}
