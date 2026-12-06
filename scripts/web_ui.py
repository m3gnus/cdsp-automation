#!/usr/bin/env python3
"""Small local web UI for the installation controller services."""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import yaml

import cdsp_common
import motu_volume
import source_volume
import speaker_config
from cdsp_common import (
    atomic_write_json,
    iso226_capability,
    read_env_file,
    read_json_dict,
    read_source_override,
)
from settings import (
    AIRPLAY_VOLUME_STATUS_PATH,
    AUDIO_CONTROL_LOCK_PATH,
    AUDIO_EQ_BACKUP_DIR,
    AUDIO_EQ_PATH,
    AUDIO_EQ_STATUS_PATH,
    CAMILLA_BINARY,
    CDSP_HOST,
    CDSP_PORT,
    CONFIG_DIR,
    ENV_FILE,
    ISO226_CAPABILITY_PATH,
    SOURCE_BASE_DIR,
    SOURCE_OVERRIDE_PATH,
    SPEAKER_AUDIO_DIR,
    SPEAKER_GENERATED_DIR,
    SPEAKER_PROFILE_DIR,
    SPEAKER_SELECTION_PATH,
    SPEAKER_STATUS_PATH,
)
from audio_eq import (
    audio_state_lock,
    default_audio_state,
    normalize_audio_state,
    read_audio_state,
)
from speaker_config import (
    compile_profile_config,
    identify_managed_config,
    load_profile,
    load_yaml_mapping,
    profile_catalog,
    require_config_volume_limit,
)
from speaker_profiles import (
    BUILTIN_SPEAKERS,
    DEFAULT_SPEAKER_ID,
    audio_control_lock,
    operator_configs_for_speaker,
    read_profile_audio_state,
    read_speaker_selection,
    resolve_profile_audio_path,
    speaker_selection_lock,
    update_speaker_selection,
    volume_ceiling,
)


# The historical bind address.  Kept as the fallback so an existing install
# that has never heard of INSTALLATION_UI_HOST does not silently lose its UI
# on upgrade; operators who want loopback-only set the env value to 127.0.0.1
# (reachable over an SSH tunnel) and restart cdsp-control-ui.service.
DEFAULT_UI_HOST = "0.0.0.0"
DEFAULT_UI_PORT = 8088
# Every state-changing request body is read only after Content-Length has been
# checked against this, so a hostile or malformed request cannot make the
# handler buffer an arbitrary amount of memory.  The largest legitimate body is
# an EQ state document, which is a few kilobytes.
MAX_REQUEST_BODY_BYTES = 262_144
# A client that opens a socket and then stalls must not hold a handler thread
# forever; socketserver applies this to the connection in setup().
REQUEST_TIMEOUT_SECONDS = 20.0


def ui_bind_host() -> str:
    """The configured bind address, falling back to the historical 0.0.0.0."""
    return os.environ.get("INSTALLATION_UI_HOST", "").strip() or DEFAULT_UI_HOST


def ui_bind_port() -> int:
    raw = os.environ.get("INSTALLATION_UI_PORT", "").strip()
    if not raw:
        return DEFAULT_UI_PORT
    return int(raw)


def configured_ui_token() -> str:
    """The optional shared secret.  Empty means "behave exactly as before"."""
    return os.environ.get("INSTALLATION_UI_TOKEN", "").strip()


# One DNS label: letters, digits and inner hyphens, at most 63 characters.
DNS_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def parse_allowed_host(entry: str) -> str | None:
    """An INSTALLATION_UI_ALLOWED_HOSTS entry as a lower-case exact DNS name.

    None for anything that is not a plain name: a URL, a port, a wildcard, an
    IP literal (those are accepted anyway) or a malformed label.
    """
    name = (entry or "").strip().lower()
    if name.endswith("."):
        name = name[:-1]
    if not name or len(name) > 253:
        return None
    if not all(DNS_LABEL_PATTERN.match(label) for label in name.split(".")):
        return None
    try:
        ipaddress.ip_address(name)
        return None
    except ValueError:
        return name


def configured_allowed_hosts() -> tuple[set[str], list[str]]:
    """Extra names the UI answers to, and the entries that were rejected.

    INSTALLATION_UI_ALLOWED_HOSTS is a comma-separated list of exact DNS names
    (a router name such as preamp.lan, a Tailscale MagicDNS name).  Nothing is
    inferred from DNS: only names the operator listed are trusted.
    """
    allowed: set[str] = set()
    rejected: list[str] = []
    for entry in os.environ.get("INSTALLATION_UI_ALLOWED_HOSTS", "").split(","):
        if not entry.strip():
            continue
        name = parse_allowed_host(entry)
        if name is None:
            rejected.append(entry.strip())
        else:
            allowed.add(name)
    return allowed, rejected


CDSP_ENV = ENV_FILE
CDSP_CONFIG_DIR = CONFIG_DIR
UI_SERVICE = "cdsp-control-ui.service"
# The UI runs as the install user.  Starting and stopping services goes
# through sudo with these exact paths, which the installer's sudoers rules name.
SUDO_BIN = "/usr/bin/sudo"
SYSTEMCTL_BIN = "/usr/bin/systemctl"
# The page's static files, installed in ui/ next to this script.  A fixed
# map of URL path to file and type, so a request can never name any other
# file.  Read on every request: an upgrade needs no restart to show.
UI_DIR = Path(__file__).resolve().parent / "ui"
UI_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
# How long a MOTU volume change waits for the source switcher to apply it
# (normally within one of its ~1.2 s passes) before answering 202.
MOTU_VOLUME_REPLY_SECONDS = 3.0
BACKUP_KEEP = 15
DEFAULT_REMOTE_NAME = "HID Remote01 Keyboard"
CAMILLA_HOST = CDSP_HOST
CAMILLA_PORT = CDSP_PORT
SHAIRPORT_CONFIG_PATH = Path("/etc/shairport-sync.conf")
SPOTIFY_VOLUME_DROPIN_PATH = Path(
    "/etc/systemd/system/raspotify.service.d/cdsp-volume-sync.conf"
)
# Name shown in the page title and header (sent in /api/status).
SITE_NAME = os.environ.get("SITE_NAME", "CamillaDSP")
VOLUME_MIN_DB = -80.0
# There is deliberately no VOLUME_MAX_DB here. The UI has no ceiling of its
# own: it honours whichever ceiling the switcher verified into service, and
# falls back to the most restrictive one when that answer is unavailable.

