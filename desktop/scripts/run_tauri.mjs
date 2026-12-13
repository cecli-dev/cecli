#!/usr/bin/env node

import { spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const tauri = join(root, 'node_modules', '@tauri-apps', 'cli', 'tauri.js');

const env = { ...process.env };

if (supports_system_ca(process.versions.node)) {
  env.NODE_OPTIONS = append_node_option(env.NODE_OPTIONS, '--use-system-ca');
}

if (process.platform === 'linux') {
  apply_webkit_policy(env);
}

const child = spawn(process.execPath, [tauri, ...process.argv.slice(2)], {
  cwd: root,
  env,
  stdio: 'inherit',
});

child.on('error', (error) => {
  console.error(`failed to start the Tauri CLI: ${error.message}`);
  process.exitCode = 1;
});

for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
  process.on(signal, () => child.kill(signal));
}

child.on('exit', (code, signal) => {
  if (signal) {
    process.removeAllListeners(signal);
    process.kill(process.pid, signal);
    return;
  }

  process.exitCode = code ?? 1;
});

function supports_system_ca(version) {
  const [major, minor] = version.split('.').map(Number);

  if (major >= 24) return true;
  if (major === 23) return minor >= 9;
  if (major === 22) return minor >= 15;

  return false;
}

function append_node_option(existing, option) {
  const options = existing?.trim();

  if (!options) return option;
  if (options.split(/\s+/).includes(option)) return options;

  return `${options} ${option}`;
}

function is_wsl() {
  if (process.platform !== 'linux') return false;
  if (process.env.WSL_DISTRO_NAME || process.env.WSL_INTEROP) return true;

  try {
    return /microsoft|wsl/i.test(readFileSync('/proc/sys/kernel/osrelease', 'utf8'));
  } catch {
    return false;
  }
}

/**
 * Mirror `configure_webkit()` in src-tauri/src/main.rs.
 *
 * `WEBKIT_DISABLE_DMABUF_RENDERER` is never set: current WebKitGTK leaves the
 * renderer buffer transport empty, which crashes the UI process on the first
 * composited frame. `WEBKIT_DMABUF_RENDERER_FORCE_SHM` is the safe knob.
 */
function apply_webkit_policy(env) {
  const wsl = is_wsl();

  if (is_enabled(env.CECLI_SOFTWARE_WEBKIT)) {
    set_env_if_unset(env, 'WEBKIT_DMABUF_RENDERER_FORCE_SHM', '1');
    set_env_if_unset(env, 'WEBKIT_DISABLE_COMPOSITING_MODE', '1');
    set_env_if_unset(env, 'LIBGL_ALWAYS_SOFTWARE', '1');
    set_env_if_unset(env, 'GALLIUM_DRIVER', 'llvmpipe');

    if (wsl) set_env_if_unset(env, 'GDK_BACKEND', 'x11');
    return;
  }

  if (is_enabled(env.CECLI_HARDWARE_WEBKIT)) return;

  if (wsl) {
    set_env_if_unset(env, 'WEBKIT_DMABUF_RENDERER_FORCE_SHM', '1');
    set_env_if_unset(env, 'LIBGL_ALWAYS_SOFTWARE', '1');
    set_env_if_unset(env, 'GALLIUM_DRIVER', 'llvmpipe');
    return;
  }

  const nvidia = nvidia_loaded();
  const wayland = is_wayland_session(env);
  const x11_backend = forces_x11_backend(env);

  if (nvidia || (wayland && x11_backend)) {
    set_env_if_unset(env, 'WEBKIT_DMABUF_RENDERER_FORCE_SHM', '1');
  }

  if (nvidia && wayland && !x11_backend) {
    set_env_if_unset(env, '__NV_DISABLE_EXPLICIT_SYNC', '1');
  }
}

function nvidia_loaded() {
  return existsSync('/sys/module/nvidia');
}

function is_wayland_session(env) {
  if (env.WAYLAND_DISPLAY) return true;

  return String(env.XDG_SESSION_TYPE ?? '').trim().toLowerCase() === 'wayland';
}

function forces_x11_backend(env) {
  const first = String(env.GDK_BACKEND ?? '')
    .split(',')
    .map((entry) => entry.trim())
    .find((entry) => entry && entry !== '*');

  return first?.toLowerCase() === 'x11';
}

function is_enabled(value) {
  return /^(1|true|yes|on)$/i.test(String(value ?? '').trim());
}

function set_env_if_unset(target, name, value) {
  if (target[name] === undefined) target[name] = value;
}
