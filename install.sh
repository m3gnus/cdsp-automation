#!/bin/bash
# cdsp-automation installer: the trigger, source switcher, remote, AirPlay /
# Spotify volume sync, ISO 226 engine and web control UI for CamillaDSP.
#
#   curl -fsSL https://raw.githubusercontent.com/m3gnus/cdsp-automation/main/install.sh | bash -s -- install
#
# Run `install.sh help` for the commands.
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "Run this installer as your normal user, not with sudo."
  exit 1
fi

BASE_DIR="${CDSP_AUTOMATION_BASE_DIR:-$HOME/camilladsp}"
SCRIPTS_DIR="$BASE_DIR/scripts"
CONFIGS_DIR="$BASE_DIR/configs"
VENV_DIR="$BASE_DIR/.venv"
ENV_FILE="$BASE_DIR/cdsp-automation.env"
REPO_URL="https://raw.githubusercontent.com/m3gnus/cdsp-automation/main"
# pycamilladsp is installed from this exact commit, never upstream HEAD, so a
# routine install or update cannot pull in an untested client.  This commit
# (package version 4.0.0) is proven against the CamillaDSP 4.1.3 engine.  To
# bump it: test the new full commit hash against the running engine (connect,
# mute/volume, reload, reconnect), then replace the hash here.
PYCAMILLADSP_REF="fdc0d163e02dd73206a493402b43c83502ad83d7"
PYCAMILLADSP_URL="https://github.com/HEnquist/pycamilladsp/archive/${PYCAMILLADSP_REF}.tar.gz"
# The checkout this script runs from, if it does; empty when it is piped into
# bash or runs as the copy in $BASE_DIR, and then every file is downloaded.
REPO_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ "$REPO_DIR" == "$(cd "$BASE_DIR" 2>/dev/null && pwd)" || ! -f "$REPO_DIR/scripts/web_ui.py" ]]; then
    REPO_DIR=""
  fi
fi
INSTALL_USER="$(/usr/bin/id -un)"
if [[ ! "$INSTALL_USER" =~ ^[a-zA-Z0-9._-]+$ ]]; then
  echo "Could not determine a safe install username"
  exit 1
