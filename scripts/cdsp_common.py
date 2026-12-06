"""Small stdlib-only helpers several scripts share.

Stdlib-only on purpose: the AirPlay callback copy in /usr/local/libexec runs
under the system Python and imports this beside settings.py.  Paths are
passed in rather than read from settings, so callers (and tests) keep
deciding which file is meant.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping


# Every input the switcher knows, in its priority order.
SOURCES = ("streamer", "gadget", "toslink", "analog")

# A capture or playback RMS level above this counts as audio.
AUDIO_THRESHOLD_DB = -80.0


# ------------------------------------------------------------- file writes


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    """Replace ``path`` with ``text`` so readers see the old or new file whole.

    The temporary file is fsynced and given ``mode`` before the rename (a
    NamedTemporaryFile is created 0600), and removed again if anything fails.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o644) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2) + "\n", mode)


# Group-writable like the other shared state.  O_CREAT's mode is masked by the
# creator's umask, hence the fchmod.
LOCK_FILE_MODE = 0o660


@contextmanager
def exclusive_file_lock(lock_path: Path, mode: int = LOCK_FILE_MODE):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(lock_path, flags, mode)
    with os.fdopen(descriptor, "a+", encoding="utf-8") as handle:
        try:
            # Applied to the descriptor, never to the path: replacing a live
            # lock file's inode would let two holders believe they own it.
            os.fchmod(handle.fileno(), mode)
        except OSError:
            # Someone else created it; only its owner may adjust the mode.
            pass
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# -------------------------------------------------------------- file reads


def read_json_dict(path: Path) -> dict[str, Any] | None:
    """A JSON object from ``path``; None when missing, unreadable or not one."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines of an EnvironmentFile; raises OSError if unreadable.

    The values may contain spaces, so the file is parsed rather than sourced.
    """
    values: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return values


def iso226_capability(path: Path) -> tuple[dict[str, Any], bool]:
    """The ISO 226 engine installer's receipt, and whether it names the engine."""
    capability = read_json_dict(path) or {}
    return capability, capability.get("engine") == "Iso226"


# ---------------------------------------------------------- source override


def read_source_override(path: Path) -> str | None:
    """The source pinned by the UI or remote, or None for automatic."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            source = handle.read().strip().lower()
    except OSError:
        return None
    return source if source and source != "auto" else None


def write_source_override(
    path: Path,
    source: str,
    availability: Callable[[], Mapping[str, Mapping[str, Any]]],
) -> None:
    """Pin ``source`` (or clear the pin with "auto") for the switcher.

    The switcher reads this file directly, so only a known source whose
    config exists for the selected speaker reaches it.
    """
    if source == "auto":
        path.unlink(missing_ok=True)
        return
    if source not in SOURCES:
        raise ValueError("source not allowed")
    entry = availability().get(source, {})
    if not entry.get("exists"):
        raise FileNotFoundError(str(entry.get("path") or source))
    atomic_write_text(path, source + "\n")


# ------------------------------------------------------------------ levels


def audio_active(levels: object, threshold_db: float = AUDIO_THRESHOLD_DB) -> bool:
    """Whether any RMS level in a CamillaDSP level list is above the threshold."""
    return isinstance(levels, (list, tuple)) and any(
        isinstance(level, (int, float)) and level > threshold_db for level in levels
    )


# ------------------------------------------------------------------ trigger


def signal_amps_off(systemctl: str = "/usr/bin/systemctl") -> None:
    """Drop the trigger relay, leaving its automatic service running.

    SIGUSR1 to cdsp-trigger's main process.  Every caller runs as the same
    user as the trigger, so this needs no privilege.
    """
    result = subprocess.run(
        [systemctl, "show", "-p", "MainPID", "--value", "cdsp-trigger.service"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    pid = int(result.stdout.strip() or "0")
    if pid <= 0:
        raise RuntimeError("cdsp-trigger.service is not running")
    os.kill(pid, signal.SIGUSR1)
