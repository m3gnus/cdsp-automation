# shellcheck shell=bash
# Sourced by build_camilladsp_iso226.sh and build_librespot_volume_sync.sh.
# The patched programs are compiled once by .github/workflows/prebuilt-binaries.yml
# and published as release assets, so no Pi needs a Rust toolchain.  Set
# CDSP_AUTOMATION_BUILD_FROM_SOURCE=1 in a checkout of the repository (with
# Rust 1.90+ installed) to compile one there instead.

RELEASES_URL="${CDSP_AUTOMATION_RELEASES_URL:-https://github.com/m3gnus/cdsp-automation/releases/download}"
# shellcheck disable=SC2034 # read by the builders
BUILD_FROM_SOURCE="${CDSP_AUTOMATION_BUILD_FROM_SOURCE:-0}"

sha256_stream() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    shasum -a 256 | awk '{print $1}'
  fi
}

machine_arch() {
  local arch
  arch="$(uname -m)"
  [[ "$arch" == arm64 ]] && arch=aarch64
  printf '%s\n' "$arch"
}

# "<prefix>-<12 hex>" from everything that decides what the binary contains.
# Each builder hard-codes the result as RELEASE_TAG, and a test keeps the two
# equal, so a changed patch cannot ship without a new release.
digest_tag() {
  local prefix="$1" digest
  shift
  digest="$(printf '%s\n' "$@" | sha256_stream)"
  printf '%s-%s\n' "$prefix" "${digest:0:12}"
}

# Download <asset>-<arch> of release <tag> to <file> and check it against its
# published checksum.  Says why on stderr and returns 1 on any failure.
fetch_release_asset() {
  local tag="$1" asset="$2" file="$3" what="$4" arch url expected actual
  arch="$(machine_arch)"
  url="$RELEASES_URL/$tag/$asset-$arch"
  echo "Downloading the prebuilt $what ($tag, $arch)..." >&2
  if ! curl -fsSL --retry 3 -o "$file" "$url" \
     || ! curl -fsSL --retry 3 -o "$file.sha256" "$url.sha256"; then
    echo "No prebuilt $what at $url." >&2
    echo "Either that release is not published yet, or $arch is not a built CPU" >&2
    echo "(64-bit Raspberry Pi OS is).  To compile it here instead, install Rust 1.90+" >&2
    echo "and rerun from a checkout with CDSP_AUTOMATION_BUILD_FROM_SOURCE=1." >&2
    return 1
  fi
  read -r expected _ < "$file.sha256" || expected=""
  actual="$(sha256_stream < "$file")" || return 1
  if [[ ! "$expected" =~ ^[0-9a-f]{64}$ || "$actual" != "$expected" ]]; then
    echo "The downloaded $what does not match its published checksum." >&2
    return 1
  fi
  chmod 0755 "$file"
}

# CI's build output: the binary and its checksum file, named for this CPU.
publish_asset() {
  local binary="$1" out_dir="$2" asset
  asset="$3-$(machine_arch)"
  mkdir -p "$out_dir"
  install -m 0755 "$binary" "$out_dir/$asset"
  printf '%s  %s\n' "$(sha256_stream < "$out_dir/$asset")" "$asset" > "$out_dir/$asset.sha256"
}
