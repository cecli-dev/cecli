#!/usr/bin/env bash
# Verify that the built Linux bundles expose /usr/bin/ce-underscore, declare the
# runtime libraries they link against, and stay within the glibc floor.
#
# Tauri installs the main binary at /usr/bin/ce-underscore because
# mainBinaryName is ce-underscore, and puts resources under
# /usr/lib/cecli/_up_/. This script only inspects artifacts; it never installs
# or runs the app. AppImage inspection calls `--appimage-extract`, which only
# unpacks the SquashFS image.
#
#   check_linux_bundle.sh [bundle-dir]
#
# bundle-dir defaults to target/release/bundle at the repository root. Missing
# package types are skipped with a warning so the script works for partial
# builds. When `CI` is set, a missing inspection tool is an error instead of a
# skipped check.
#
# glibc ceilings default to what each target family needs:
#   rpm      2.34  RHEL 9, Rocky 9 and Alma 9
#   deb      2.35  Ubuntu 22.04 build host
#   appimage 2.35  libraries bundled from the build host
# Override them with CECLI_MAX_GLIBC_RPM, CECLI_MAX_GLIBC_DEB, or
# CECLI_MAX_GLIBC_APPIMAGE.

main() {
  set -euo pipefail

  local bundle_dir="${1:-target/release/bundle}"
  local failures=0

  local checker result
  for checker in check_deb check_appimage check_rpm; do
    result=0
    "$checker" "$bundle_dir" || result=$?
    failures=$((failures + result))
  done

  if [[ "$failures" -ne 0 ]]; then
    printf 'error: %s Linux bundle check(s) failed\n' "$failures" >&2
    return 1
  fi

  printf 'all inspected Linux bundles are valid\n'
}