SOURCE_CHOICES = {
    "streamer": "Streamer",
    "gadget": "USB Gadget",
    "toslink": "TOSLINK",
    "analog": "Analog",
}

# Only the engine, the switcher and this UI count towards the header's health
# dot; everything else is optional on a given installation.
SERVICE_CATALOG: dict[str, dict[str, Any]] = {
    UI_SERVICE: {
        "label": "Control UI",
        "group": "Control",
        "required": True,
        "controls": ["restart"],
    },
    "camilladsp.service": {
        "label": "CamillaDSP",
        "group": "Audio",
        "required": True,
        "controls": ["start", "restart", "stop"],
    },
    "camillagui.service": {
        "label": "CamillaDSP GUI",
        "group": "Audio",
        "required": False,
        "controls": ["start", "restart", "stop"],
    },
    "cdsp-source-switcher.service": {
        "label": "Source switcher",
        "group": "Automation",
        "required": True,
        "controls": ["start", "restart", "stop"],
    },
    "cdsp-trigger.service": {
        "label": "Amp trigger",
        "group": "Automation",
        "required": False,
        "controls": ["start", "restart", "stop"],
    },
    "cdsp-remote.service": {
        "label": "HID remote",
        "group": "Automation",
        "required": False,
        "controls": ["start", "restart", "stop"],
    },
    "lyrionmusicserver.service": {
        "label": "Lyrion server",
        "group": "Playback",
        "required": False,
        "controls": ["start", "restart", "stop"],
    },
    # Receivers are optional and site-specific: status and logs only, so the
    # diagnostics view never widens what the UI may do to them.
    "shairport-sync.service": {
        "label": "AirPlay receiver",
        "group": "Playback",
        "required": False,
        "controls": [],
    },
    "raspotify.service": {
        "label": "Spotify receiver",
        "group": "Playback",
        "required": False,
        "controls": [],
    },
    "squeezelite-main.service": {
        "label": "Main six-channel player",
        "group": "Playback",
        "required": False,
        "controls": [],
    },
}


def run_result(
    command: list[str], timeout: float = 5.0
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(command, 124, str(exc))
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, str(exc))


def run(command: list[str], timeout: float = 5.0) -> str:
    return run_result(command, timeout).stdout.strip()


def run_checked(command: list[str], timeout: float = 10.0) -> str:
    result = run_result(command, timeout)
    output = result.stdout.strip()
    if result.returncode != 0:
        raise RuntimeError(output or f"{command[0]} exited with {result.returncode}")
    return output


def parse_env(path: Path) -> dict[str, str]:
    try:
        return read_env_file(path)
    except OSError:
        return {}


SHOW_PROPERTIES = (
    "Id",
    "Names",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "Description",
)


def systemctl_show(service: str) -> dict[str, str]:
    """Read one unit.  Independent of the batch, so it is a true fallback."""
    output = run(
        [
            "systemctl",
            "show",
            service,
            "--no-page",
            "--property=LoadState,ActiveState,SubState,UnitFileState,Description",
        ],
        timeout=4,
    )
    props: dict[str, str] = {}
    for line in output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key] = value
    return props


def parse_systemctl_show(output: str) -> list[dict[str, str]]:
    """Split `systemctl show`'s blank-line-separated stanzas into records.

    Property order inside a stanza is irrelevant, and `--all` keeps empty
    properties present so a suppressed one cannot merge two units.
    """
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        key, separator, value = line.partition("=")
        if not separator or not key.isidentifier():
            continue
        current[key] = value
    if current:
        records.append(current)
    return records


def systemctl_show_many(units: list[str]) -> dict[str, dict[str, str]]:
    """One subprocess for the whole catalog, keyed by Id and by every alias."""
    if not units:
        return {}
    output = run(
        [
            "systemctl",
            "show",
            *units,
            "--all",
            "--no-page",
            f"--property={','.join(SHOW_PROPERTIES)}",
        ],
        timeout=6,
    )
    by_name: dict[str, dict[str, str]] = {}
    ambiguous: set[str] = set()
    for record in parse_systemctl_show(output):
        # `Id` is only the primary name; a requested alias appears in `Names`.
        names = {record.get("Id", ""), *record.get("Names", "").split()}
        names.discard("")
        for name in names:
            if name in by_name and by_name[name] is not record:
                ambiguous.add(name)
            by_name[name] = record
    return {
        unit: by_name[unit]
        for unit in units
        if unit in by_name and unit not in ambiguous
    }


def service_is_active(unit: str) -> bool:
    return run(["systemctl", "is-active", unit], timeout=3) == "active"


def service_status() -> dict[str, dict[str, Any]]:
    payload: dict[str, dict[str, Any]] = {}
    batched = systemctl_show_many(list(SERVICE_CATALOG))
    for name, meta in SERVICE_CATALOG.items():
        # Per unit, not per poll: one alias or duplicate costs one subprocess
        # instead of discarding the other eight units' results.
        props = batched.get(name) or systemctl_show(name)
        active = (
            props.get("ActiveState")
            or run(["systemctl", "is-active", name], timeout=3)
            or "unknown"
        )
        load = props.get("LoadState") or "unknown"
        entry: dict[str, Any] = {
            "name": name,
            "label": meta["label"],
            "group": meta["group"],
            "required": meta["required"],
            "controls": meta["controls"],
            "active": active,
            "sub": props.get("SubState", ""),
            "load": load,
            "enabled": props.get("UnitFileState", ""),
            "description": props.get("Description", ""),
        }
        payload[name] = entry
    return payload


