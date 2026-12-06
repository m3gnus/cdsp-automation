#!/bin/bash
set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"

UPSTREAM_URL="https://github.com/librespot-org/librespot.git"
UPSTREAM_COMMIT="d36f9f1907e8cc9d68a93f8ebc6b627b1bf7267d"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${CDSP_AUTOMATION_LIBRESPOT_TARGET:-/usr/local/bin/librespot-cdsp}"
DROPIN_DIR="${CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR:-/etc/systemd/system/raspotify.service.d}"
DROPIN="$DROPIN_DIR/cdsp-volume-sync.conf"
CALLBACK="${CDSP_AUTOMATION_VOLUME_CALLBACK:-/usr/local/libexec/airplay_volume_bridge.py}"
MARKER="${CDSP_AUTOMATION_LIBRESPOT_MARKER:-/var/lib/cdsp-automation/librespot-volume-sync.sha256}"
# The marker records the release tag of the installed receiver.  Only this
# exact format is understood: anything else - including the patch-digest
# markers older deployments left behind - forces one re-download and is then
# rewritten in this format.
MARKER_FORMAT="cdsp-volume-sync/3"
# Bump to publish a fresh build of an unchanged patch.
BUILD_FORMAT="cdsp-volume-sync/2"
BUILD_FEATURES="alsa-backend,native-tls,with-avahi"
ASSET_NAME="librespot-cdsp"
# Only read by CI and source builds; a Pi installs RELEASE_TAG's binary.
PATCH_FILE="$SCRIPT_DIR/../librespot-volume-sync/librespot-v0.8.0-volume-sync.patch"
# What `--release-tag` computes from the patch; tests/test_volume_sync.py
# fails until this is updated after a patch change.
RELEASE_TAG="librespot-cdsp-82a932242f75"
# shellcheck source=prebuilt_release.sh
source "$SCRIPT_DIR/prebuilt_release.sh"

: "${SPOTIFY_ALSA_DEVICE:=}"
# Fixed in scripts/settings.py too.
COMMAND_SOCKET="/run/raspotify/cdsp-volume.sock"
ACK_SOCKET="/run/airplay-volume-bridge/input.sock"
VOLUME_SYNC_GROUP="audio"

BUILD_DIR=""
deployment_started=false
deployment_complete=false
had_target=false
had_dropin=false

validate_settings() {
  # An allowlist, so whitespace, quotes, $, backticks and systemd's % specifier
  # can never reach the rendered unit file.
  local device_pattern='^[A-Za-z0-9_:,=./@-]+$'
  if [[ -n "$SPOTIFY_ALSA_DEVICE" && ! "$SPOTIFY_ALSA_DEVICE" =~ $device_pattern ]]; then
    echo "SPOTIFY_ALSA_DEVICE contains unsupported characters: $SPOTIFY_ALSA_DEVICE" >&2
    return 1
  fi
}

render_dropin() {
  local device_flag=""
  validate_settings || return 1
  # Empty means "leave raspotify's own device configuration in force": the
  # drop-in resets ExecStart= but not the base unit's EnvironmentFile=, so
  # omitting --device preserves whatever the raspotify package was told to use.
  if [[ -n "$SPOTIFY_ALSA_DEVICE" ]]; then
    device_flag=" --device $SPOTIFY_ALSA_DEVICE"
  fi
  cat <<EOF
[Unit]
Wants=airplay-volume-bridge.service
After=airplay-volume-bridge.service

[Service]
ExecStart=
ExecStart=$TARGET$device_flag
Environment=LIBRESPOT_MIXER=softvol
Environment=LIBRESPOT_VOLUME_CTRL=fixed
Environment=LIBRESPOT_ZEROCONF_BACKEND=avahi
Environment="LIBRESPOT_ONEVENT=/usr/bin/python3 $CALLBACK --notify-spotify"
Environment=CDSP_SPOTIFY_VOLUME_SOCKET=$COMMAND_SOCKET
Environment=CDSP_SPOTIFY_VOLUME_ACK_SOCKET=$ACK_SOCKET
Group=$VOLUME_SYNC_GROUP
EOF
}