check_deb() {
  local bundle_dir="$1"
  local deb
  deb="$(first_match "$bundle_dir/deb/*.deb")"

  if [[ -z "$deb" ]]; then
    printf 'warning: no deb under %s/deb; skipping\n' "$bundle_dir" >&2
    return 0
  fi

  if ! command -v dpkg-deb >/dev/null 2>&1; then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: dpkg-deb is unavailable; cannot inspect %s\n' "$deb" >&2
      return 1
    fi

    printf 'warning: dpkg-deb is unavailable; cannot inspect %s\n' "$deb" >&2
    return 0
  fi

  # dpkg-deb lists "mode owner ... path" and may omit the "./" path prefix.
  # Do not use grep -q: it closes the pipe early, and pipefail treats the SIGPIPE as failure.
  if ! dpkg-deb --contents "$deb" | grep -E '(^|/|[[:space:]])usr/bin/ce-underscore$' >/dev/null; then
    printf 'error: %s has no /usr/bin/ce-underscore\n' "$deb" >&2
    return 1
  fi

  local extract_dir
  extract_dir="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '$extract_dir'" RETURN

  if ! dpkg-deb --extract "$deb" "$extract_dir" >/dev/null 2>&1; then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: could not extract %s; cannot check the glibc floor\n' "$deb" >&2
      return 1
    fi

    printf 'warning: could not extract %s; skipping the glibc check\n' "$deb" >&2
    return 0
  fi

  check_glibc deb "${CECLI_MAX_GLIBC_DEB:-2.35}" "$extract_dir/usr/bin/ce-underscore" || return 1
  printf 'deb ok: %s\n' "$deb"
}

check_appimage() {
  local bundle_dir="$1"
  local appimage
  appimage="$(first_match "$bundle_dir/appimage/*.AppImage")"

  if [[ -z "$appimage" ]]; then
    printf 'warning: no AppImage under %s/appimage; skipping\n' "$bundle_dir" >&2
    return 0
  fi

  local extract_dir
  extract_dir="$(mktemp -d)"
  local appimage_abs
  # Extraction cd's into a temp dir, so anchor the AppImage path first.
  appimage_abs="$(realpath "$appimage")"
  # shellcheck disable=SC2064
  trap "rm -rf '$extract_dir'" RETURN

  if ! (cd "$extract_dir" && "$appimage_abs" --appimage-extract >/dev/null 2>&1); then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: could not extract %s\n' "$appimage" >&2
      return 1
    fi

    printf 'warning: could not extract %s; skipping\n' "$appimage" >&2
    return 0
  fi

  if [[ ! -x "$extract_dir/squashfs-root/usr/bin/ce-underscore" ]]; then
    printf 'error: %s has no usr/bin/ce-underscore\n' "$appimage" >&2
    return 1
  fi

  check_glibc appimage "${CECLI_MAX_GLIBC_APPIMAGE:-2.35}" \
    "$extract_dir/squashfs-root/usr/bin/ce-underscore" || return 1
  printf 'AppImage ok: %s\n' "$appimage"
}

check_rpm() {
  local bundle_dir="$1"
  local rpm
  rpm="$(first_match "$bundle_dir/rpm/*.rpm")"

  if [[ -z "$rpm" ]]; then
    printf 'warning: no rpm under %s/rpm; skipping\n' "$bundle_dir" >&2
    return 0
  fi

  if ! command -v rpm >/dev/null 2>&1; then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: rpm is unavailable; cannot inspect %s\n' "$rpm" >&2
      return 1
    fi

    printf 'warning: rpm is unavailable; cannot inspect %s\n' "$rpm" >&2
    return 0
  fi

  local files requires failures=0
  files="$(rpm -qlp "$rpm")" || return 1
  requires="$(rpm -qpR "$rpm")" || return 1

  local names name
  names="$(rpm -qp --qf '[%{REQUIRENAME}\n]' "$rpm")" || return 1

  # Pass `--qf` instead of `-qpR` because rpm::Dependency::any() renders a
  # versioned spec as the literal capability name "pkg >= 1.0".
  while IFS= read -r name; do
    if [[ -z "$name" || "$name" == "("* ]]; then
      continue
    fi

    if [[ "$name" =~ [[:space:]] ]]; then
      printf 'error: %s requires "%s", which is not a valid capability name\n' \
        "$rpm" "$name" >&2
      failures=$((failures + 1))
    fi
  done <<< "$names"

  local required
  for required in webkit2gtk4.1 gtk3 glibc; do
    if ! grep -qE "^${required}([[:space:]]|$)" <<< "$requires"; then
      printf 'error: %s does not require %s\n' "$rpm" "$required" >&2
      failures=$((failures + 1))
    fi
  done

  local path
  for path in /usr/bin/ce-underscore /usr/lib/cecli/_up_/server.py \
    /usr/lib/cecli/_up_/static/index.html; do
    if ! grep -Fqx "$path" <<< "$files"; then
      printf 'error: %s does not install %s\n' "$rpm" "$path" >&2
      failures=$((failures + 1))
    fi
  done

  local desktop
  desktop="$(grep -E '^/usr/share/applications/.*\.desktop$' <<< "$files" | head -n 1 || true)"

  if [[ -z "$desktop" ]]; then
    printf 'error: %s does not install a .desktop entry\n' "$rpm" >&2
    failures=$((failures + 1))
  elif ! check_rpm_desktop_exec "$rpm" "$desktop"; then
    failures=$((failures + 1))
  fi

  local extract_dir
  extract_dir="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '$extract_dir'" RETURN

  if extract_rpm_member "$rpm" /usr/bin/ce-underscore "$extract_dir" >/dev/null 2>&1; then
    check_glibc rpm "${CECLI_MAX_GLIBC_RPM:-2.34}" \
      "$extract_dir/usr/bin/ce-underscore" || failures=$((failures + 1))
  elif [[ -n "${CI:-}" ]]; then
    printf 'error: could not extract /usr/bin/ce-underscore from %s\n' "$rpm" >&2
    failures=$((failures + 1))
  else
    printf 'warning: could not extract /usr/bin/ce-underscore from %s; skipping the glibc check\n' \
      "$rpm" >&2
  fi

  if [[ "$failures" -ne 0 ]]; then
    return 1
  fi

  printf 'rpm ok: %s\n' "$rpm"
}

check_rpm_desktop_exec() {
  local rpm="$1" desktop="$2"

  if ! rpm_tools_available; then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: rpm2cpio or cpio is unavailable; cannot inspect %s\n' "$desktop" >&2
      return 1
    fi

    printf 'warning: rpm2cpio or cpio is unavailable; cannot inspect %s\n' "$desktop" >&2
    return 0
  fi

  local extract_dir status=0
  extract_dir="$(mktemp -d)"

  if ! extract_rpm_member "$rpm" "$desktop" "$extract_dir" >/dev/null 2>&1; then
    printf 'error: could not extract %s from %s\n' "$desktop" "$rpm" >&2
    status=1
  elif ! grep -qE '^Exec=[^ ]*ce-underscore([[:space:]]|$)' "$extract_dir$desktop"; then
    printf 'error: %s Exec= does not point at ce-underscore\n' "$desktop" >&2
    status=1
  fi

  rm -rf "$extract_dir"
  return "$status"
}

extract_rpm_member() {
  local rpm member="$2" destination="$3"

  # cd into destination, so anchor a relative package path first.
  rpm="$(realpath "$1")"

  # rpm2cpio exits 1 for Tauri RPMs, which omit LONGARCHIVESIZE, even though it
  # writes the full payload. Ignore that status and verify the extracted member.
  (cd "$destination" && rpm2cpio "$rpm" | cpio -idm --quiet ".$member") >/dev/null 2>&1 || true

  [[ -e "$destination$member" ]]
}

check_glibc() {
  local label="$1" ceiling="$2" binary="$3"

  if [[ ! -f "$binary" ]]; then
    printf 'warning: %s is missing; skipping the glibc check\n' "$binary" >&2
    return 0
  fi

  if ! command -v objdump >/dev/null 2>&1; then
    if [[ -n "${CI:-}" ]]; then
      printf 'error: objdump is unavailable; cannot inspect the glibc floor of %s\n' \
        "$binary" >&2
      return 1
    fi

    printf 'warning: objdump is unavailable; cannot inspect the glibc floor of %s\n' "$binary" >&2
    return 0
  fi

  local floor
  floor="$(objdump -T "$binary" 2>/dev/null \
    | grep -oE 'GLIBC_2\.[0-9]+' | sed 's/^GLIBC_//' | sort -Vu | tail -n 1 || true)"

  if [[ -z "$floor" ]]; then
    printf 'warning: %s has no versioned GLIBC symbols; skipping the glibc check\n' "$binary" >&2
    return 0
  fi

  if [[ "$(printf '%s\n%s\n' "$floor" "$ceiling" | sort -Vu | tail -n 1)" != "$ceiling" ]]; then
    printf 'error: %s requires %s, above the %s ceiling\n' "$binary" "$floor" "$ceiling" >&2
    return 1
  fi

  printf '%s glibc floor ok: %s <= %s\n' "$label" "$floor" "$ceiling"
}

rpm_tools_available() {
  command -v rpm2cpio >/dev/null 2>&1 && command -v cpio >/dev/null 2>&1
}

first_match() {
  local pattern="$1"
  local matches

  # shellcheck disable=SC2086
  matches=( $pattern )
  if [[ "${#matches[@]}" -eq 0 || ! -e "${matches[0]}" ]]; then
    return 0
  fi

  printf '%s\n' "${matches[0]}"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
