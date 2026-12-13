#!/bin/sh
# Stop the app-harness bridge before an update replaces files, then verify that
# bridge.json still describes the binary that is now installed.
#
# Run directly; the first argument selects what happens:
#
#   stop_bridge_before_update   stop the bridge; "no bridge" is success
#   verify_bridge_version       fail when bridge.json.version != --version
#
# `ce-underscore --stop-bridge` exits 0 both when it stopped a bridge and when
# no bridge was running, so a missing binary is also treated as success: a
# pip-only cecli install has no desktop app and nothing to stop.
#
# Platform hooks:
# - Windows: referenced from tauri.release.conf.json through nsis-hooks.nsh.
# - Linux: referenced from tauri.release.conf.json as the deb/rpm maintainer
#   script. dpkg and rpm run it through /bin/sh, so this file must stay POSIX:
#   no bash arrays, `[[ ]]`, `local`, or `set -o pipefail`. rpm also runs the
#   script with `-e`, so every command that can fail is guarded.
# - macOS: the .dmg has no pre-install hook. The cask template calls
#   stop_bridge_before_update in `preflight` and verify_bridge_version in
#   `postflight`; a .pkg postinstall must do the same before/after replacing
#   ce-underscore.app.
#
# Package managers invoke the script with transaction arguments (`install`,
# `upgrade`, `configure`, or an RPM install count). Those run maintainer mode:
# the bridge is stopped before files move and checked afterwards, but a failure
# only prints a warning. A bridge from the previous version is expected while
# rpm/dpkg replace files, and `dnf upgrade` must not abort because of it. Pass
# `stop`, `verify`, or `all` explicitly to get a failing exit status.

stop_bridge_before_update() {
  ce_binary=$(ce_underscore_binary) || ce_binary=""

  if [ -z "$ce_binary" ]; then
    printf 'ce-underscore is not installed; no bridge to stop\n'
    return 0
  fi

  printf 'stopping the app-harness bridge via %s\n' "$ce_binary"

  ce_status=0
  if ce_have timeout; then
    timeout 20 "$ce_binary" --stop-bridge </dev/null >/dev/null 2>&1 || ce_status=$?
  else
    "$ce_binary" --stop-bridge </dev/null >/dev/null 2>&1 || ce_status=$?
  fi

  if [ "$ce_status" -eq 0 ]; then
    return 0
  fi

  ce_file=$(ce_bridge_file) || ce_file=""
  if [ -z "$ce_file" ] || [ ! -f "$ce_file" ]; then
    printf 'ce-underscore --stop-bridge exited %s; no bridge file, treating as "no bridge"\n' \
      "$ce_status" >&2
    return 0
  fi

  printf 'error: failed to stop the app-harness bridge (exit %s)\n' "$ce_status" >&2
  return "$ce_status"
}

verify_bridge_version() {
  ce_file=$(ce_bridge_file) || ce_file=""

  if [ -z "$ce_file" ] || [ ! -f "$ce_file" ]; then
    printf 'no bridge file; nothing to verify\n'
    return 0
  fi

  ce_bridge_version=$(ce_stored_bridge_version "$ce_file") || ce_bridge_version=""
  if [ -z "$ce_bridge_version" ]; then
    printf 'warning: %s has no readable version; skipping the skew check\n' "$ce_file" >&2
    return 0
  fi

  ce_binary=$(ce_underscore_binary) || ce_binary=""
  if [ -z "$ce_binary" ]; then
    printf 'error: cannot verify the bridge version: ce-underscore is not installed\n' >&2
    return 4
  fi

  ce_new_version=$(ce_binary_version "$ce_binary") || ce_new_version=""
  if [ -z "$ce_new_version" ]; then
    printf 'error: %s --version did not report a version\n' "$ce_binary" >&2
    return 4
  fi

  if [ "$ce_bridge_version" != "$ce_new_version" ]; then
    printf 'version skew: %s reports %s but %s reports %s\n' \
      "$ce_file" "$ce_bridge_version" "$ce_binary" "$ce_new_version" >&2
    printf 'The old bridge was not stopped before its files were replaced. Run:\n' >&2
    printf '  ce-underscore --stop-bridge\n' >&2
    printf 'then start the bridge again with:\n' >&2
    printf '  ce-underscore --ensure-bridge\n' >&2
    return 3
  fi

  printf 'bridge version %s matches %s\n' "$ce_new_version" "$ce_binary"
}

maintainer_mode() {
  ce_stop_status=0
  stop_bridge_before_update || ce_stop_status=$?

  if [ "$ce_stop_status" -ne 0 ]; then
    printf 'warning: could not stop the app-harness bridge (exit %s); continuing\n' \
      "$ce_stop_status" >&2
  fi

  ce_verify_status=0
  verify_bridge_version || ce_verify_status=$?

  if [ "$ce_verify_status" -ne 0 ]; then
    printf 'warning: bridge version check failed (exit %s); continuing\n' \
      "$ce_verify_status" >&2
    printf 'Run ce-underscore --stop-bridge before starting the app again.\n' >&2
  fi

  return 0
}

