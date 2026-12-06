#!/bin/bash
set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"

UPSTREAM_URL="https://github.com/HEnquist/camilladsp.git"
UPSTREAM_COMMIT="05e9cfcdf43c0dfe078ed3feb8af4c8bd701fd74"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_FILE="$SCRIPT_DIR/../camilladsp-iso226/camilladsp-v4.1.3-iso226.patch"
if [[ -n "${1:-}" && "${1:-}" != --* ]]; then
  PATCH_FILE="$1"
fi
TARGET="${CDSP_AUTOMATION_CAMILLADSP_TARGET:-/usr/local/bin/camilladsp}"
BACKUP="${CDSP_AUTOMATION_CAMILLADSP_BACKUP:-$TARGET.pre-iso226}"
# While this receipt names the Iso226 engine, the source switcher and the
# control UI offer ISO 226 loudness.
RECEIPT="${CDSP_AUTOMATION_ISO226_RECEIPT:-/var/lib/cdsp-automation/iso226-engine.json}"
# The engine is compiled once by .github/workflows/prebuilt-binaries.yml and
# published as a release asset, so no Pi needs a Rust toolchain.  Set
# CDSP_AUTOMATION_BUILD_FROM_SOURCE=1 (with Rust 1.90+ installed) to compile it
# here instead, e.g. on a CPU the release does not cover.
RELEASES_URL="${CDSP_AUTOMATION_RELEASES_URL:-https://github.com/m3gnus/cdsp-automation/releases/download}"
BUILD_FROM_SOURCE="${CDSP_AUTOMATION_BUILD_FROM_SOURCE:-0}"
ASSET_NAME="camilladsp"
# Bump to publish a fresh build of an unchanged patch.
BUILD_FORMAT="camilladsp-iso226/1"

sha256_stream() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    shasum -a 256 | awk '{print $1}'
  fi
}

# Everything that decides what the compiled binary contains.  The release tag
# is derived from it, so a changed patch can never be served an old binary.
release_tag() {
  local digest
  digest="$(printf '%s\n%s\n%s\n' "$BUILD_FORMAT" "$UPSTREAM_COMMIT" "$(sha256_stream < "$PATCH_FILE")" | sha256_stream)"
  printf 'camilladsp-iso226-%s\n' "${digest:0:12}"
}

machine_arch() {
  local arch
  arch="$(uname -m)"
  [[ "$arch" == arm64 ]] && arch=aarch64
  printf '%s\n' "$arch"
}

# Clone, patch, test and compile; leaves the binary at $CANDIDATE.
compile_candidate() {
  for required in git cargo rustc; do
    command -v "$required" >/dev/null || { echo "Missing build prerequisite: $required" >&2; exit 1; }
  done
  rust_version="$(rustc --version | awk '{print $2}')"
  if [[ "$(printf '%s\n' 1.90.0 "$rust_version" | sort -V | head -n1)" != "1.90.0" ]]; then
    echo "Rust 1.90 or newer is required; found $rust_version" >&2
    exit 1
  fi
  git clone --filter=blob:none "$UPSTREAM_URL" "$BUILD_DIR/camilladsp"
  git -C "$BUILD_DIR/camilladsp" checkout --detach "$UPSTREAM_COMMIT"
  git -C "$BUILD_DIR/camilladsp" apply --check "$PATCH_FILE"
  git -C "$BUILD_DIR/camilladsp" apply "$PATCH_FILE"
  cargo test --manifest-path "$BUILD_DIR/camilladsp/Cargo.toml" --lib
  cargo build --release --manifest-path "$BUILD_DIR/camilladsp/Cargo.toml"
  CANDIDATE="$BUILD_DIR/camilladsp/target/release/camilladsp"
}