def _finite_volume(value: Any) -> float:
    numeric = float(value)
    if isinstance(value, bool) or not math.isfinite(numeric):
        raise ValueError("volume must be a finite number")
    return numeric


def current_volume_max() -> float:
    """Ceiling of the profile the switcher last verified into service."""
    return volume_ceiling(SPEAKER_STATUS_PATH)


def clamp_volume(value: Any) -> float:
    maximum = current_volume_max()
    # A ceiling stricter than the usual floor still wins, so the floor follows
    # it down instead of clamping the refused volume back up.
    minimum = min(VOLUME_MIN_DB, maximum)
    return max(minimum, min(maximum, _finite_volume(value)))


@contextmanager
def camilla_client() -> Iterator[Any]:
    """Yield a connected CamillaClient and always disconnect afterwards."""
    from camilladsp import CamillaClient

    client = CamillaClient(CAMILLA_HOST, CAMILLA_PORT)
    client.connect()
    try:
        yield client
    finally:
        try:
            client.disconnect()
        except Exception:
            pass


# ---- live state for the page's one-second poll (/api/live) ----
# Every open page reads one shared snapshot, reused for this long, taken on
# one persistent read-only CamillaDSP connection: cheap reads only (levels,
# volume, mute, state, file path), never the full status sweep.
LIVE_CACHE_SECONDS = 0.4
_levels_lock = threading.Lock()
_levels_client: Any = None
_live_lock = threading.Lock()
_live_cache: tuple[float, dict[str, Any]] | None = None
_live_identity: tuple[str | None, str | None] = (None, None)


def _strongest_level(levels: Any) -> float | None:
    finite = []
    for level in levels:
        if level is None:
            continue
        numeric = float(level)
        if math.isfinite(numeric) and numeric > -999.0:
            finite.append(numeric)
    return max(finite) if finite else None


def _read_live_camilla() -> dict[str, Any]:
    """Read the live values, reconnecting on the next call after any error."""
    global _levels_client
    with _levels_lock:
        try:
            if _levels_client is None:
                from camilladsp import CamillaClient

                client = CamillaClient(CAMILLA_HOST, CAMILLA_PORT)
                client.connect()
                _levels_client = client
            client = _levels_client
            return {
                "ok": True,
                "state": str(client.general.state()).replace("ProcessingState.", ""),
                "config_file": client.config.file_path(),
                "volume_db": client.volume.main_volume(),
                "muted": client.volume.main_mute(),
                "signal_db": _strongest_level(client.levels.playback_rms()),
            }
        except Exception:
            try:
                if _levels_client is not None:
                    _levels_client.disconnect()
            except Exception:
                pass
            _levels_client = None
            return {"ok": False}


def _live_source(config_file: Any) -> str | None:
    """The playing source, recomputed only when the config path changes."""
    global _live_identity
    path = config_file if isinstance(config_file, str) else None
    if _live_identity[0] != path:
        current = None
        if path:
            try:
                identity = managed_config_identity(path)
                current = identity[0] if identity is not None else Path(path).stem
            except Exception:
                current = Path(path).stem
        _live_identity = (path, current)
    return _live_identity[1]


def live_snapshot() -> dict[str, Any]:
    """What changes second to second: level, volume, mute, source, MOTU."""
    global _live_cache
    with _live_lock:
        now = time.monotonic()
        if _live_cache is not None and now - _live_cache[0] < LIVE_CACHE_SECONDS:
            return _live_cache[1]
        camilla = _read_live_camilla()
        if camilla.get("ok"):
            try:
                camilla["volume_max_db"] = current_volume_max()
            except Exception:
                camilla["volume_max_db"] = None
        snapshot = {
            "camilla": camilla,
            "source": {
                "mode": read_source_override(SOURCE_OVERRIDE_PATH) or "auto",
                "current": _live_source(camilla.get("config_file")),
            },
            "motu": motu_volume.read_status(),
        }
        _live_cache = (now, snapshot)
        return snapshot


# ---- installable web app ----
THEME_COLOR = "#f3e7d8"


def manifest() -> dict[str, Any]:
    return {
        "name": f"{SITE_NAME} audio control",
        "short_name": SITE_NAME,
        "start_url": "/#home",
        "scope": "/",
        "display": "standalone",
        "background_color": THEME_COLOR,
        "theme_color": THEME_COLOR,
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    }


def camilla_status() -> dict[str, Any]:
    try:
        with camilla_client() as client:
            config = client.config.active() or {}
            return {
                "state": str(client.general.state()).replace("ProcessingState.", ""),
                "config_title": config.get("title"),
                "config_file": client.config.file_path(),
                "sample_rate": config.get("devices", {}).get("samplerate"),
                "volume_db": client.volume.main_volume(),
                "volume_max_db": current_volume_max(),
                "muted": client.volume.main_mute(),
            }
    except Exception as exc:
        return {"error": str(exc)}


def set_camilla_volume(payload: dict[str, Any]) -> dict[str, Any]:
    with camilla_client() as client:
        with audio_control_lock(AUDIO_CONTROL_LOCK_PATH):
            target_volume = None
            if "delta_db" in payload:
                current = float(client.volume.main_volume())
                target_volume = clamp_volume(
                    current + _finite_volume(payload["delta_db"])
                )
            elif "volume_db" in payload:
                target_volume = clamp_volume(payload["volume_db"])

            if "muted" in payload:
                muted = payload["muted"]
                if not isinstance(muted, bool):
                    raise ValueError("muted must be true or false")

            if target_volume is not None:
                client.volume.set_main_volume(target_volume)
            if "muted" in payload:
                client.volume.set_main_mute(muted)

    return camilla_status()