computed_release_tag() {
  digest_tag librespot-cdsp "$BUILD_FORMAT" "$UPSTREAM_COMMIT" \
    "$(sha256_stream < "$PATCH_FILE")" "$BUILD_FEATURES"
}

# Clone, patch, test and compile; prints the binary's path.
compile_candidate() {
  local required
  for required in git cargo rustc pkg-config; do
    command -v "$required" >/dev/null || { echo "Missing build prerequisite: $required" >&2; return 1; }
  done
  # Runs inside $(...), where set -e does not reach: every step checks itself.
  # Build output goes to stderr so stdout carries only the binary's path.
  git clone --filter=blob:none "$UPSTREAM_URL" "$BUILD_DIR/librespot" >&2 || return 1
  git -C "$BUILD_DIR/librespot" checkout --detach "$UPSTREAM_COMMIT" >&2 || return 1
  git -C "$BUILD_DIR/librespot" apply --check "$PATCH_FILE" >&2 || return 1
  git -C "$BUILD_DIR/librespot" apply "$PATCH_FILE" >&2 || return 1
  cargo test --manifest-path "$BUILD_DIR/librespot/Cargo.toml" \
    -p librespot-playback --no-default-features --features alsa-backend,native-tls >&2 || return 1
  cargo build --release --manifest-path "$BUILD_DIR/librespot/Cargo.toml" \
    --no-default-features --features "$BUILD_FEATURES" >&2 || return 1
  printf '%s\n' "$BUILD_DIR/librespot/target/release/librespot"
}

# Download the published binary for this CPU; prints its path.
fetch_candidate() {
  local file="$BUILD_DIR/librespot-cdsp"
  fetch_release_asset "$RELEASE_TAG" "$ASSET_NAME" "$file" "Spotify Connect receiver" || return 1
  printf '%s\n' "$file"
}

marker_matches() {
  local expected="$1" format recorded
  [[ -f "$MARKER" ]] || return 1
  read -r format recorded < "$MARKER" 2>/dev/null || return 1
  [[ "$format" == "$MARKER_FORMAT" && "$recorded" == "$expected" ]]
}

write_marker() {
  local tag="$1" marker_tmp install_user install_group
  install_user="$(id -un)"
  install_group="$(id -gn)"
  if [[ ! "$install_group" =~ ^[a-zA-Z0-9._-]+$ ]]; then
    echo "Could not determine a safe primary group for $install_user" >&2
    return 1
  fi
  marker_tmp="$BUILD_DIR/librespot-volume-sync.marker"
  printf '%s %s\n' "$MARKER_FORMAT" "$tag" > "$marker_tmp"
  sudo install -d -m 0750 -o "$install_user" -g "$install_group" "$(dirname "$MARKER")"
  sudo install -m 0644 "$marker_tmp" "$MARKER"
}

rollback() {
  if [[ "$had_target" == true ]]; then
    sudo install -m 0755 "$BUILD_DIR/previous-librespot" "$TARGET"
  else
    sudo rm -f "$TARGET"
  fi
  if [[ "$had_dropin" == true ]]; then
    sudo install -m 0644 "$BUILD_DIR/previous-dropin" "$DROPIN"
  else
    sudo rm -f "$DROPIN"
  fi
  sudo systemctl daemon-reload
  sudo systemctl restart raspotify.service || true
}

cleanup() {
  local rc=$?
  trap - EXIT
  if [[ "$deployment_started" == true && "$deployment_complete" != true ]]; then
    echo "Spotify volume-sync installation did not complete; rolling back." >&2
    set +e
    rollback
  fi
  [[ -n "$BUILD_DIR" ]] && rm -rf "$BUILD_DIR"
  exit "$rc"
}

uninstall() {
  sudo rm -f "$DROPIN" "$TARGET" "$MARKER"
  sudo systemctl daemon-reload
  sudo systemctl restart raspotify.service
}