usage() {
  cat >&2 <<'EOF'
usage: stop_bridge_before_update.sh [stop|verify|all]

  stop    stop a running bridge; a missing bridge is success
  verify  fail when bridge.json.version differs from ce-underscore --version
  all     stop, then verify (default when run without arguments)

Package-manager arguments (install, upgrade, configure, or an RPM install
count) run maintainer mode, which never fails the package transaction.
EOF
}

main() {
  case "${1:-}" in
    stop) stop_bridge_before_update ;;
    verify) verify_bridge_version ;;
    all)
      stop_bridge_before_update
      verify_bridge_version
      ;;
    -h | --help)
      usage
      return 0
      ;;
    "")
      stop_bridge_before_update
      verify_bridge_version
      ;;
    *) maintainer_mode ;;
  esac
}

ce_have() {
  command -v "$1" >/dev/null 2>&1
}

ce_effective_home() {
  ce_user=${SUDO_USER:-}

  if [ "$(id -u)" -eq 0 ] && [ -n "$ce_user" ] && [ "$ce_user" != root ]; then
    if ce_have getent; then
      ce_home=$(getent passwd "$ce_user" 2>/dev/null | cut -d: -f6) || ce_home=""
      if [ -n "$ce_home" ]; then
        printf '%s\n' "$ce_home"
        return 0
      fi
    fi
  fi

  printf '%s\n' "$HOME"
}

ce_runtime_dir() {
  if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "$XDG_RUNTIME_DIR" ]; then
    printf '%s\n' "$XDG_RUNTIME_DIR"
    return 0
  fi

  ce_user=${SUDO_USER:-}
  if [ "$(id -u)" -eq 0 ] && [ -n "$ce_user" ] && [ "$ce_user" != root ]; then
    ce_uid=$(id -u "$ce_user" 2>/dev/null) || ce_uid=""
    if [ -n "$ce_uid" ] && [ -d "/run/user/$ce_uid" ]; then
      printf '%s\n' "/run/user/$ce_uid"
      return 0
    fi
  fi

  return 1
}

ce_bridge_file() {
  if [ -n "${CECLI_BRIDGE_FILE:-}" ]; then
    printf '%s\n' "$CECLI_BRIDGE_FILE"
    return 0
  fi

  ce_home=$(ce_effective_home) || ce_home=""

  case "$(uname -s)" in
    Darwin)
      printf '%s\n' "$ce_home/Library/Application Support/cecli/bridge.json"
      ;;
    Linux)
      ce_runtime=$(ce_runtime_dir) || ce_runtime=""
      if [ -n "$ce_runtime" ] && [ -d "$ce_runtime" ]; then
        printf '%s\n' "$ce_runtime/cecli/bridge.json"
      else
        printf '%s\n' "$ce_home/.cache/cecli/bridge.json"
      fi
      ;;
    *)
      printf '%s\n' "${LOCALAPPDATA:-$ce_home}/cecli/bridge.json"
      ;;
  esac
}

ce_underscore_binary() {
  if [ -n "${CECLI_DESKTOP_BIN:-}" ]; then
    printf '%s\n' "$CECLI_DESKTOP_BIN"
    return 0
  fi

  ce_candidate=""
  case "$(uname -s)" in
    Darwin)
      ce_candidate=$(ce_first_executable \
        "/Applications/cecli.app/Contents/MacOS/ce-underscore" \
        "/Applications/ce-underscore.app/Contents/MacOS/ce-underscore") || ce_candidate=""
      ;;
    Linux)
      ce_candidate=$(ce_first_executable \
        /usr/bin/ce-underscore /usr/local/bin/ce-underscore) || ce_candidate=""
      ;;
  esac

  if [ -z "$ce_candidate" ]; then
    ce_candidate=$(command -v ce-underscore 2>/dev/null) || ce_candidate=""
  fi

  if [ -z "$ce_candidate" ]; then
    return 1
  fi

  printf '%s\n' "$ce_candidate"
}

ce_first_executable() {
  for ce_candidate in "$@"; do
    if [ -n "$ce_candidate" ] && [ -x "$ce_candidate" ]; then
      printf '%s\n' "$ce_candidate"
      return 0
    fi
  done

  return 1
}

ce_stored_bridge_version() {
  sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$1" | head -n 1
}

ce_binary_version() {
  "$1" --version 2>/dev/null \
    | grep -oE '[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.]+)?' \
    | head -n 1
}

main "$@"