def input_devices() -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    path = Path("/proc/bus/input/devices")
    if not path.exists():
        return devices

    current: dict[str, Any] = {}
    for line in path.read_text(errors="replace").splitlines():
        if not line:
            if current:
                devices.append(current)
                current = {}
            continue
        if line.startswith("N: Name="):
            current["name"] = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("H: Handlers="):
            current["handlers"] = line.split("=", 1)[1].split()

    if current:
        devices.append(current)
    return devices


def remote_status(services: dict[str, dict[str, Any]]) -> dict[str, Any]:
    settings = parse_env(CDSP_ENV)
    expected_name = settings.get("REMOTE_NAME", DEFAULT_REMOTE_NAME)
    matches = [
        device for device in input_devices() if device.get("name") == expected_name
    ]
    return {
        "expected_name": expected_name,
        "connected": bool(matches),
        "service_active": services.get("cdsp-remote.service", {}).get("active")
        == "active",
        "devices": matches,
    }


def write_source_override(source: str) -> None:
    cdsp_common.write_source_override(
        SOURCE_OVERRIDE_PATH, source, source_availability
    )


def current_speaker_selection() -> dict[str, Any]:
    return read_speaker_selection(
        SPEAKER_SELECTION_PATH, allowed_ids=BUILTIN_SPEAKERS
    )


def installed_profile_catalog() -> dict[str, dict[str, Any]]:
    return profile_catalog(SPEAKER_PROFILE_DIR, SOURCE_BASE_DIR, CDSP_CONFIG_DIR)


def source_availability() -> dict[str, dict[str, Any]]:
    found = speaker_config.source_availability(
        current_speaker_selection()["selected"],
        config_dir=CDSP_CONFIG_DIR,
        source_base_dir=SOURCE_BASE_DIR,
        profile_dir=SPEAKER_PROFILE_DIR,
        default_speaker_id=DEFAULT_SPEAKER_ID,
    )
    return {key: {"label": label, **found[key]} for key, label in SOURCE_CHOICES.items()}


def source_status(camilla: dict[str, Any]) -> dict[str, Any]:
    override = read_source_override(SOURCE_OVERRIDE_PATH)
    config_file = camilla.get("config_file")
    current = None
    if isinstance(config_file, str):
        identity = managed_config_identity(config_file)
        current = identity[0] if identity is not None else Path(config_file).stem

    return {
        "mode": override or "auto",
        "current": current,
        "config_file": config_file,
        "available": source_availability(),
    }


def source_volume_payload() -> dict[str, Any]:
    """What the per-source volume memory holds for the selected speaker."""
    speaker = current_speaker_selection()["selected"]
    remembered = source_volume.read_state()["speakers"].get(speaker, {})
    status = read_json_dict(SPEAKER_STATUS_PATH) or {}
    live = status.get("source") if status.get("applied") == speaker else None
    return {
        "enabled": source_volume.enabled(),
        "speaker": speaker,
        "live": live if isinstance(live, str) else None,
        "sources": {
            key: {"label": label, **remembered.get(key, {})}
            for key, label in SOURCE_CHOICES.items()
        },
    }


def _optional_level(payload: dict[str, Any], key: str) -> float | None:
    if payload.get(key) is None:
        return None
    return _finite_volume(payload[key])


def edit_source_volume(payload: dict[str, Any]) -> dict[str, Any]:
    """Set or forget the levels a source that is not playing will start at.

    The playing source's levels are recorded from the live controls by the
    switcher; editing them here would be overwritten seconds later, so it is
    refused with a pointer to the real controls.
    """
    source = payload.get("source")
    if source not in SOURCE_CHOICES:
        raise ValueError("source not allowed")
    current = source_volume_payload()
    if source == current["live"]:
        raise RequestRefused(
            HTTPStatus.CONFLICT,
            f"{SOURCE_CHOICES[source]} is playing: use the volume controls; "
            "its levels are remembered from them",
        )
    if payload.get("forget") is True:
        source_volume.forget(current["speaker"], source)
    else:
        cdsp_db = _optional_level(payload, "cdsp_db")
        motu_db = _optional_level(payload, "motu_db")
        if cdsp_db is None and motu_db is None:
            raise ValueError("cdsp_db or motu_db is required")
        source_volume.remember(
            current["speaker"], source, cdsp_db=cdsp_db, motu_db=motu_db
        )
    return source_volume_payload()


def _backup_file(
    path: Path, backup_dir: Path, prefix: str, keep: int = BACKUP_KEEP
) -> None:
    """Snapshot `path` into backup_dir/<prefix>-<stamp>.json before it's overwritten."""
    if not path.exists():
        return
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (backup_dir / f"{prefix}-{stamp}.json").write_bytes(path.read_bytes())
        # Filtered on the stamp's shape: a speaker id may itself contain
        # "-", so "audio-eq-sub-*" would also match "audio-eq-sub-2-...".
        stamped = re.compile(re.escape(prefix) + r"-\d{8}-\d{6}\.json")
        old = sorted(
            p for p in backup_dir.glob(f"{prefix}-*.json") if stamped.fullmatch(p.name)
        )
        for extra in old[:-keep]:
            extra.unlink(missing_ok=True)
    except OSError:
        pass


def speaker_payload() -> dict[str, Any]:
    selection = current_speaker_selection()
    status = read_json_dict(SPEAKER_STATUS_PATH) or {}
    return {
        "selection": selection,
        "catalog": installed_profile_catalog(),
        "status": status,
        # The switcher has applied the selected revision.
        "ready": status.get("ok") is True
        and status.get("selection_revision") == selection["revision"],
    }