# Download the published binary for this patch and CPU; leaves it at $CANDIDATE.
fetch_candidate() {
  local tag arch url expected actual
  tag="$(release_tag)"
  arch="$(machine_arch)"
  url="$RELEASES_URL/$tag/$ASSET_NAME-$arch"
  CANDIDATE="$BUILD_DIR/camilladsp"
  echo "Downloading the prebuilt ISO 226 engine ($tag, $arch)..."
  if ! curl -fsSL --retry 3 -o "$CANDIDATE" "$url" \
     || ! curl -fsSL --retry 3 -o "$CANDIDATE.sha256" "$url.sha256"; then
    echo "No prebuilt ISO 226 engine at $url." >&2
    echo "Either the release for this patch is not published yet, or $arch is not a" >&2
    echo "built CPU (64-bit Raspberry Pi OS is).  To compile it here instead, install" >&2
    echo "Rust 1.90+ and rerun with CDSP_AUTOMATION_BUILD_FROM_SOURCE=1." >&2
    exit 1
  fi
  read -r expected _ < "$CANDIDATE.sha256" || expected=""
  actual="$(sha256_stream < "$CANDIDATE")"
  if [[ ! "$expected" =~ ^[0-9a-f]{64}$ || "$actual" != "$expected" ]]; then
    echo "The downloaded ISO 226 engine does not match its published checksum." >&2
    exit 1
  fi
  chmod 0755 "$CANDIDATE"
}

if [[ "${1:-}" == "--uninstall" ]]; then
  # "Uninstall All" runs this on every install.  Without a receipt this helper
  # never installed an engine, and $TARGET is left alone.
  if [[ ! -f "$RECEIPT" ]]; then
    echo "No ISO 226 install receipt at $RECEIPT; leaving $TARGET untouched."
    exit 0
  fi
  if [[ -f "$BACKUP" ]]; then
    sudo install -m 0755 "$BACKUP" "$TARGET"
    sudo rm -f "$BACKUP"
  else
    sudo rm -f "$TARGET"
  fi
  sudo rm -f "$RECEIPT"
  sudo systemctl restart camilladsp.service
  exit 0
fi

# Replacing $TARGET only changes what plays if camilladsp.service actually
# starts that path.  Decide that before any toolchain check, clone or compile,
# so an incompatible layout costs a message instead of a full Rust build.
engine_preflight() {
  local pid exec_line exec_path target resolved
  target="$(readlink -f "$TARGET" 2>/dev/null || printf '%s' "$TARGET")"
  if ! systemctl cat camilladsp.service >/dev/null 2>&1; then
    echo "camilladsp.service is not installed" >&2
    return 1
  fi
  pid="$(systemctl show -p MainPID --value camilladsp.service 2>/dev/null || true)"
  if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
    # Exactly the evidence the post-install verification below trusts.
    if [[ "$(sudo readlink -f "/proc/$pid/exe" 2>/dev/null || true)" == "$target" ]]; then
      return 0
    fi
    echo "camilladsp.service is running a binary other than $TARGET" >&2
    return 1
  fi
  # Stopped unit: read the unit text rather than systemd's ExecStart record
  # format.  `systemctl cat` prints the main unit then each drop-in, so the last
  # assignment is the effective one.
  exec_line="$(systemctl cat camilladsp.service 2>/dev/null | grep -E '^[[:space:]]*ExecStart=' | tail -n 1 || true)"
  exec_path="${exec_line#"${exec_line%%[![:space:]]*}"}"
  exec_path="${exec_path#ExecStart=}"
  exec_path="${exec_path%% *}"
  # systemd allows any combination of these command prefixes, in any order.
  while [[ -n "$exec_path" && "$exec_path" == [-@+!:]* ]]; do
    exec_path="${exec_path#?}"
  done
  exec_path="${exec_path%\"}"
  exec_path="${exec_path#\"}"
  if [[ -n "$exec_path" ]]; then
    resolved="$(readlink -f "$exec_path" 2>/dev/null || printf '%s' "$exec_path")"
    if [[ "$resolved" == "$target" ]]; then
      return 0
    fi
  fi
  echo "camilladsp.service starts ${exec_path:-an unknown binary}, not $TARGET" >&2
  return 1
}