warn_about_unknown_device() {
  [[ -n "$SPOTIFY_ALSA_DEVICE" ]] || return 0
  command -v aplay >/dev/null || return 0
  # A warning, never a gate: whether a custom pcm.* in /etc/asound.conf is
  # enumerated cannot be decided here, and librespot opens ALSA lazily, so a
  # false negative must cost a log line rather than a blocked install.
  if ! aplay -L 2>/dev/null | grep -qx -- "$SPOTIFY_ALSA_DEVICE"; then
    echo "WARNING: ALSA did not enumerate '$SPOTIFY_ALSA_DEVICE'; Spotify audio may be silent." >&2
    echo "         Check /etc/asound.conf and the output of 'aplay -L'." >&2
  fi
}

main() {
  local candidate dropin_candidate pid

  if [[ "${1:-}" == "--uninstall" ]]; then
    uninstall
    exit 0
  fi
  if [[ "${1:-}" == "--print-dropin" ]]; then
    render_dropin
    exit 0
  fi
  # CI entry points: name the release the patch belongs to, and compile the
  # asset for it.  Neither touches the installed receiver.
  if [[ "${1:-}" == "--release-tag" ]]; then
    computed_release_tag
    exit 0
  fi
  if [[ "${1:-}" == "--build-only" ]]; then
    local out_dir="${2:?usage: $0 --build-only OUT_DIR}"
    BUILD_DIR="$(mktemp -d)"
    trap 'rm -rf "$BUILD_DIR"' EXIT
    candidate="$(compile_candidate)"
    "$candidate" --version | grep -q 'librespot 0.8.0'
    publish_asset "$candidate" "$out_dir" "$ASSET_NAME"
    echo "Built $out_dir for $(computed_release_tag)"
    exit 0
  fi

  BUILD_DIR="$(mktemp -d)"
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  [[ -x "$CALLBACK" ]] || { echo "Install the network volume bridge before librespot volume sync" >&2; exit 1; }

  dropin_candidate="$BUILD_DIR/cdsp-volume-sync.conf"
  render_dropin > "$dropin_candidate"

  local rebuild=true
  if marker_matches "$RELEASE_TAG" && [[ -f "$TARGET" ]]; then
    rebuild=false
  fi
  if [[ "$rebuild" == false ]] &&
     [[ -f "$DROPIN" ]] && cmp -s "$dropin_candidate" "$DROPIN"; then
    echo "Spotify volume sync is already current ($RELEASE_TAG)."
    warn_about_unknown_device
    exit 0
  fi

  if [[ "$rebuild" == true ]]; then
    if [[ "$BUILD_FROM_SOURCE" == 1 ]]; then
      candidate="$(compile_candidate)"
    else
      candidate="$(fetch_candidate)"
    fi
    # Also proves a downloaded binary's shared libraries resolve on this system.
    "$candidate" --version | grep -q 'librespot 0.8.0'
  else
    echo "Patched librespot $RELEASE_TAG is already installed; reusing $TARGET."
    candidate=""
  fi

  if [[ -f "$TARGET" ]]; then
    had_target=true
    cp -p "$TARGET" "$BUILD_DIR/previous-librespot"
  fi
  if [[ -f "$DROPIN" ]]; then
    had_dropin=true
    cp -p "$DROPIN" "$BUILD_DIR/previous-dropin"
  fi

  deployment_started=true
  if [[ -n "$candidate" ]]; then
    sudo install -m 0755 "$candidate" "$TARGET.new"
    sudo mv "$TARGET.new" "$TARGET"
  fi
  sudo install -d -m 0755 "$DROPIN_DIR"
  sudo install -m 0644 "$dropin_candidate" "$DROPIN"
  sudo systemctl daemon-reload
  sudo systemctl restart airplay-volume-bridge.service raspotify.service
  sleep 3
  pid="$(systemctl show -p MainPID --value raspotify.service)"
  if ! systemctl is-active --quiet raspotify.service \
    || ! systemctl is-active --quiet airplay-volume-bridge.service \
    || [[ ! "$pid" =~ ^[1-9][0-9]*$ ]] \
    || [[ "$(sudo readlink -f "/proc/$pid/exe")" != "$TARGET" ]] \
    || [[ ! -S "$COMMAND_SOCKET" ]]; then
    echo "Patched librespot did not become healthy." >&2
    exit 1
  fi
  deployment_complete=true
  write_marker "$RELEASE_TAG"
  warn_about_unknown_device
  echo "Installed bidirectional Spotify Connect volume sync through CamillaDSP."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