def _selected_audio_path(selection: dict[str, Any]) -> Path:
    return resolve_profile_audio_path(
        SPEAKER_AUDIO_DIR,
        selection["selected"],
        legacy_path=AUDIO_EQ_PATH,
    )


def preflight_speaker_profile(speaker_id: str) -> None:
    """Compile and offline-check every declared source before selection."""
    if speaker_id == DEFAULT_SPEAKER_ID:
        paths = [CDSP_CONFIG_DIR / f"{source}.yml" for source in ("streamer", "gadget", "toslink")]
        analog = CDSP_CONFIG_DIR / "analog.yml"
        if analog.is_file():
            paths.append(analog)
        configs = [(path.stem, path) for path in paths]
    elif operator_configs_for_speaker(speaker_id):
        profile = load_profile(SPEAKER_PROFILE_DIR, speaker_id)
        operator_configs = operator_configs_for_speaker(speaker_id)
        missing_sources = [
            source
            for source in profile["supported_sources"]
            if source not in operator_configs
        ]
        if missing_sources:
            raise ValueError(
                f"{speaker_id} has no operator config for: {', '.join(missing_sources)}"
            )
        configs = [
            (source, CDSP_CONFIG_DIR / operator_configs[source])
            for source in profile["supported_sources"]
        ]
        # Report the missing cap here rather than letting the transition fail
        # later: the operator owns these files and has to edit them by hand.
        for _source, path in configs:
            if path.is_file():
                require_config_volume_limit(
                    load_yaml_mapping(path, f"operator config {path.name}"),
                    profile,
                    label=f"operator config {path.name}",
                )
    else:
        profile = load_profile(SPEAKER_PROFILE_DIR, speaker_id)
        audio_state = read_profile_audio_state(
            SPEAKER_AUDIO_DIR, speaker_id, legacy_path=AUDIO_EQ_PATH
        )
        configs = []
        for source in profile["supported_sources"]:
            source_base = load_yaml_mapping(
                SOURCE_BASE_DIR / f"{source}.yml", f"source base {source}"
            )
            compiled = compile_profile_config(
                source_base, profile, audio_state, source_id=source
            )
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", suffix=".yml", delete=False
                ) as handle:
                    yaml.safe_dump(compiled, handle, sort_keys=False)
                    temporary = Path(handle.name)
                result = run_result([CAMILLA_BINARY, "-c", str(temporary)], timeout=10)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            if result.returncode != 0:
                raise ValueError(
                    f"CamillaDSP rejected {source}/{speaker_id}: "
                    f"{result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.returncode}"
                )
        return

    for source, path in configs:
        if not path.is_file():
            raise FileNotFoundError(path)
        result = run_result([CAMILLA_BINARY, "-c", str(path)], timeout=10)
        if result.returncode != 0:
            raise ValueError(f"CamillaDSP rejected {source}/{speaker_id}")


def require_active_source_supported(
    speaker_id: str, catalog: dict[str, dict[str, Any]]
) -> str:
    """Fail before selection commit if the target cannot preserve live source."""
    camilla = camilla_status()
    if camilla.get("error"):
        raise ValueError(f"cannot verify active audio source: {camilla['error']}")
    identity = managed_config_identity(camilla.get("config_file"))
    if identity is None:
        raise ValueError("cannot change speakers while the active DSP config is unmanaged")
    source, _active_speaker = identity
    if speaker_id == DEFAULT_SPEAKER_ID:
        if not (CDSP_CONFIG_DIR / f"{source}.yml").is_file():
            label = BUILTIN_SPEAKERS.get(speaker_id, {}).get("label") or speaker_id
            raise ValueError(f"{label} has no installed {source} configuration")
        return source
    supported = set(catalog.get(speaker_id, {}).get("supported_sources") or [])
    if source not in supported:
        raise ValueError(
            f"{catalog[speaker_id].get('label') or speaker_id} does not support the active {source} source"
        )
    return source


def managed_config_identity(current: Any) -> tuple[str, str] | None:
    """Match exact legacy, operator-owned, or generated DSP configs."""
    return identify_managed_config(
        current,
        config_dir=CDSP_CONFIG_DIR,
        generated_dir=SPEAKER_GENERATED_DIR,
        default_speaker_id=DEFAULT_SPEAKER_ID,
    )