if [[ "${1:-}" == "--preflight" ]]; then
  if engine_preflight; then exit 0; fi
  exit 1
fi

if [[ ! -f "$PATCH_FILE" ]]; then
  echo "ISO 226 patch not found: $PATCH_FILE" >&2
  exit 1
fi

# CI entry points: name the release this patch belongs to, and compile the
# asset for it.  Neither touches the running engine.
if [[ "${1:-}" == "--release-tag" ]]; then
  release_tag
  exit 0
fi
if [[ "${1:-}" == "--build-only" ]]; then
  out_dir="${2:?usage: $0 --build-only OUT_DIR}"
  BUILD_DIR="$(mktemp -d)"
  trap 'rm -rf "$BUILD_DIR"' EXIT
  compile_candidate
  mkdir -p "$out_dir"
  asset="$ASSET_NAME-$(machine_arch)"
  install -m 0755 "$CANDIDATE" "$out_dir/$asset"
  printf '%s  %s\n' "$(sha256_stream < "$out_dir/$asset")" "$asset" > "$out_dir/$asset.sha256"
  echo "Built $out_dir/$asset for $(release_tag)"
  exit 0
fi

# A direct invocation gets the same gate as the installer's, so no path can
# download or compile an engine this host could never replace.
engine_preflight || exit 3

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

if [[ "$BUILD_FROM_SOURCE" == 1 ]]; then
  compile_candidate
else
  fetch_candidate
fi
# Also proves a downloaded binary's shared libraries resolve on this system.
"$CANDIDATE" --version >/dev/null

config_dir="${CDSP_CONFIG_DIR:-$HOME/camilladsp/configs}"
shopt -s nullglob
configs=("$config_dir"/*.yml "$config_dir"/*.yaml)
if [[ ${#configs[@]} -eq 0 ]]; then
  echo "WARNING: no deployed YAML configs found in $config_dir; candidate config smoke-test skipped." >&2
fi
for config in ${configs[@]+"${configs[@]}"}; do
  "$CANDIDATE" --check "$config"
done

# Whether camilladsp.service came back up running $TARGET.
engine_running_target() {
  local pid
  sleep 3
  pid="$(systemctl show -p MainPID --value camilladsp.service || true)"
  systemctl is-active --quiet camilladsp.service \
    && [[ "$pid" =~ ^[1-9][0-9]*$ ]] \
    && [[ "$(sudo readlink -f "/proc/$pid/exe")" == "$TARGET" ]]
}

PREVIOUS="$BUILD_DIR/previous-camilladsp"
had_target=false
if [[ -f "$TARGET" ]]; then
  had_target=true
  cp -p "$TARGET" "$PREVIOUS"
fi
sudo install -m 0755 "$CANDIDATE" "$TARGET.new"
sudo mv "$TARGET.new" "$TARGET"
if ! { sudo systemctl restart camilladsp.service && engine_running_target; }; then
  echo "CamillaDSP did not start from the new engine; restoring the previous engine." >&2
  if [[ "$had_target" == true ]]; then
    sudo install -m 0755 "$PREVIOUS" "$TARGET"
  else
    sudo rm -f "$TARGET"
  fi
  sudo systemctl restart camilladsp.service || echo "camilladsp.service did not restart after the rollback" >&2
  exit 1
fi
# The engine that was here before this helper ever ran, kept once for
# --uninstall.
if [[ "$had_target" == true && ! -f "$BACKUP" ]]; then
  sudo install -m 0755 "$PREVIOUS" "$BACKUP"
fi
sudo install -d -m 0750 -o "$(id -un)" -g "$(id -gn)" "$(dirname "$RECEIPT")"
printf '{"engine":"Iso226","upstream_commit":"%s","installed_at":%s}\n' "$UPSTREAM_COMMIT" "$(date +%s)" > "$BUILD_DIR/iso226-engine.json"
sudo install -m 0644 "$BUILD_DIR/iso226-engine.json" "$RECEIPT"
echo "Installed ISO 226-enabled CamillaDSP at $TARGET"
