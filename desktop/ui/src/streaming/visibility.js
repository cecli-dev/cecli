/**
 * Shared IntersectionObserver for render-on-approach behavior.
 *
 * One observer is reused for every markdown view and lazy panel instead of allocating one per
 * element. A target is unobserved as soon as it becomes visible, so callbacks stay one-shot.
 */
const ROOT_MARGIN = '800px 0px';

let observer = null;
let observer_ctor = null;
const callbacks = new WeakMap();

export function supports_near_viewport() {
  return typeof IntersectionObserver === 'function';
}

/** Run `callback` once when `element` comes within the pre-render margin. */
export function observe_near_viewport(element, callback) {
  if (!supports_near_viewport()) {
    callback();
    return;
  }

  callbacks.set(element, callback);

  if (observer === null || observer_ctor !== IntersectionObserver) {
    observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;

          const run = callbacks.get(entry.target);

          observer.unobserve(entry.target);
          callbacks.delete(entry.target);
          if (run) run();
        }
      },
      { rootMargin: ROOT_MARGIN },
    );
    observer_ctor = IntersectionObserver;
  }

  observer.observe(element);
}

export function unobserve_near_viewport(element) {
  callbacks.delete(element);
  observer?.unobserve(element);
}

/** Defer parsing a replay view until it is near the viewport. */
export function should_defer_until_visible({ ready, supported, visible }) {
  return !ready && supported && !visible;
}

/** Skip Lit updates for a streaming bubble that is both deferred and offscreen. */
export function should_skip_hidden_stream_update({ deferred, streaming, visible }) {
  return deferred && streaming && !visible;
}