fi
SYSTEMD_UNIT_DIR="${CDSP_AUTOMATION_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
SUDOERS_DIR="${CDSP_AUTOMATION_SUDOERS_DIR:-/etc/sudoers.d}"
UDEV_RULES_DIR="${CDSP_AUTOMATION_UDEV_RULES_DIR:-/etc/udev/rules.d}"
PULSE_IGNORE_RULE="89-cdsp-pulse-ignore-motu.rules"
SYSTEMCTL_BIN="${CDSP_AUTOMATION_SYSTEMCTL_BIN:-/usr/bin/systemctl}"
VISUDO_BIN="${CDSP_AUTOMATION_VISUDO_BIN:-/usr/sbin/visudo}"
# These land verbatim in a sudoers rule, where a space or comma would change
# which commands the rule authorizes.
for _tool in "$SYSTEMCTL_BIN" "$VISUDO_BIN"; do
  if [[ "$_tool" != /* || "$_tool" =~ [[:space:],\\] ]]; then
    echo "Configured system tool path cannot be used in a sudoers rule: $_tool"
    exit 1
  fi
done
unset _tool

SHAIRPORT_CONFIG="${CDSP_AUTOMATION_SHAIRPORT_CONFIG:-/etc/shairport-sync.conf}"
RASPOTIFY_DROPIN_DIR="${CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR:-/etc/systemd/system/raspotify.service.d}"
SPOTIFY_DROPIN_PATH="$RASPOTIFY_DROPIN_DIR/cdsp-volume-sync.conf"
# Fixed in scripts/settings.py too.
STATE_DIR="/var/lib/cdsp-automation"
SITE_CONFIG_DIR="/etc/cdsp-automation"
LIBEXEC_DIR="/usr/local/libexec"

CDSP_SERVICES=(
  cdsp-trigger
  cdsp-source-switcher
  cdsp-remote
  airplay-volume-bridge
  cdsp-control-ui
)
SCRIPT_FILES=(
  settings.py cdsp_common.py trigger.py source_switcher.py cdsp_remote.py
  audio_eq.py eq_headroom.py speaker_profiles.py speaker_config.py speaker_xo.py
  airplay_volume_bridge.py configure_shairport.py motu_volume.py source_volume.py
  remote_keymap.py diagnose.py web_ui.py
  build_camilladsp_iso226.sh build_librespot_volume_sync.sh prebuilt_release.sh
  # The control UI's page, served from beside web_ui.py.
  ui/index.html ui/app.css ui/app.js ui/icon.svg
)
# Exactly what `airplay_volume_bridge.py --notify...` imports.  Shairport and
# librespot run that callback as their own users, which may not be able to
# read the install user's home, so it gets its own root-owned copy.
CALLBACK_FILES=(airplay_volume_bridge.py settings.py cdsp_common.py)
BASE_PACKAGES=(python3-venv python3-yaml python3-websocket python3-evdev alsa-utils curl)

usage() {
  cat <<EOF
Usage: install.sh COMMAND [OPTIONS]

Commands:
  install      Install or reinstall everything, without questions.
                 --no-trigger       skip the amplifier trigger (GPIO relay)
                 --no-remote        skip the HID remote
                 --no-volume-sync   skip the AirPlay/Spotify volume bridge
                 --no-engine        skip the ISO 226 CamillaDSP engine
                 --no-ui            skip the web control UI
                 --remote-name NAME the remote's input device name
                 --ui-host HOST     the control UI's bind address (0.0.0.0)
  update       Update the scripts and restart what is installed.
  uninstall    Remove the services (asks first; --yes skips that).
               Your configs, settings and state stay.
  status       Show the services' status.
  diagnose     Run the health check.
  pair-remote  Pair a Bluetooth remote.
EOF
}

# --------------------------------------------------------------- settings

# Only what differs between sites.  Everything else has a default in the
# scripts (README "Settings" lists them), and an env file written by an
# earlier release keeps working unchanged.
default_env() {
  cat <<EOF
# cdsp-automation settings for this Pi, kept across updates.  Any other
# setting in README "Settings" can be added here.
CDSP_CONFIG_DIR=$CONFIGS_DIR
# GPIO pin driving the amplifier trigger relay.
POWER_GPIO=4
# The MOTU's control WebSocket.
MOTU_WS_URL=ws://169.254.51.193:1280
# The remote's input device name (README "Remote Control").
REMOTE_NAME=HID Remote01 Keyboard
EOF
}

ensure_env_file() {
  mkdir -p "$BASE_DIR" "$SCRIPTS_DIR" "$CONFIGS_DIR"
  if [[ ! -f "$ENV_FILE" ]]; then
    default_env > "$ENV_FILE"
    chmod 600 "$ENV_FILE"
  fi
}

set_env_value() {
  local key="$1"
  local value="$2"
  local tmp line replaced=false
  ensure_env_file
  tmp="$(mktemp)"
  # Rewritten rather than substituted in place: a value may contain any
  # character, so nothing has to be escaped out of a substitution delimiter,
  # and a duplicated key cannot survive to shadow the new value.
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == "${key}="* ]]; then
      if [[ "$replaced" == false ]]; then
        printf '%s=%s\n' "$key" "$value"
        replaced=true
      fi
      continue
    fi
    printf '%s\n' "$line"
  done < "$ENV_FILE" > "$tmp"
  if [[ "$replaced" == false ]]; then
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"
  rm -f "$tmp"
}

get_env_value() {
  local key="$1"
  # An absent key is empty, not a failure: under `set -o pipefail` grep's
  # non-zero status would otherwise abort the caller mid-assignment.
  grep "^${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- || true
}

# ---------------------------------------------------------------- summary

# Components that were skipped or failed during this command.
INSTALL_NOTES=()
reset_install_notes() { INSTALL_NOTES=(); }

note_skip() {
  INSTALL_NOTES+=("$1")
  echo "$1" >&2
}

print_install_summary() {
  echo ""
  echo "============================================="
  if [[ "${#INSTALL_NOTES[@]}" -eq 0 ]]; then
    echo "All requested components installed."
  else
    echo "Completed with ${#INSTALL_NOTES[@]} skipped or failed component(s):"
    printf '  - %s\n' "${INSTALL_NOTES[@]}"
  fi
  echo "============================================="
  INSTALL_NOTES=()
}

unit_installed() {
  # A host without systemctl answers "not installed" quietly.
  systemctl list-unit-files --no-legend "$1.service" 2>/dev/null | grep -q "^$1.service"
}

# ----------------------------------------------------------- dependencies

# Installs only the missing packages, so an update needs no apt run at all
# when nothing is missing.
apt_install() {
  local package missing=()
  for package in "$@"; do
    dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "ok installed" \
      || missing+=("$package")
  done
  [[ ${#missing[@]} -gt 0 ]] || return 0
  echo "Installing ${missing[*]}..."
  sudo apt-get update
  sudo apt-get install -y "${missing[@]}"
}

# The pinned pycamilladsp, into a venv that also sees the apt Python packages.
# --force-reinstall makes a venv installed from another ref actually move to
# the pin; --no-deps leaves its dependencies to apt.  The URL pip recorded is
# checked afterwards.  Returns non-zero with a message on failure; callers
# must stop before restarting any service.
install_python_deps() {
  if [[ ! -x "$VENV_DIR/bin/python3" ]]; then
    python3 -m venv --system-site-packages "$VENV_DIR"
  fi
  if ! "$VENV_DIR/bin/pip" install --quiet --force-reinstall --no-deps "$PYCAMILLADSP_URL"; then
    echo "ERROR: could not install pycamilladsp at commit $PYCAMILLADSP_REF." >&2
    return 1
  fi
  if ! "$VENV_DIR/bin/python3" - "$PYCAMILLADSP_URL" <<'PYEOF'
import json, sys
from importlib.metadata import distribution
info = json.loads(distribution("camilladsp").read_text("direct_url.json") or "{}")
sys.exit(0 if info.get("url") == sys.argv[1] else 1)
PYEOF
  then
    echo "ERROR: pycamilladsp did not end up at commit $PYCAMILLADSP_REF." >&2
    return 1
  fi
}

# A file of this repository: from the checkout this script runs from, else
# from GitHub.
fetch_file() {
  local path="$1" target="$2"
  if [[ -n "$REPO_DIR" ]]; then
    cp "$REPO_DIR/$path" "$target.tmp"
  elif ! curl -fsSL --retry 3 -o "$target.tmp" "$REPO_URL/$path"; then
    rm -f "$target.tmp"
    echo "Could not download $path" >&2
    return 1
  fi
  mv "$target.tmp" "$target"
}

download_scripts() {
  local file
  echo "Fetching scripts..."
  ensure_env_file
  mkdir -p "$SCRIPTS_DIR/ui"
  for file in "${SCRIPT_FILES[@]}"; do
    fetch_file "scripts/$file" "$SCRIPTS_DIR/$file"
  done
  chmod +x "$SCRIPTS_DIR"/*.py "$SCRIPTS_DIR"/*.sh
  # Kept beside the install, so `~/camilladsp/install.sh update` works.
  fetch_file install.sh "$BASE_DIR/install.sh"
  chmod +x "$BASE_DIR/install.sh"
  # Served by the control UI of earlier releases.
  rm -rf "$SCRIPTS_DIR/fonts"
}

ensure_audio_state_storage() {
  local dir
  for dir in "$STATE_DIR" "$STATE_DIR/speaker-audio" "$STATE_DIR/generated-configs" "$STATE_DIR/audio-eq-backups"; do
    if [[ ! -d "$dir" ]]; then
      sudo install -d -m 0750 -o "$INSTALL_USER" -g "$(id -g)" "$dir"
    fi
  done
  for dir in "$SITE_CONFIG_DIR/speaker-profiles" "$SITE_CONFIG_DIR/source-bases"; do
    [[ -d "$dir" ]] || sudo install -d -m 0755 "$dir"
  done
  # Earlier releases ran the control UI as root.  Locks it created must be
  # openable by the install user, who now runs everything.
  sudo find "$STATE_DIR" -type f -name '*.lock' ! -user "$INSTALL_USER" \
    -exec chown "$INSTALL_USER:$(id -g)" {} +
}

# Everything install and update need before any service is (re)started.
prepare_install() {
  local packages=("${BASE_PACKAGES[@]}")
  if [[ "${1:-}" == with-trigger ]]; then
    packages+=(python3-rpi-lgpio)
  fi
  apt_install "${packages[@]}"
  download_scripts
  ensure_audio_state_storage
  install_python_deps
}

# ------------------------------------------------------------ root access

# Every command a service runs as root, exactly; one line per component.
render_sudoers() {
  local s="$SYSTEMCTL_BIN" unit action ui=()
  for unit in camilladsp camillagui cdsp-source-switcher cdsp-trigger cdsp-remote lyrionmusicserver; do
    for action in start stop restart; do
      ui+=("$s $action $unit.service")
    done
  done
  ui+=("$s --no-block restart cdsp-control-ui.service")
  echo "# Installed by cdsp-automation's install.sh: exact commands only."
  echo "# HID remote: its power-button restarts and shutdown."
  sudoers_rule "$s restart camilladsp.service" "$s restart camillagui.service" \
    "$s restart cdsp-source-switcher.service" "$s --no-block restart cdsp-remote.service" \
    "$s poweroff"
  echo "# AirPlay/Spotify volume bridge: hands playback between the receivers."
  sudoers_rule "$s start shairport-sync.service" "$s stop shairport-sync.service" \
    "$s start raspotify.service" "$s stop raspotify.service"
  echo "# Web control UI: its service buttons and its own restart."
  sudoers_rule "${ui[@]}"
}

sudoers_rule() {
  local joined
  joined="$(printf '%s, ' "$@")"
  printf '%s ALL=(root) NOPASSWD: %s\n' "$INSTALL_USER" "${joined%, }"
}

install_sudoers() {
  local tmp
  if [[ ! -x "$SYSTEMCTL_BIN" || ! -x "$VISUDO_BIN" ]]; then
    echo "Required root-owned system tools are missing" >&2
    return 1
  fi
  tmp="$(mktemp)"
  render_sudoers > "$tmp"
  # Explicit checks: this also runs on the left of `||`, where set -e is off
  # and a rejected file would otherwise still be installed.
  sudo "$VISUDO_BIN" -cf "$tmp" || { rm -f "$tmp"; return 1; }
  sudo install -m 0440 "$tmp" "$SUDOERS_DIR/cdsp-automation"
  rm -f "$tmp"
  # Earlier releases split the rules over two files.
  sudo rm -f "$SUDOERS_DIR/cdsp-automation-receivers"
}

# ------------------------------------------------------------- components

create_unit() {
  local name="$1"
  local script="$2"
  local sysname="$3"
  local script_args="${4:-}"
  local unit_file unit_extra="" service_extra=""
  unit_file="$(mktemp "${TMPDIR:-/tmp}/${sysname}.service.XXXXXX")"
  case "$sysname" in
    cdsp-source-switcher)
      # PartOf propagates only explicit stop/restart jobs on camilladsp.service
      # (an operator's or the control UI's), never its own Restart= cycles, so
      # it cannot loop.  The switcher then mutes and re-applies the config.
      unit_extra="PartOf=camilladsp.service"
      service_extra=$'RuntimeDirectory=cdsp-source-switcher\nRuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes'
      ;;
    airplay-volume-bridge)
      unit_extra="Before=shairport-sync.service raspotify.service"
      service_extra=$'RuntimeDirectory=airplay-volume-bridge\nRuntimeDirectoryMode=0755'
      # The bridge chowns its receiver socket to the audio group and writes to
      # librespot's group-owned command socket.  Service-scoped, and
      # effective without a re-login.
      if getent group audio >/dev/null; then
        service_extra+=$'\nSupplementaryGroups=audio'
      else
        echo "WARNING: group 'audio' does not exist on this system." >&2
        echo "         The AirPlay bridge cannot restrict its socket to it, and the" >&2
        echo "         Spotify drop-in would name a missing group." >&2
      fi
      ;;
    cdsp-control-ui)
      # The UI used to run as root, so an INSTALLATION_UI_PORT below 1024
      # must keep binding now that it runs as the install user.
      service_extra="AmbientCapabilities=CAP_NET_BIND_SERVICE"
      # For the logs view (journalctl -u).
      if getent group systemd-journal >/dev/null; then
        service_extra+=$'\nSupplementaryGroups=systemd-journal'
      fi
      ;;
  esac

  cat > "$unit_file" <<EOL
[Unit]
Description=CamillaDSP $name
Wants=network-online.target camilladsp.service
After=network-online.target camilladsp.service
$unit_extra

[Service]
User=$INSTALL_USER
$service_extra
Type=simple
WorkingDirectory=$BASE_DIR
EnvironmentFile=-$ENV_FILE
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/python3 -u $SCRIPTS_DIR/$script $script_args
Restart=always
RestartSec=2
StandardOutput=journal
StandardError=journal
SyslogIdentifier=$sysname

[Install]
WantedBy=multi-user.target
EOL
  sudo install -m 0644 "$unit_file" "${SYSTEMD_UNIT_DIR}/${sysname}.service"
  rm -f "$unit_file"
  sudo systemctl daemon-reload
  sudo systemctl reenable "${sysname}.service"
  sudo systemctl restart "${sysname}.service"
}

install_trigger() {
  create_unit "Trigger Control" trigger.py cdsp-trigger
  echo "Trigger Control installed."
}

# The MOTU Clock Sync service of earlier releases.  The source switcher is now
# the MOTU's only client, and a second one would keep dropping its connection.
remove_motu_sync() {
  if [[ -f "$SYSTEMD_UNIT_DIR/cdsp-motu-sync.service" || -f /etc/systemd/system/cdsp-motu-sync.service ]]; then
    echo "Removing the retired MOTU Clock Sync service..."
    sudo systemctl stop cdsp-motu-sync.service || true
    sudo systemctl disable cdsp-motu-sync.service || true
    remove_unit_file cdsp-motu-sync.service
    sudo systemctl daemon-reload
  fi
  rm -f "$SCRIPTS_DIR/clock_sync.py" "$SCRIPTS_DIR/motu_access.py"
}

install_source_switcher() {
  mkdir -p "$CONFIGS_DIR"
  remove_motu_sync
  install_pulse_ignore_motu
  create_unit "Source Switcher" source_switcher.py cdsp-source-switcher
  echo "Source Switcher installed.  It needs toslink.yml, streamer.yml and"
  echo "gadget.yml in $CONFIGS_DIR."
}

# CamillaDSP must own the MOTU exclusively. A desktop PulseAudio grabs any new
# sound card it sees and, when it holds the MOTU's playback device, CamillaDSP
# cannot open it or stalls. Tag the MOTU (USB 07fd:000c) so PulseAudio leaves
# it alone. Takes effect the next time the card appears (boot or replug); the
# rule is only rewritten when it changed, and udev is not retriggered, so an
# update never disturbs a playing card.
install_pulse_ignore_motu() {
  local tmp target="$UDEV_RULES_DIR/$PULSE_IGNORE_RULE"
  tmp="$(mktemp)"
  cat > "$tmp" <<'RULE'
# cdsp-automation: keep PulseAudio off the MOTU so CamillaDSP owns it.
SUBSYSTEM=="sound", ATTRS{idVendor}=="07fd", ATTRS{idProduct}=="000c", ENV{PULSE_IGNORE}="1"
RULE
  if [[ -f "$target" ]] && cmp -s "$tmp" "$target"; then
    rm -f "$tmp"
    return 0
  fi
  sudo mkdir -p "$UDEV_RULES_DIR"
  sudo install -m 0644 "$tmp" "$target"
  rm -f "$tmp"
  if command -v udevadm >/dev/null 2>&1; then
    sudo udevadm control --reload-rules 2>/dev/null || true
  fi
  echo "PulseAudio will ignore the MOTU from its next connection (udev rule $PULSE_IGNORE_RULE)."
}

install_remote() {
  if getent group input >/dev/null; then
    sudo usermod -aG input "$INSTALL_USER"
  fi
  create_unit "Remote Control" cdsp_remote.py cdsp-remote
  local name
  name="$(get_env_value REMOTE_NAME)"
  echo "Remote Control installed for '${name:-HID Remote01 Keyboard}'."
  echo "If it is not found, set REMOTE_NAME in $ENV_FILE (README \"Remote Control\")."
}

restore_shairport_config() {
  local shairport_config="$1"
  if ! sudo /usr/bin/python3 "$SCRIPTS_DIR/configure_shairport.py" --remove "$shairport_config"; then
    echo "Automatic restore failed; ${shairport_config}.pre-airplay-volume-bridge holds the pre-install file." >&2
  fi
}

# Also re-run on update, which is what rewrites a managed block written under
# this tool's earlier marker names.
configure_shairport_bridge() {
  local shairport_config="$SHAIRPORT_CONFIG"
  if [[ ! -f "$shairport_config" ]]; then
    echo "Shairport Sync config not found at $shairport_config; script installed, config unchanged."
    return 0
  fi
  sudo /usr/bin/python3 "$SCRIPTS_DIR/configure_shairport.py" "$shairport_config" "/usr/bin/python3 $LIBEXEC_DIR/airplay_volume_bridge.py --notify" || return 1
  # The reason is printed first and unconditionally: under set -e a bare
  # --remove could otherwise take the installer down before it was ever said.
  if command -v shairport-sync >/dev/null && ! sudo timeout 10 shairport-sync --displayConfig >/dev/null; then
    echo "Shairport rejected the managed configuration; restoring its previous volume settings." >&2
    restore_shairport_config "$shairport_config"
    return 1
  fi
  if ! sudo systemctl restart shairport-sync.service; then
    echo "Shairport restart failed; restoring its previous volume settings." >&2
    restore_shairport_config "$shairport_config"
    sudo systemctl restart shairport-sync.service || true
    return 1
  fi
  echo "Shairport Sync now sends unity audio and controls the CamillaDSP master fader."
}

install_volume_callback() {
  local file
  sudo install -d -m 0755 "$LIBEXEC_DIR"
  for file in "${CALLBACK_FILES[@]}"; do
    sudo install -m 0644 "$SCRIPTS_DIR/$file" "$LIBEXEC_DIR/$file"
  done
  sudo chmod 0755 "$LIBEXEC_DIR/airplay_volume_bridge.py"
  # Copied there by earlier releases; the callback never imports them.
  sudo rm -f "$LIBEXEC_DIR/speaker_profiles.py" "$LIBEXEC_DIR/audio_eq.py" "$LIBEXEC_DIR/eq_headroom.py"
}

install_airplay_volume_bridge() {
  install_volume_callback
  create_unit "AirPlay Volume Bridge" airplay_volume_bridge.py airplay-volume-bridge --daemon || return 1
  configure_shairport_bridge
}

install_spotify_volume_sync() {
  if ! unit_installed raspotify; then
    note_skip "Spotify volume sync: SKIPPED (raspotify is not installed; install it, then run install.sh install again)"
    return 0
  fi
  SPOTIFY_ALSA_DEVICE="$(get_env_value SPOTIFY_ALSA_DEVICE)" \
    "$SCRIPTS_DIR/build_librespot_volume_sync.sh"
}

install_control_ui() {
  local host port
  create_unit "Control UI" web_ui.py cdsp-control-ui
  host="$(get_env_value INSTALLATION_UI_HOST)"
  port="$(get_env_value INSTALLATION_UI_PORT)"
  host="${host:-0.0.0.0}"
  port="${port:-8088}"
  echo "Control UI installed on ${host}:${port}."
  if [[ "$host" == "127.0.0.1" || "$host" == "localhost" ]]; then
    echo "Reach it with: ssh -N -L ${port}:127.0.0.1:${port} ${INSTALL_USER}@<pi>"
  elif [[ -z "$(get_env_value INSTALLATION_UI_TOKEN)" ]]; then
    echo "NOTE: anyone on this network can use it.  Set INSTALLATION_UI_TOKEN in"
    echo "      $ENV_FILE, or reinstall with --ui-host 127.0.0.1 (README \"Web Control UI\")."
  fi
}

install_iso226_engine() {
  local status=0 config_dir
  local -a builder_env=()
  # The smoke-test must load the configs this site actually deploys.  Unset
  # leaves the builder's own default in force rather than overriding it empty.
  config_dir="$(get_env_value CDSP_CONFIG_DIR)"
  if [[ -n "$config_dir" ]]; then
    builder_env=("CDSP_CONFIG_DIR=$config_dir")
  fi
  echo "Installing the pinned CamillaDSP 4.1.3 ISO 226 engine..."
  # The builder preflights the running engine before it downloads anything,
  # and reserves status 3 for "this engine cannot be replaced here" so a skip
  # is never confused with a broken install.
  env ${builder_env[@]+"${builder_env[@]}"} "$SCRIPTS_DIR/build_camilladsp_iso226.sh" || status=$?
  if [[ "$status" -eq 3 ]]; then
    echo "The ISO 226 engine replaces /usr/local/bin/camilladsp; see the README prerequisite." >&2
    return 3
  fi
  if [[ "$status" -ne 0 ]]; then
    return "$status"
  fi
  if unit_installed cdsp-source-switcher; then
    sudo systemctl restart cdsp-source-switcher.service
  fi
  echo "ISO 226 engine installed and active."
}

# A component that cannot be installed here must not cost the rest.
install_iso226_engine_optional() {
  local status=0
  install_iso226_engine || status=$?
  case "$status" in
    0) ;;
    3) note_skip "ISO 226 loudness engine: SKIPPED (CamillaDSP does not run from /usr/local/bin/camilladsp)" ;;
    *) note_skip "ISO 226 loudness engine: FAILED (see the output above)" ;;
  esac
}

# The profile volume cap is enforced through the config's own native
# devices.volume_limit, so an operator-owned config without one is refused
# instead of silently left unprotected.  Name the files that need a line added
# here, rather than letting a speaker go silent at its next transition.
audit_operator_volume_limits() {
  local profile_dir config_dir output
  profile_dir="$SITE_CONFIG_DIR/speaker-profiles"
  config_dir="$(get_env_value CDSP_CONFIG_DIR)"
  : "${config_dir:=$CONFIGS_DIR}"
  [[ -x "$VENV_DIR/bin/python3" ]] || return 0
  [[ -d "$config_dir" ]] || return 0
  if output="$("$VENV_DIR/bin/python3" "$SCRIPTS_DIR/speaker_config.py" \
      --profile-dir "$profile_dir" --config-dir "$config_dir" 2>&1)"; then
    return 0
  fi
  [[ -n "$output" ]] || return 0
  printf '%s\n' "$output" >&2
  note_skip "Operator configs need a devices.volume_limit (listed above)"
}

# ---------------------------------------------------------------- commands

cmd_install() {
  local trigger=1 remote=1 volume_sync=1 engine=1 control_ui=1 remote_name="" ui_host=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --no-trigger) trigger=0 ;;
      --no-remote) remote=0 ;;
      --no-volume-sync) volume_sync=0 ;;
      --no-engine) engine=0 ;;
      --no-ui) control_ui=0 ;;
      --remote-name|--ui-host)
        if [[ $# -lt 2 || -z "$2" || "$2" == *$'\n'* ]]; then
          echo "$1 needs a value" >&2
          return 2
        fi
        if [[ "$1" == --remote-name ]]; then remote_name="$2"; else ui_host="$2"; fi
        shift
        ;;
      *) echo "Unknown install option: $1" >&2; usage >&2; return 2 ;;
    esac
    shift
  done
  if [[ -n "$ui_host" && ! "$ui_host" =~ ^[A-Za-z0-9.:-]+$ ]]; then
    echo "--ui-host takes an address such as 127.0.0.1 or 0.0.0.0" >&2
    return 2
  fi

  reset_install_notes
  if [[ "$trigger" == 1 ]]; then prepare_install with-trigger; else prepare_install; fi
  [[ -z "$remote_name" ]] || set_env_value REMOTE_NAME "$remote_name"
  [[ -z "$ui_host" ]] || set_env_value INSTALLATION_UI_HOST "$ui_host"
  # Before any unit starts, so no service comes up without its authorization.
  install_sudoers
  # The switcher always: it alone applies tone, EQ and speaker changes and
  # publishes the volume ceiling the remote, the bridge and the UI obey.
  install_source_switcher
  [[ "$trigger" == 0 ]] || install_trigger
  [[ "$remote" == 0 ]] || install_remote
  if [[ "$volume_sync" == 1 ]]; then
    install_airplay_volume_bridge || note_skip "AirPlay volume bridge: FAILED (Shairport settings were restored)"
    install_spotify_volume_sync || note_skip "Spotify volume sync: FAILED (see the output above)"
  fi
  # --no-ui skips a new UI, but one already here is still moved off the old
  # root unit onto the unprivileged one.
  if [[ "$control_ui" == 1 ]] || unit_installed cdsp-control-ui; then
    install_control_ui
  fi
  # Last, so a download that dies on a network hiccup costs nothing else.
  [[ "$engine" == 0 ]] || install_iso226_engine_optional
  print_install_summary
}

# Reinstalls what is installed, restarting each service once.  A second
# blanket restart pass once made the switcher read its own validation mute
# as the listener's setting and leave the output muted: do not add one.
refresh_installed_units() {
  # Before the switcher restarts, so it is the MOTU's only client from its
  # first connection.
  remove_motu_sync
  install_sudoers
  if unit_installed cdsp-trigger; then
    create_unit "Trigger Control" trigger.py cdsp-trigger
  fi
  if unit_installed cdsp-source-switcher; then
    install_pulse_ignore_motu
    create_unit "Source Switcher" source_switcher.py cdsp-source-switcher
  fi
  if unit_installed airplay-volume-bridge; then
    install_volume_callback
    create_unit "AirPlay Volume Bridge" airplay_volume_bridge.py airplay-volume-bridge --daemon
    configure_shairport_bridge || note_skip "AirPlay Shairport configuration: FAILED (previous settings were restored)"
  fi
  if unit_installed cdsp-remote; then
    create_unit "Remote Control" cdsp_remote.py cdsp-remote
  fi
  if [[ -f "$SPOTIFY_DROPIN_PATH" ]]; then
    install_spotify_volume_sync || note_skip "Spotify volume sync: FAILED (see the output above)"
  fi
  if unit_installed cdsp-control-ui; then
    install_control_ui
  fi
}

cmd_update() {
  local packages=("${BASE_PACKAGES[@]}")
  reset_install_notes
  echo "Updating scripts and pycamilladsp..."
  unit_installed cdsp-trigger && packages+=(python3-rpi-lgpio)
  apt_install "${packages[@]}"
  download_scripts
  ensure_audio_state_storage
  if ! install_python_deps; then
    echo "Update aborted before any service was restarted." >&2
    return 1
  fi
  # Never the engine: that would replace the running CamillaDSP binary and
  # restart it, which a routine update must not do.
  if [[ -f "$STATE_DIR/iso226-engine.json" ]]; then
    echo "The ISO 226 engine was left running untouched; \`install.sh install\` reinstalls it."
  fi
  audit_operator_volume_limits
  refresh_installed_units
  echo "Update complete. Your settings remain in $ENV_FILE."
  print_install_summary
}

# Both the configured directory and the default one: an operator may have
# installed under one and be uninstalling under another.
remove_unit_file() {
  sudo rm -f "$SYSTEMD_UNIT_DIR/$1" "/etc/systemd/system/$1"
}

uninstall_all() {
  echo "Uninstalling..."
  local service file
  for service in "${CDSP_SERVICES[@]}"; do
    sudo systemctl stop "${service}.service" 2>/dev/null || true
    sudo systemctl disable "${service}.service" 2>/dev/null || true
    remove_unit_file "${service}.service"
  done
  remove_motu_sync
  sudo rm -f "$SUDOERS_DIR/cdsp-automation" "$SUDOERS_DIR/cdsp-automation-receivers"
  sudo rm -f "$UDEV_RULES_DIR/$PULSE_IGNORE_RULE"
  if [[ -x "$SCRIPTS_DIR/build_camilladsp_iso226.sh" ]]; then
    "$SCRIPTS_DIR/build_camilladsp_iso226.sh" --uninstall || true
  fi
  if [[ -x "$SCRIPTS_DIR/build_librespot_volume_sync.sh" ]]; then
    "$SCRIPTS_DIR/build_librespot_volume_sync.sh" --uninstall || true
  fi
  if [[ -f "$SHAIRPORT_CONFIG" && -f "$SCRIPTS_DIR/configure_shairport.py" ]]; then
    sudo /usr/bin/python3 "$SCRIPTS_DIR/configure_shairport.py" --remove "$SHAIRPORT_CONFIG" || true
    sudo systemctl restart shairport-sync.service || true
  fi
  for file in "${CALLBACK_FILES[@]}" speaker_profiles.py audio_eq.py eq_headroom.py; do
    sudo rm -f "$LIBEXEC_DIR/$file"
  done
  sudo systemctl daemon-reload
  echo "Uninstalled.  Your configs and settings in $BASE_DIR and the state in"
  echo "$STATE_DIR were left in place."
}

# Defaults to No, and survives EOF: a bare read returning non-zero would
# otherwise abort the whole installer under set -e.
confirm_action() {
  local answer=""
  read -r -p "$1 [y/N]: " answer || answer=""
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

cmd_uninstall() {
  if [[ "${1:-}" == --yes ]] || confirm_action "Remove the cdsp-automation services, units and sudoers rules?"; then
    uninstall_all
  else
    echo "Cancelled (pass --yes to skip the question)."
  fi
}

show_status() {
  local service
  for service in "${CDSP_SERVICES[@]}"; do
    systemctl status "${service}.service" --no-pager || true
  done
}

run_diagnose() {
  if [[ ! -x "$VENV_DIR/bin/python3" || ! -f "$SCRIPTS_DIR/diagnose.py" ]]; then
    echo "The health check needs an installed system: run install.sh install first."
    return 1
  fi
  "$VENV_DIR/bin/python3" "$SCRIPTS_DIR/diagnose.py"
}

pair_bluetooth_remote() {
  command -v bluetoothctl >/dev/null || apt_install bluez
  echo "Scanning for Bluetooth devices for 10 seconds..."
  bluetoothctl power on
  bluetoothctl scan on &
  local scan_pid=$!
  sleep 10
  bluetoothctl scan off
  wait "$scan_pid" 2>/dev/null || true

  local devices i num mac
  mapfile -t devices < <(bluetoothctl devices | awk '{print $2 " " substr($0, index($0,$3))}')
  if [[ ${#devices[@]} -eq 0 ]]; then
    echo "No Bluetooth devices found."
    return 1
  fi
  for i in "${!devices[@]}"; do
    echo "$((i+1))) ${devices[i]}"
  done
  read -r -p "Number of your remote: " num || num=""
  if ! [[ "$num" =~ ^[0-9]+$ ]] || (( num < 1 || num > ${#devices[@]} )); then
    echo "Invalid selection. Pairing aborted."
    return 1
  fi
  mac="${devices[num-1]%% *}"
  bluetoothctl pair "$mac"
  bluetoothctl connect "$mac"
  bluetoothctl trust "$mac"
  echo "Paired ${devices[num-1]}.  Set REMOTE_NAME in $ENV_FILE to its input device"
  echo "name if it differs, then: sudo systemctl restart cdsp-remote"
}

main() {
  local command="${1:-}"
  [[ $# -eq 0 ]] || shift
  case "$command" in
    install) cmd_install "$@" ;;
    update) cmd_update ;;
    uninstall) cmd_uninstall "$@" ;;
    status) show_status ;;
    diagnose) run_diagnose ;;
    pair-remote) pair_bluetooth_remote ;;
    help|-h|--help) usage ;;
    # No command changes nothing: a script fetched and run bare, or fed the
    # old menu's numbers on stdin, must not start modifying the system.
    "") usage >&2; return 2 ;;
    *) echo "Unknown command: $command" >&2; usage >&2; return 2 ;;
  esac
}

# Sourced by the tests; runs when executed, and when piped into bash (where
# BASH_SOURCE is empty).
if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
