import { invoke, isTauri } from '@tauri-apps/api/core';

export const OVERLAY_BAR_WIDTH = 380;
export const OVERLAY_BAR_HEIGHT = 68;
export const OVERLAY_ACTIVITY_HEIGHT = 100;
export const OVERLAY_DRAWER_HEIGHT = 360;

/** Return true when this document is the standalone native overlay window. */
export function is_overlay_window() {
  try {
    return (
      typeof window !== 'undefined' &&
      new URLSearchParams(window.location.search).get('overlay') === '1'
    );
  } catch {
    return false;
  }
}

/** Return true when running inside the native Tauri desktop shell. */
export function is_tauri_desktop() {
  try {
    return Boolean(
      isTauri() || (typeof window !== 'undefined' && window.__TAURI_INTERNALS__),
    );
  } catch {
    return false;
  }
}

/** Toggle native borderless always-on-top overlay window mode when in Tauri. */
export async function set_native_overlay(
  enabled,
  { width = OVERLAY_BAR_WIDTH, height = OVERLAY_BAR_HEIGHT } = {},
) {
  if (!is_tauri_desktop()) return false;

  try {
    return Boolean(
      await invoke('set_overlay_mode', {
        enabled: Boolean(enabled),
        width,
        height,
      }),
    );
  } catch (error) {
    console.warn('set_overlay_mode failed:', error);
    return false;
  }
}

/** Begin dragging the native overlay window when running inside Tauri. */
export async function start_native_overlay_drag() {
  if (!is_tauri_desktop()) return false;

  try {
    await invoke('start_overlay_drag');
    return true;
  } catch (error) {
    console.warn('start_overlay_drag failed:', error);
    return false;
  }
}
