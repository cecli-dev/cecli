/** Utilities and policies that keep streaming transcript rendering off the critical path. */
export { CoalescingScheduler } from './render-scheduler.js';
export {
  observe_near_viewport,
  should_defer_until_visible,
  should_skip_hidden_stream_update,
  supports_near_viewport,
  unobserve_near_viewport,
} from './visibility.js';
export { create_diff_line_cache, window_diff_lines } from './diff-window.js';