def select_speaker(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("speaker selection must be an object")
    if raw.get("confirm") != "SWITCH":
        raise ValueError("speaker selection requires explicit SWITCH confirmation")
    speaker_id = raw.get("selected")
    expected_revision = raw.get("revision")
    catalog = installed_profile_catalog()
    available_ids = {
        profile_id
        for profile_id, entry in catalog.items()
        if entry.get("available")
    }
    if speaker_id not in available_ids:
        reason = catalog.get(speaker_id, {}).get("reason") or "profile is unavailable"
        raise ValueError(f"cannot select {speaker_id!r}: {reason}")
    preflight_speaker_profile(speaker_id)

    # Only the selection is committed here.  The source switcher picks it up
    # on its next pass and does the switch itself: mute, reload, check, then
    # the listener's previous mute state -- all under the audio-control lock.
    with audio_control_lock(AUDIO_CONTROL_LOCK_PATH):
        require_active_source_supported(speaker_id, catalog)
        update_speaker_selection(
            SPEAKER_SELECTION_PATH,
            speaker_id,
            expected_revision=expected_revision,
            allowed_ids=available_ids,
        )
    # Ensure the new profile has an isolated state before the editor loads it.
    read_profile_audio_state(
        SPEAKER_AUDIO_DIR, speaker_id, legacy_path=AUDIO_EQ_PATH
    )
    return speaker_payload()


def audio_eq_payload() -> dict[str, Any]:
    speakers = speaker_payload()
    selection = speakers["selection"]
    audio_path = _selected_audio_path(selection)
    try:
        state = read_profile_audio_state(
            SPEAKER_AUDIO_DIR,
            selection["selected"],
            legacy_path=AUDIO_EQ_PATH,
        )
        state_error = ""
    except ValueError as exc:
        state = default_audio_state()
        state_error = str(exc)
    status = read_json_dict(AUDIO_EQ_STATUS_PATH) or {}
    if state_error:
        status = {**status, "applied": False, "error": state_error}
    try:
        revision_matches = int(status.get("revision", -1)) == int(
            state.get("revision", 0)
        )
    except (TypeError, ValueError):
        revision_matches = False
        status = {**status, "applied": False, "error": "invalid audio status revision"}
    status["converged"] = bool(
        status.get("applied")
        and status.get("speaker") == selection["selected"]
        and revision_matches
    )
    try:
        shairport = SHAIRPORT_CONFIG_PATH.read_text(encoding="utf-8")
        configured = (
            "CDSP-AIRPLAY-BEGIN" in shairport
            and 'ignore_volume_control = "yes"' in shairport
            and "airplay_volume_bridge.py --notify" in shairport
        )
    except OSError:
        configured = False
    shairport_active = service_is_active("shairport-sync.service")
    bridge_active = service_is_active("airplay-volume-bridge.service")
    try:
        spotify_dropin = SPOTIFY_VOLUME_DROPIN_PATH.read_text(encoding="utf-8")
        spotify_configured = (
            "librespot-cdsp" in spotify_dropin
            and "LIBRESPOT_VOLUME_CTRL=fixed" in spotify_dropin
            and "--notify-spotify" in spotify_dropin
            and "CDSP_SPOTIFY_VOLUME_SOCKET" in spotify_dropin
        )
    except OSError:
        spotify_configured = False
    try:
        bridge_status = json.loads(
            AIRPLAY_VOLUME_STATUS_PATH.read_text(encoding="utf-8")
        )
        live = bool(
            bridge_active
            and bridge_status.get("ok")
            and time.time() - float(bridge_status.get("updated_at", 0)) < 5
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        bridge_status, live = {}, False
    capability, available = iso226_capability(ISO226_CAPABILITY_PATH)
    return {
        "state": state,
        "status": status,
        "volume_bridge": {
            "configured": configured or spotify_configured,
            "airplay_configured": configured,
            "airplay_service_active": shairport_active,
            "bridge_service_active": bridge_active,
            "spotify_configured": spotify_configured,
            "live": live,
            **bridge_status,
        },
        "iso226_capability": {"available": available, **capability},
        "speaker": speakers,
        "audio_path": str(audio_path),
    }


def write_audio_eq_state(raw: Any, *, expected_speaker: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("state must be an object")
    loudness = raw.get("loudness", {})
    if isinstance(loudness, dict) and loudness.get("enabled"):
        _capability, available = iso226_capability(ISO226_CAPABILITY_PATH)
        if not available:
            raise ValueError(
                "install and verify the custom ISO 226 CamillaDSP engine first"
            )
    with speaker_selection_lock(SPEAKER_SELECTION_PATH):
        selection = current_speaker_selection()
        if expected_speaker is not None and expected_speaker != selection["selected"]:
            raise ValueError("speaker selection changed elsewhere; reload before saving")
        audio_path = _selected_audio_path(selection)
        with audio_state_lock(audio_path):
            current = read_audio_state(audio_path)
            incoming_revision = raw.get("revision", current["revision"])
            if isinstance(incoming_revision, bool) or not isinstance(
                incoming_revision, int
            ):
                raise ValueError("revision must be an integer")
            if incoming_revision != current["revision"]:
                raise ValueError("audio settings changed elsewhere; reload before saving")
            clean = normalize_audio_state(raw, revision=current["revision"] + 1)
            _backup_file(
                audio_path,
                AUDIO_EQ_BACKUP_DIR,
                f"audio-eq-{selection['selected']}",
            )
            atomic_write_json(audio_path, clean)
            return clean


def privileged_systemctl(*arguments: str, timeout: float = 15.0) -> str:
    """systemctl through sudo, spelled exactly as the installer's sudoers rules."""
    return run_checked([SUDO_BIN, "-n", SYSTEMCTL_BIN, *arguments], timeout=timeout)


def service_action(service: str, action: str) -> str:
    if service not in SERVICE_CATALOG:
        raise ValueError("service not allowed")
    controls = SERVICE_CATALOG[service]["controls"]
    if action not in controls:
        raise ValueError("action not allowed")

    if service == UI_SERVICE and action == "restart":
        # The restart stops this very process, so it is requested only once
        # the reply has gone out.
        threading.Timer(
            0.5,
            lambda: print(
                privileged_systemctl("--no-block", "restart", UI_SERVICE, timeout=5),
                flush=True,
            ),
        ).start()
        return "restart requested"

    return privileged_systemctl(action, service)


def turn_amps_off() -> None:
    """Drop the trigger relay while leaving its automatic service running."""
    cdsp_common.signal_amps_off(SYSTEMCTL_BIN)


class RequestRefused(Exception):
    """A request rejected by a transport guard, with the status to report."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


DEFAULT_SCHEME_PORTS = {"http": "80", "https": "443"}


def normalize_authority(authority: str, scheme: str = "http") -> str:
    """Lower-cased host[:port] with the scheme's default port dropped."""
    authority = (authority or "").strip().lower()
    if not authority:
        return ""
    host, _, port = authority.rpartition(":")
    if not host or "]" in port or not port.isdigit():
        # No port, or an unbracketed IPv6 literal: the whole value is the host.
        host, port = authority, ""
    if port and port == DEFAULT_SCHEME_PORTS.get(scheme.lower()):
        port = ""
    return f"{host}:{port}" if port else host


def origin_is_same_site(origin: str, host_header: str) -> bool:
    """True when Origin is absent or names this very server.

    A browser attaches Origin to every cross-site POST, so a foreign value is
    the confused-deputy case and is refused.  A missing Origin is a non-browser
    client (curl, the installer's own checks) and stays allowed, which keeps
    this guard free for existing scripted callers.
    """
    origin = (origin or "").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False
    parsed = urllib.parse.urlsplit(origin)
    if parsed.scheme.lower() not in DEFAULT_SCHEME_PORTS or not parsed.netloc:
        return False
    if not (host_header or "").strip() or not host_names_this_pi(host_header):
        return False
    return normalize_authority(parsed.netloc, parsed.scheme) == normalize_authority(
        host_header, "http"
    )


def host_names_this_pi(host_header: str) -> bool:
    """True for an IP literal, localhost, or this machine's own name.

    Origin == Host alone is beaten by DNS rebinding: a page on a name the
    attacker re-points at the Pi sends matching values for both.
    """
    host = host_from_authority(host_header)
    if host is None:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    own = socket.gethostname().lower()
    return host in {"localhost", own, f"{own}.local"} | configured_allowed_hosts()[0]


def host_from_authority(authority: str) -> str | None:
    """The lower-case host of a Host header value, or None when malformed.

    An IPv6 literal must be bracketed ("[fe80::1]:8088"); the port, when
    present, must be digits.  A DNS name loses one trailing dot.
    """
    authority = (authority or "").strip().lower()
    if authority.startswith("["):
        inner, bracket, rest = authority[1:].partition("]")
        if not bracket or (rest and not (rest.startswith(":") and rest[1:].isdigit())):
            return None
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return None
        return inner
    host, colon, port = authority.partition(":")
    if colon and (not port.isdigit()):
        return None
    if host.endswith("."):
        host = host[:-1]
    return host or None


def presented_token(headers: Any) -> str:
    """The bearer token on a request, from Authorization or X-Control-Token."""
    raw = (headers.get("Authorization") or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return (headers.get("X-Control-Token") or "").strip()


def authorize_state_change(headers: Any) -> None:
    """Raise unless the request may change state.

    Origin is checked unconditionally; the shared secret only when one is
    configured, so an install that never sets INSTALLATION_UI_TOKEN behaves
    exactly as it did before.
    """
    if not origin_is_same_site(headers.get("Origin"), headers.get("Host")):
        raise RequestRefused(HTTPStatus.FORBIDDEN, "cross-origin request refused")
    expected = configured_ui_token()
    if not expected:
        return
    supplied = presented_token(headers)
    # compare_digest, not ==: a plain comparison leaks the matching prefix
    # length through its timing, which is enough to recover a secret.
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise RequestRefused(HTTPStatus.UNAUTHORIZED, "control token required")


def request_body_length(headers: Any) -> int:
    """Validate Content-Length before a single byte of the body is read."""
    if (headers.get("Transfer-Encoding") or "").strip():
        # Chunked bodies have no declared length, so they cannot be bounded
        # up front; nothing in this UI sends one.
        raise RequestRefused(
            HTTPStatus.LENGTH_REQUIRED, "a declared Content-Length is required"
        )
    raw = headers.get("Content-Length")
    if raw is None:
        return 0
    try:
        length = int(str(raw).strip())
    except ValueError:
        raise RequestRefused(
            HTTPStatus.BAD_REQUEST, "Content-Length is not a number"
        ) from None
    if length < 0:
        raise RequestRefused(HTTPStatus.BAD_REQUEST, "Content-Length is negative")
    if length > MAX_REQUEST_BODY_BYTES:
        raise RequestRefused(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            f"request body exceeds {MAX_REQUEST_BODY_BYTES} bytes",
        )
    return length


class Handler(BaseHTTPRequestHandler):
    server_version = "InstallationControl/0.3"
    # socketserver hands this to connection.settimeout(), so a client that
    # opens a socket and never finishes its request cannot pin a thread.
    timeout = REQUEST_TIMEOUT_SECONDS

    def send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_body(self, body: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def send_ui_file(self, name: str, content_type: str) -> None:
        """One of the page's files from UI_DIR; a missing one is reported."""
        try:
            body = (UI_DIR / name).read_bytes()
        except OSError:
            self.send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"control UI file ui/{name} is missing; re-run the installer",
            )
            return
        self.send_body(body, content_type)

    def refuse(self, refusal: RequestRefused) -> None:
        """Answer a guard rejection without draining the unread body."""
        # The body was never read, so this connection cannot be reused: the
        # unread bytes would be parsed as the next request line.
        self.close_connection = True
        if refusal.status == HTTPStatus.UNAUTHORIZED:
            body = json.dumps({"ok": False, "error": str(refusal)}).encode("utf-8")
            self.send_response(refusal.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("WWW-Authenticate", 'Bearer realm="control-ui"')
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_json({"ok": False, "error": str(refusal)}, refusal.status)

    def read_json(self) -> dict[str, Any]:
        length = request_body_length(self.headers)
        if length <= 0:
            return {}
        body = self.rfile.read(length)
        if len(body) != length:
            raise RequestRefused(HTTPStatus.BAD_REQUEST, "truncated request body")
        return json.loads(body.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in UI_FILES:
            self.send_ui_file(*UI_FILES[parsed.path])
            return

        if parsed.path == "/manifest.webmanifest":
            self.send_body(json.dumps(manifest()).encode("utf-8"), "application/manifest+json")
            return

        if parsed.path == "/api/live":
            self.send_json(live_snapshot())
            return

        if parsed.path == "/api/status":
            services = service_status()
            camilla = camilla_status()
            # An unreadable speaker selection must not blank the whole page:
            # the services panel is how the operator recovers from it.
            try:
                source = source_status(camilla)
            except Exception as exc:
                source = {"error": str(exc)}
            try:
                speaker = speaker_payload()
            except Exception as exc:
                speaker = {"error": str(exc)}
            try:
                volumes = source_volume_payload()
            except Exception as exc:
                volumes = {"error": str(exc)}
            self.send_json(
                {
                    "site": SITE_NAME,
                    "services": services,
                    "camilla": camilla,
                    "source": source,
                    "speaker": speaker,
                    "source_volume": volumes,
                    "remote": remote_status(services),
                }
            )
            return

        if parsed.path == "/api/motu/volume":
            # A read, so ungated like every GET: what the source switcher, the
            # MOTU's one client, last published.
            self.send_json({"ok": True, "motu": motu_volume.read_status()})
            return

        if parsed.path == "/api/audio":
            try:
                self.send_json(audio_eq_payload())
            except Exception as exc:
                self.send_json(
                    {"ok": False, "error": f"audio state unavailable: {exc}"},
                    HTTPStatus.SERVICE_UNAVAILABLE,
                )
            return

        if parsed.path == "/api/logs":
            query = urllib.parse.parse_qs(parsed.query)
            unit = query.get("unit", ["camilladsp.service"])[0]
            if unit not in SERVICE_CATALOG:
                self.send_json(
                    {"ok": False, "error": "unit not allowed"}, HTTPStatus.BAD_REQUEST
                )
                return
            logs = run(["journalctl", "-u", unit, "--no-pager", "-n", "120"], timeout=8)
            self.send_json({"logs": logs})
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        try:
            # Guarded before the body is touched: an unauthorized or oversized
            # request is refused without buffering anything it sent.
            authorize_state_change(self.headers)
            payload = self.read_json()
        except RequestRefused as refusal:
            self.refuse(refusal)
            return
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        try:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/service":
                service = payload.get("service")
                action = payload.get("action")
                if not isinstance(service, str) or not isinstance(action, str):
                    raise ValueError("service and action are required")
                output = service_action(service, action)
                self.send_json({"ok": True, "output": output})
                return

            if parsed.path == "/api/camilla/volume":
                self.send_json({"ok": True, "camilla": set_camilla_volume(payload)})
                return

            if parsed.path == "/api/motu/volume":
                self.send_motu_volume_change(payload)
                return

            if parsed.path == "/api/audio":
                state = payload.get("state")
                clean = write_audio_eq_state(
                    state, expected_speaker=payload.get("speaker")
                )
                self.send_json(
                    {"ok": True, "state": clean, "status": {"converged": False}}
                )
                return

            if parsed.path == "/api/speaker":
                self.send_json({"ok": True, "speaker": select_speaker(payload)})
                return

            if parsed.path == "/api/source-volume":
                try:
                    volumes = edit_source_volume(payload)
                except RequestRefused as refusal:
                    self.send_json({"ok": False, "error": str(refusal)}, refusal.status)
                    return
                self.send_json({"ok": True, "source_volume": volumes})
                return

            if parsed.path == "/api/diagnose":
                # A POST, though it only reads: it runs camilladsp -c on every
                # config, so the token guard applies to it.
                import dataclasses

                import diagnose

                checks = diagnose.diagnose()
                self.send_json(
                    {"ok": True, "checks": [dataclasses.asdict(c) for c in checks]}
                )
                return

            if parsed.path == "/api/amps/off":
                turn_amps_off()
                self.send_json({"ok": True})
                return

            if parsed.path == "/api/source":
                source = payload.get("source")
                if not isinstance(source, str):
                    raise ValueError("source is required")
                source = source.strip().lower()
                if source != "auto" and source not in SOURCE_CHOICES:
                    raise ValueError("source not allowed")
                write_source_override(source)
                privileged_systemctl(
                    "start", "cdsp-source-switcher.service", timeout=5
                )
                camilla = camilla_status()
                self.send_json(
                    {"ok": True, "source": source_status(camilla), "camilla": camilla}
                )
                return

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def send_motu_volume_change(self, payload: dict[str, Any]) -> None:
        """Hand a MOTU main-volume change to the switcher, mapping its outcome.

        Every reply carries the switcher's current reading, so the page
        re-syncs its control to the device instead of retrying from a stale
        value.  A switcher that has not answered yet still applies the
        request: 202, and the page reads the result later.
        """
        try:
            _request_id, result = motu_volume.submit_request(
                payload, MOTU_VOLUME_REPLY_SECONDS
            )
        except motu_volume.MotuVolumeRefused as exc:
            self.send_json(
                {"ok": False, "error": str(exc), "motu": motu_volume.read_status()},
                HTTPStatus.CONFLICT,
            )
            return
        status = motu_volume.read_status()
        if result is None:
            self.send_json({"ok": True, "pending": True, "motu": status}, HTTPStatus.ACCEPTED)
            return
        if result.get("ok"):
            self.send_json({"ok": True, "written": result.get("written"), "motu": status})
            return
        code = (
            HTTPStatus.CONFLICT
            if result.get("kind") in {"conflict", "refused"}
            else HTTPStatus.SERVICE_UNAVAILABLE
        )
        self.send_json({"ok": False, "error": result.get("error"), "motu": status}, code)

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> int:
    host = ui_bind_host()
    port = ui_bind_port()
    server = ThreadingHTTPServer((host, port), Handler)
    guard = (
        "shared secret required"
        if configured_ui_token()
        else "no authentication (INSTALLATION_UI_TOKEN unset)"
    )
    _, rejected_hosts = configured_allowed_hosts()
    if rejected_hosts:
        print(
            "INSTALLATION_UI_ALLOWED_HOSTS: ignoring entries that are not exact "
            f"DNS names: {', '.join(rejected_hosts)}",
            flush=True,
        )
    print(
        f"installation UI listening on http://{host}:{port} - {guard}",
        flush=True,
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
