from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

import pytest
from unittest import mock
from unittest.mock import patch


REPOSITORY = Path(__file__).resolve().parents[1]
SCRIPT = REPOSITORY / "scripts" / "airplay_volume_bridge.py"
BUILDER = REPOSITORY / "scripts" / "build_librespot_volume_sync.sh"
spec = importlib.util.spec_from_file_location("volume_sync", SCRIPT)
assert spec and spec.loader
volume_sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(volume_sync)


class VolumeSyncTests(unittest.TestCase):
    def test_spotify_mapping_round_trips_shared_fader(self) -> None:
        self.assertEqual(volume_sync.map_spotify_volume(0), (-50.0, True))
        self.assertEqual(volume_sync.map_spotify_volume(65535), (0.0, False))
        middle_db, muted = volume_sync.map_spotify_volume(32768)
        self.assertFalse(muted)
        self.assertAlmostEqual(middle_db, -25.0, delta=0.001)
        self.assertEqual(volume_sync.map_camilla_to_spotify(0, False), 65535)
        self.assertEqual(volume_sync.map_camilla_to_spotify(-50, True), 0)
        self.assertEqual(volume_sync.map_camilla_to_spotify(-50, False), 1)

    def test_build_is_pinned_and_avoids_double_attenuation(self) -> None:
        build = (REPOSITORY / "scripts" / "build_librespot_volume_sync.sh").read_text()
        patch_text = (
            REPOSITORY
            / "librespot-volume-sync"
            / "librespot-v0.8.0-volume-sync.patch"
        ).read_text()
        self.assertIn("d36f9f1907e8cc9d68a93f8ebc6b627b1bf7267d", build)
        self.assertIn("BUILD_FEATURES=\"alsa-backend,native-tls,with-avahi\"", build)
        self.assertIn("LIBRESPOT_ZEROCONF_BACKEND=avahi", build)
        self.assertNotIn("with-libmdns", build)
        self.assertIn("Box::new(NoOpVolume)", patch_text)
        self.assertIn("CDSP_SPOTIFY_VOLUME_SOCKET", patch_text)
        self.assertIn("set_volume_external", patch_text)
        self.assertIn("set_volume_without_event", patch_text)
        self.assertIn("spotify_ack:{}:{}", patch_text)
        self.assertIn("mpsc::channel(16)", patch_text)
        self.assertNotIn("mpsc::unbounded_channel", patch_text)
        self.assertIn("from_mode(0o660)", patch_text)
        self.assertIn("--notify-spotify", build)
        self.assertIn("CDSP_SPOTIFY_VOLUME_ACK_SOCKET", build)
        self.assertIn("deployment_started=true", build)
        self.assertIn('git -C "$BUILD_DIR/librespot" apply --check', build)

    def test_outbound_command_stays_pending_until_exact_ack(self) -> None:
        tracker = volume_sync.SpotifyCommandTracker()
        command_id = tracker.queue(0, (-20.0, True), now=1.0)
        self.assertTrue(tracker.should_send(1.0))
        tracker.mark_sent(1.0)
        self.assertFalse(tracker.should_send(1.05))
        self.assertFalse(tracker.acknowledge(command_id, 1, now=1.1))
        self.assertIsNotNone(tracker.pending)
        self.assertTrue(tracker.acknowledge(command_id, 0, now=1.2))
        self.assertIsNone(tracker.pending)
        self.assertTrue(tracker.healthy(1.2))
        self.assertEqual(
            volume_sync.parse_bridge_message(f"spotify_ack:{command_id}:0".encode()),
            ("spotify_ack", (command_id, 0)),
        )

    def test_airplay_handoff_stops_streamer_players_and_clears_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / "active"
            calls: list[tuple[str, list[object]]] = []

            def request(player: str, terms: list[object]) -> dict:
                calls.append((player, terms))
                if terms[0] == "players":
                    return {
                        "players_loop": [
                            {"name": "lounge", "playerid": "main"},
                            {"name": "lounge-stereo", "playerid": "stereo"},
                            {"name": "unrelated", "playerid": "other"},
                        ]
                    }
                return {}

            with (
                mock.patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
                mock.patch.object(
                    volume_sync, "LMS_PLAYER_NAMES", ("lounge", "lounge-stereo")
                ),
                mock.patch.object(volume_sync, "_lms_request", side_effect=request),
                mock.patch.object(volume_sync.time, "sleep"),
            ):
                volume_sync.begin_network_playback()
                self.assertEqual(active.read_text().strip(), "airplay-active")
                volume_sync.finish_network_playback()
            self.assertFalse(active.exists())
            self.assertIn(("main", ["stop"]), calls)
            self.assertIn(("stereo", ["stop"]), calls)
            self.assertNotIn(("other", ["stop"]), calls)

    def test_unreachable_lms_never_blocks_network_playback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / "active"
            with (
                mock.patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
                mock.patch.object(volume_sync, "LMS_PLAYER_NAMES", ("lounge",)),
                mock.patch.object(
                    volume_sync,
                    "_lms_request",
                    side_effect=OSError("connection refused"),
                ),
                mock.patch.object(volume_sync.time, "sleep") as sleep,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                volume_sync.begin_network_playback()
                self.assertEqual(active.read_text().strip(), "airplay-active")
            sleep.assert_not_called()
            self.assertIn("LMS streamer stop skipped", output.getvalue())

    def test_no_configured_players_skips_lms_entirely(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / "active"
            with (
                mock.patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
                mock.patch.object(volume_sync, "LMS_PLAYER_NAMES", ()),
                mock.patch.object(volume_sync, "_lms_request") as lms,
                mock.patch.object(volume_sync.time, "sleep") as sleep,
            ):
                volume_sync.begin_network_playback("spotify")
                self.assertEqual(active.read_text().strip(), "spotify-active")
            lms.assert_not_called()
            sleep.assert_not_called()

    def test_first_active_receiver_keeps_playback_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / "active"
            services: list[tuple[str, bool]] = []
            arbiter = volume_sync.PlaybackArbiter()
            with (
                mock.patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
                mock.patch.object(volume_sync, "_lms_request", return_value={}),
                mock.patch.object(volume_sync.time, "sleep"),
                mock.patch.object(
                    volume_sync,
                    "set_receiver_service",
                    side_effect=lambda service, enabled: services.append(
                        (service, enabled)
                    ),
                ),
            ):
                self.assertTrue(arbiter.start("spotify"))
                self.assertFalse(arbiter.start("airplay"))
                self.assertEqual(arbiter.owner, "spotify")
                self.assertEqual(active.read_text().strip(), "spotify-active")
                self.assertTrue(arbiter.stop("spotify"))
            self.assertEqual(
                services,
                [
                    (volume_sync.AIRPLAY_SERVICE, False),
                    (volume_sync.AIRPLAY_SERVICE, False),
                    (volume_sync.AIRPLAY_SERVICE, True),
                ],
            )

    def _print_dropin(
        self, **settings: str
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("SPOTIFY_")
        }
        environment.update(settings)
        return subprocess.run(
            ["bash", str(BUILDER), "--print-dropin"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )

    def test_dropin_leaves_the_receiver_device_configuration_alone_by_default(
        self,
    ) -> None:
        """Resetting ExecStart= does not clear the base unit's EnvironmentFile=,
        so omitting --device keeps whatever raspotify was already told to use."""
        result = self._print_dropin()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "ExecStart=/usr/local/bin/librespot-cdsp\n", result.stdout
        )
        self.assertNotIn("--device", result.stdout)
        self.assertIn(
            "Environment=CDSP_SPOTIFY_VOLUME_SOCKET=/run/raspotify/cdsp-volume.sock",
            result.stdout,
        )
        self.assertIn("Group=audio", result.stdout)

    def test_dropin_renders_the_configured_device(self) -> None:
        result = self._print_dropin(SPOTIFY_ALSA_DEVICE="hw:CARD=Loopback,DEV=0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "ExecStart=/usr/local/bin/librespot-cdsp --device hw:CARD=Loopback,DEV=0\n",
            result.stdout,
        )

    def test_dropin_rejects_settings_that_could_escape_the_unit_file(self) -> None:
        for setting in (
            {"SPOTIFY_ALSA_DEVICE": "x; reboot"},
            {"SPOTIFY_ALSA_DEVICE": "%H"},
        ):
            result = self._print_dropin(**setting)
            self.assertNotEqual(result.returncode, 0, setting)
            self.assertEqual(result.stdout, "", setting)
            self.assertIn("ExecStart", result.stderr + "ExecStart")

    def test_rollback_removes_a_new_receiver_pair_and_spares_other_dropins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dropin_dir = root / "raspotify.service.d"
            dropin_dir.mkdir()
            build = root / "build"
            build.mkdir()
            target = root / "librespot-cdsp"
            unrelated = dropin_dir / "10-operator.conf"
            log = root / "systemctl.log"

            target.write_text("new receiver\n", encoding="utf-8")
            unrelated.write_text("[Service]\n", encoding="utf-8")
            (dropin_dir / "cdsp-volume-sync.conf").write_text(
                "ExecStart=/new\n", encoding="utf-8"
            )

            command = f"""
set -euo pipefail
export CDSP_AUTOMATION_LIBRESPOT_TARGET={target!s}
export CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR={dropin_dir!s}
source {BUILDER!s}
systemctl() {{ printf 'systemctl %s\\n' "$*" >> {log!s}; }}
sudo() {{
  case "$1" in
    systemctl) shift; systemctl "$@" ;;
    *) command "$@" ;;
  esac
}}
BUILD_DIR={build!s}
had_target=false
had_dropin=false
rollback
"""
            subprocess.run(["bash", "-c", command], check=True, env=os.environ.copy())

            self.assertFalse(target.exists())
            self.assertFalse((dropin_dir / "cdsp-volume-sync.conf").exists())
            self.assertTrue(unrelated.is_file())
            calls = log.read_text(encoding="utf-8")
            self.assertIn("daemon-reload", calls)
            self.assertIn("restart raspotify.service", calls)

    def test_unknown_marker_content_forces_one_rebuild_then_is_rewritten(self) -> None:
        """A deployment carrying an older marker file has defined behaviour."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "librespot-volume-sync.sha256"
            build = root / "build"
            build.mkdir()
            marker.write_text("a" * 64 + "\n", encoding="utf-8")
            log = root / "result.log"

            command = f"""
set -euo pipefail
export CDSP_AUTOMATION_LIBRESPOT_MARKER={marker!s}
source {BUILDER!s}
sudo() {{
  local args=()
  shift
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -o|-g) shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  command install "${{args[@]}}"
}}
BUILD_DIR={build!s}
digest="$(printf 'payload' | sha256_stream)"
if marker_matches "$digest"; then echo "stale-marker-accepted" >> {log!s}; else echo "rebuild" >> {log!s}; fi
write_marker "$digest"
if marker_matches "$digest"; then echo "rewritten" >> {log!s}; else echo "still-unknown" >> {log!s}; fi
if marker_matches "different"; then echo "any-digest-accepted" >> {log!s}; else echo "digest-checked" >> {log!s}; fi
"""
            subprocess.run(["bash", "-c", command], check=True, env=os.environ.copy())
            self.assertEqual(
                log.read_text(encoding="utf-8").split(),
                ["rebuild", "rewritten", "digest-checked"],
            )
            self.assertTrue(
                    marker.read_text(encoding="utf-8").startswith("cdsp-volume-sync/3 ")
            )

    def _fetch(self, root: Path, checksum: str) -> subprocess.CompletedProcess[str]:
        """Run the real fetch_candidate with curl standing in for GitHub."""
        build = root / "build"
        build.mkdir()
        command = f"""
set -euo pipefail
source {BUILDER!s}
uname() {{ echo aarch64; }}
curl() {{
  local url="${{@: -1}}" out=""
  printf '%s\\n' "$url" >> {root / "urls.log"}
  while [[ $# -gt 0 ]]; do [[ "$1" == -o ]] && {{ out="$2"; shift; }}; shift; done
  case "$url" in
    *.sha256) echo "{checksum}  librespot-cdsp-aarch64" > "$out" ;;
    *) printf 'receiver' > "$out" ;;
  esac
}}
BUILD_DIR={build!s}
echo "tag=$RELEASE_TAG"
candidate="$(fetch_candidate)" || {{ echo "status=$?"; exit 0; }}
echo "candidate=$candidate"
"""
        return subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True,
            env=os.environ.copy(), check=False,
        )

    def test_receiver_is_downloaded_for_its_patch_and_checksummed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = hashlib.sha256(b"receiver").hexdigest()
            result = self._fetch(root, good)
            self.assertEqual(result.returncode, 0, result.stderr)
            tag = re.search(r"^tag=(librespot-cdsp-[0-9a-f]{12})$", result.stdout, re.M)
            self.assertIsNotNone(tag, result.stdout)
            base = f"https://github.com/m3gnus/cdsp-automation/releases/download/{tag.group(1)}"
            self.assertEqual(
                (root / "urls.log").read_text().split(),
                [f"{base}/librespot-cdsp-aarch64", f"{base}/librespot-cdsp-aarch64.sha256"],
            )
            self.assertIn(f"candidate={root / 'build' / 'librespot-cdsp'}", result.stdout)
            self.assertTrue(os.access(root / "build" / "librespot-cdsp", os.X_OK))

            with tempfile.TemporaryDirectory() as other:
                tampered = self._fetch(Path(other), "0" * 64)
            self.assertIn("status=1", tampered.stdout)
            self.assertIn("does not match its published checksum", tampered.stderr)

    def test_pinned_release_tag_matches_the_patch(self) -> None:
        """A Pi downloads RELEASE_TAG without the patch; CI publishes under the
        tag the patch hashes to.  A patch change must bump the pin."""
        computed = subprocess.run(
            ["bash", str(BUILDER), "--release-tag"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        pinned = re.search(r'^RELEASE_TAG="([^"]+)"$', BUILDER.read_text(), re.M)
        self.assertIsNotNone(pinned)
        self.assertEqual(pinned.group(1), computed)

    def test_receiver_stop_keeps_retryable_state_when_peer_enable_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / "active"
            active.write_text("airplay-active\n")
            arbiter = volume_sync.PlaybackArbiter()
            arbiter.owner = "airplay"
            with (
                mock.patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
                mock.patch.object(
                    volume_sync,
                    "set_receiver_service",
                    side_effect=RuntimeError("systemctl failed"),
                ),
                self.assertRaisesRegex(RuntimeError, "systemctl failed"),
            ):
                arbiter.stop("airplay")

            self.assertEqual(arbiter.owner, "airplay")
            self.assertEqual(active.read_text().strip(), "airplay-active")


class ReceiverDeploymentTests(unittest.TestCase):
    """The builder's main() against a shimmed Pi: download or compile, swap,
    health check, rollback and uninstall."""

    def _run(
        self, root: Path, *arguments: str, unhealthy: str = "", from_source: bool = False
    ) -> subprocess.CompletedProcess[str]:
        socket_path = root / "cmd.sock"
        if not socket_path.exists():
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(socket_path))
            self.addCleanup(server.close)
        callback = root / "bridge.py"
        callback.write_text("#!/bin/sh\n", encoding="utf-8")
        callback.chmod(0o755)
        command = f"""
set -euo pipefail
export CDSP_AUTOMATION_LIBRESPOT_TARGET={root / "librespot-cdsp"}
export CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR={root / "dropins"}
export CDSP_AUTOMATION_LIBRESPOT_MARKER={root / "marker"}
export CDSP_AUTOMATION_VOLUME_CALLBACK={callback}
source {BUILDER}
COMMAND_SOCKET={socket_path}
BUILD_FROM_SOURCE={1 if from_source else 0}
new_receiver() {{
  echo "$1" >> {root / "how.log"}
  printf '#!/bin/sh\\necho "librespot 0.8.0 new"\\n' > "$BUILD_DIR/receiver"
  chmod 0755 "$BUILD_DIR/receiver"
  echo "$BUILD_DIR/receiver"
}}
fetch_candidate() {{ new_receiver fetched; }}
compile_candidate() {{ new_receiver compiled; }}
sleep() {{ :; }}
systemctl() {{
  case "$1" in
    is-active) [[ "${{@: -1}}" != "{unhealthy}" ]] ;;
    show) echo 4321 ;;
    *) echo "$*" >> {root / "systemctl.log"} ;;
  esac
}}
sudo() {{
  case "$1" in
    systemctl) shift; systemctl "$@" ;;
    readlink) echo "$TARGET" ;;
    install)
      local args=()
      while [[ $# -gt 0 ]]; do
        case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
      done
      command "${{args[@]}}" ;;
    *) command "$@" ;;
  esac
}}
main {" ".join(arguments)}
"""
        return subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True,
            env=os.environ.copy(), check=False,
        )

    def _previous_install(self, root: Path) -> None:
        dropins = root / "dropins"
        dropins.mkdir()
        (dropins / "cdsp-volume-sync.conf").write_text("old dropin\n", encoding="utf-8")
        (dropins / "10-operator.conf").write_text("[Service]\n", encoding="utf-8")
        (root / "librespot-cdsp").write_text("old receiver\n", encoding="utf-8")

    def test_a_healthy_install_downloads_and_records_the_release(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            result = self._run(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "how.log").read_text().split(), ["fetched"])
            self.assertIn("librespot 0.8.0 new", (root / "librespot-cdsp").read_text())
            dropin = (root / "dropins" / "cdsp-volume-sync.conf").read_text()
            self.assertIn("Environment=LIBRESPOT_VOLUME_CTRL=fixed", dropin)
            self.assertTrue((root / "marker").read_text().startswith("cdsp-volume-sync/3 "))

    def test_only_an_explicit_request_compiles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            result = self._run(root, from_source=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "how.log").read_text().split(), ["compiled"])

    def test_either_service_failing_rolls_back_to_the_previous_receiver(self) -> None:
        for service in ("raspotify.service", "airplay-volume-bridge.service"):
            with self.subTest(service=service), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                self._previous_install(root)
                result = self._run(root, unhealthy=service)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("did not become healthy", result.stderr)
                self.assertEqual((root / "librespot-cdsp").read_text(), "old receiver\n")
                self.assertEqual(
                    (root / "dropins" / "cdsp-volume-sync.conf").read_text(), "old dropin\n"
                )
                self.assertFalse((root / "marker").exists())

    def test_uninstall_removes_only_the_receiver_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self._previous_install(root)
            (root / "marker").write_text("x\n", encoding="utf-8")
            (root / "librespot-other").write_text("admin's\n", encoding="utf-8")
            result = self._run(root, "--uninstall")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "librespot-cdsp").exists())
            self.assertFalse((root / "marker").exists())
            self.assertEqual(
                sorted(p.name for p in root.iterdir() if p.name.startswith("librespot")),
                ["librespot-other"],
            )
            self.assertEqual(
                [p.name for p in (root / "dropins").iterdir()], ["10-operator.conf"]
            )
            self.assertIn("restart raspotify.service", (root / "systemctl.log").read_text())


def test_airplay_volume_mapping_endpoints_curve_and_mute() -> None:
    assert volume_sync.map_airplay_volume(-144) == (-50.0, True)
    assert volume_sync.map_airplay_volume(-30) == (-50.0, False)
    assert volume_sync.map_airplay_volume(0) == (0.0, False)
    midpoint, muted = volume_sync.map_airplay_volume(-15)
    assert not muted
    assert midpoint == -25.0
    # Both source and destination are halfway through their visual sliders.
    assert (midpoint + 50.0) / 50.0 == (-15.0 + 30.0) / 30.0
    for unsafe in ((-70, 3), (-10, 0), (float("nan"), 0)):
        try:
            volume_sync.map_airplay_volume(-10, *unsafe)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe mapping accepted: {unsafe}")


def test_spotify_event_callback_forwards_volume_and_playback_lifecycle(monkeypatch) -> None:
    sent: list[tuple[bytes, str]] = []

    class Socket:
        def settimeout(self, _timeout: float) -> None:
            pass

        def sendto(self, payload: bytes, path: str) -> None:
            sent.append((payload, path))

        def close(self) -> None:
            pass

    monkeypatch.setattr(volume_sync.socket, "socket", lambda *_args: Socket())
    volume_sync.notify_spotify({"PLAYER_EVENT": "playing", "VOLUME": "7"})
    volume_sync.notify_spotify(
        {"PLAYER_EVENT": "volume_changed", "VOLUME": "32768"}
    )
    volume_sync.notify_spotify({"PLAYER_EVENT": "paused"})
    volume_sync.notify_spotify({"PLAYER_EVENT": "stopped"})
    assert sent == [
        (b"spotify_session:start", str(volume_sync.SOCKET_PATH)),
        (b"spotify:32768", str(volume_sync.SOCKET_PATH)),
        (b"spotify_session:stop", str(volume_sync.SOCKET_PATH)),
        (b"spotify_session:stop", str(volume_sync.SOCKET_PATH)),
    ]


def run_one_daemon_pass(
    tmp_path: Path,
    messages: list[bytes],
    *,
    command_socket: bool = False,
    extra: tuple = (),
) -> dict:
    """Run run_daemon until its first status write and return that status."""
    pending = list(messages)
    written: list[dict] = []

    class Server:
        blocking = True

        def bind(self, _path: str) -> None:
            pass

        def settimeout(self, _timeout: float) -> None:
            self.blocking = True

        def setblocking(self, flag: bool) -> None:
            self.blocking = flag

        def recv(self, _size: int) -> bytes:
            if pending:
                return pending.pop(0)
            raise TimeoutError if self.blocking else BlockingIOError

        def close(self) -> None:
            pass

    def stop_after_one_pass(status: dict) -> None:
        written.append(dict(status))
        raise KeyboardInterrupt

    receiver = mock.Mock()
    receiver.is_socket.return_value = command_socket
    with contextlib.ExitStack() as stack:
        for context in (
            patch.object(volume_sync, "SOCKET_PATH", tmp_path / "input.sock"),
            patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", tmp_path / "active"),
            patch.object(volume_sync, "SPOTIFY_COMMAND_SOCKET_PATH", receiver),
            patch.object(volume_sync.socket, "socket", lambda *_args: Server()),
            patch.object(volume_sync, "secure_socket", lambda _path: None),
            patch.object(volume_sync, "service_is_active", lambda _service: False),
            patch.object(volume_sync, "set_receiver_service", lambda *_a: None),
            patch.object(volume_sync, "CamillaClient", lambda *_a: SimpleNamespace(
                connect=lambda: None, disconnect=lambda: None
            )),
            patch.object(
                volume_sync, "read_mirrorable_camilla_volume", lambda _c: (-20.0, False)
            ),
            patch.object(volume_sync, "send_datagram", lambda *_a: None),
            patch.object(volume_sync, "write_status", stop_after_one_pass),
            *extra,
        ):
            stack.enter_context(context)
        with contextlib.suppress(KeyboardInterrupt):
            volume_sync.run_daemon()
    return written[0]


def test_idle_receiver_is_distinct_from_acknowledged_sync(tmp_path: Path) -> None:
    """A receiver socket with no session yet is idle, not live or unavailable."""
    idle = run_one_daemon_pass(tmp_path, [], command_socket=True)["spotify"]
    assert idle["receiver_socket"] is True
    assert idle["command_socket"] is False
    assert idle["state"] == "idle"
    assert idle["reason"] == "waiting for an active Spotify Connect session"
    assert "error" not in idle

    missing = run_one_daemon_pass(tmp_path, [])["spotify"]
    assert missing["state"] == "unavailable"
    assert "reason" not in missing


def test_spotify_tracker_deadlines_use_monotonic_time(tmp_path: Path) -> None:
    """Every tracker deadline must be fed the monotonic clock, not time.time().

    The UI can step this Pi's wall clock from a phone, so a retry, heartbeat or
    ack deadline measured against time.time() would strand a pending Spotify
    command. Drives one full daemon iteration and records what the tracker was
    actually given, so a call site regressing to time.time() fails here.
    """
    wall, mono = 1_900_000_000.0, 1234.5
    given: list[float] = []

    class RecordingTracker(volume_sync.SpotifyCommandTracker):
        def queue(self, volume, camilla_state, *, now):
            given.append(now)
            return super().queue(volume, camilla_state, now=now)

        def should_send(self, now):
            given.append(now)
            return super().should_send(now)

        def mark_sent(self, now):
            given.append(now)
            return super().mark_sent(now)

        def acknowledge(self, command_id, volume, *, now):
            given.append(now)
            return super().acknowledge(command_id, volume, now=now)

        def needs_heartbeat(self, now):
            given.append(now)
            return super().needs_heartbeat(now)

        def healthy(self, now):
            given.append(now)
            return super().healthy(now)

    run_one_daemon_pass(
        tmp_path,
        [b"spotify_ack:1:40000"],
        extra=(
            patch.object(volume_sync.time, "time", lambda: wall),
            patch.object(volume_sync.time, "monotonic", lambda: mono),
            patch.object(volume_sync, "SpotifyCommandTracker", RecordingTracker),
        ),
    )

    # acknowledge, queue, should_send and mark_sent at minimum.
    assert len(given) >= 4
    assert given == [mono] * len(given)


def test_bridge_writes_and_mirror_reads_wait_for_the_audio_control_lock(
    tmp_path: Path,
) -> None:
    """A config transition holds the lock; the bridge waits it out."""
    import threading

    import speaker_profiles

    class Volume:
        def __init__(self) -> None:
            self.mute = True
            self.volume = -40.0

        def main_volume(self) -> float:
            return self.volume

        def main_mute(self) -> bool:
            return self.mute

        def set_main_volume(self, value: float) -> None:
            self.volume = value

        def set_main_mute(self, value: bool) -> None:
            self.mute = value

    client = SimpleNamespace(volume=Volume())
    lock_path = tmp_path / "audio.lock"
    results: list[object] = []
    with (
        patch.object(volume_sync, "AUDIO_CONTROL_LOCK_PATH", lock_path),
        patch.object(volume_sync, "SPEAKER_STATUS_PATH", tmp_path / "status.json"),
        patch.object(volume_sync, "STATUS_PATH", tmp_path / "bridge-status.json"),
    ):
        with speaker_profiles.audio_control_lock(lock_path):
            writer = threading.Thread(
                target=lambda: results.append(
                    volume_sync.set_source_volume(client, "airplay", -30)
                )
            )
            reader = threading.Thread(
                target=lambda: results.append(
                    volume_sync.read_mirrorable_camilla_volume(client)
                )
            )
            writer.start()
            reader.start()
            writer.join(0.3)
            reader.join(0.3)
            assert results == []
            assert client.volume.mute is True
            assert client.volume.volume == -40.0
        writer.join(5)
        reader.join(5)
    assert len(results) == 2
    assert client.volume.mute is False


def test_network_sender_volume_is_capped_by_the_applied_profile(
    tmp_path: Path,
) -> None:
    """A phone at 100% must not overdrive a capped speaker profile either."""
    import speaker_profiles

    class Volume:
        def __init__(self) -> None:
            self.mute = True
            self.volume = -40.0

        def set_main_volume(self, value: float) -> None:
            self.volume = value

        def set_main_mute(self, value: bool) -> None:
            self.mute = value

    status = tmp_path / "speaker-profile-status.json"

    def send(source, argument):
        client = SimpleNamespace(volume=Volume())
        with (
            patch.object(
                volume_sync, "AUDIO_CONTROL_LOCK_PATH", tmp_path / "audio.lock"
            ),
            patch.object(volume_sync, "SPEAKER_STATUS_PATH", status),
            patch.object(volume_sync, "STATUS_PATH", tmp_path / "bridge-status.json"),
        ):
            result = volume_sync.set_source_volume(client, source, argument)
        return client.volume.volume, result

    status.write_text(
        '{"ok": true, "applied": "partymeh", "volume_limit_db": -20.0}',
        encoding="utf-8",
    )
    # AirPlay 0 dB and Spotify 65535 both map to the bridge's 0 dB maximum.
    assert volume_sync.map_airplay_volume(0) == (0.0, False)
    volume, result = send("airplay", 0)
    assert volume == -20.0
    assert result["camilla_db"] == -20.0
    assert result["requested_db"] == 0.0
    assert result["volume_limit_db"] == -20.0
    volume, _ = send("spotify", 65535)
    assert volume == -20.0
    # Below the cap the mapping is untouched.
    volume, result = send("airplay", -15)
    assert volume == -25.0
    assert result["requested_db"] == -25.0

    # No verified apply: the bridge takes the most restrictive ceiling.
    status.unlink()
    volume, _ = send("airplay", 0)
    assert volume == speaker_profiles.FAILSAFE_VOLUME_LIMIT_DB


def test_network_sender_cannot_unmute_after_a_failed_speaker_switch(
    tmp_path: Path,
) -> None:
    """A session-start volume event must not lift the switcher's failure mute."""

    class Volume:
        def __init__(self) -> None:
            self.mute = True
            self.volume = -40.0

        def set_main_volume(self, value: float) -> None:
            self.volume = value

        def set_main_mute(self, value: bool) -> None:
            self.mute = value

    status = tmp_path / "speaker-profile-status.json"

    def send(argument):
        client = SimpleNamespace(volume=Volume())
        with (
            patch.object(
                volume_sync, "AUDIO_CONTROL_LOCK_PATH", tmp_path / "audio.lock"
            ),
            patch.object(volume_sync, "SPEAKER_STATUS_PATH", status),
            patch.object(volume_sync, "STATUS_PATH", tmp_path / "bridge-status.json"),
        ):
            result = volume_sync.set_source_volume(client, "airplay", argument)
        return client.volume, result

    status.write_text(
        '{"ok": false, "applied": "partymeh", "error": "start failed"}',
        encoding="utf-8",
    )
    volume, result = send(-15)
    assert volume.mute is True
    assert result["muted"] is True
    assert result["held_muted"] is True
    # Muting from the sender still works while the failure stands.
    volume, result = send(-144)
    assert volume.mute is True
    assert result["held_muted"] is False

    # After a verified apply the sender unmutes as before.
    status.write_text(
        '{"ok": true, "applied": "partymeh", "volume_limit_db": 0.0}',
        encoding="utf-8",
    )
    volume, result = send(-15)
    assert volume.mute is False
    assert result["held_muted"] is False

    # Setups without speaker profiles never write a status: no block.
    status.unlink()
    volume, _ = send(-15)
    assert volume.mute is False


def test_airplay_notify_callback_starts_without_deployment_helpers(
    tmp_path: Path,
) -> None:
    """The /usr/local callback copy must not import daemon-only modules: only
    the stdlib-only settings.py and cdsp_common.py are installed beside it for
    start-up."""
    callback = tmp_path / "airplay_volume_bridge.py"
    callback.write_bytes(SCRIPT.read_bytes())
    for helper in ("settings.py", "cdsp_common.py"):
        (tmp_path / helper).write_bytes((SCRIPT.parent / helper).read_bytes())
    result = subprocess.run(
        [sys.executable, str(callback)],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "usage: airplay_volume_bridge.py" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr


def test_playback_arbiter_keeps_first_receiver_until_it_stops(tmp_path: Path) -> None:
    active = tmp_path / "playback-active"
    services: list[tuple[str, bool]] = []
    arbiter = volume_sync.PlaybackArbiter()
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync, "_lms_request", return_value={}),
        patch.object(volume_sync.time, "sleep"),
        patch.object(
            volume_sync,
            "set_receiver_service",
            side_effect=lambda service, enabled: services.append((service, enabled)),
        ),
    ):
        assert arbiter.start("airplay")
        assert not arbiter.start("spotify")
        assert arbiter.owner == "airplay"
        assert active.read_text().strip() == "airplay-active"
        assert not arbiter.stop("spotify")
        assert arbiter.stop("airplay")
    assert services == [
        (volume_sync.SPOTIFY_SERVICE, False),
        (volume_sync.SPOTIFY_SERVICE, False),
        (volume_sync.SPOTIFY_SERVICE, True),
    ]
    assert not active.exists()


def test_playback_arbiter_recovers_active_airplay_from_dbus(tmp_path: Path) -> None:
    active = tmp_path / "playback-active"
    services: list[tuple[str, bool]] = []
    arbiter = volume_sync.PlaybackArbiter()
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync, "shairport_playback_active", return_value=True),
        patch.object(
            volume_sync,
            "set_receiver_service",
            side_effect=lambda service, enabled: services.append((service, enabled)),
        ),
    ):
        assert arbiter.recover() == "airplay"
    assert active.read_text().strip() == "airplay-active"
    assert services == [(volume_sync.SPOTIFY_SERVICE, False)]


def test_idle_recovery_restarts_a_receiver_left_stopped(tmp_path: Path) -> None:
    """A bridge restart mid-AirPlay never saw the session end; idle recovery
    must bring the stopped Spotify receiver back."""
    services: list[tuple[str, bool]] = []
    arbiter = volume_sync.PlaybackArbiter()
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", tmp_path / "playback-active"),
        patch.object(volume_sync, "shairport_playback_active", return_value=False),
        patch.object(volume_sync, "service_is_active", return_value=True),
        patch.object(
            volume_sync,
            "set_receiver_service",
            side_effect=lambda service, enabled: services.append((service, enabled)),
        ),
    ):
        assert arbiter.recover() is None
    assert services == [
        (volume_sync.AIRPLAY_SERVICE, True),
        (volume_sync.SPOTIFY_SERVICE, True),
    ]


class FakeSystemd:
    """Answer the bridge's systemctl calls for a given set of units."""

    def __init__(
        self,
        load_states: dict[str, str],
        query_failures: frozenset[str] = frozenset(),
        action_failures: frozenset[str] = frozenset(),
    ) -> None:
        self.load_states = load_states
        self.query_failures = query_failures
        self.action_failures = action_failures
        self.actions: list[tuple[str, str]] = []

    def __call__(self, command, **kwargs) -> subprocess.CompletedProcess[str]:
        if command[:4] == [volume_sync.SYSTEMCTL_BIN, "show", "-p", "LoadState"]:
            assert command[4] == "--value"
            unit = command[5]
            if unit in self.query_failures:
                return subprocess.CompletedProcess(command, 1, "Failed to connect to bus")
            return subprocess.CompletedProcess(
                command, 0, self.load_states.get(unit, "not-found") + "\n"
            )
        assert command[:3] == [volume_sync.SUDO_BIN, "-n", volume_sync.SYSTEMCTL_BIN]
        action, unit = command[3], command[4]
        self.actions.append((action, unit))
        if unit in self.action_failures or self.load_states.get(unit) == "masked":
            return subprocess.CompletedProcess(command, 1, f"Unit {unit} failed.")
        if self.load_states.get(unit, "not-found") == "not-found":
            return subprocess.CompletedProcess(command, 5, f"Unit {unit} not loaded.")
        return subprocess.CompletedProcess(command, 0, "")


def _arbiter_session_with_one_receiver(
    tmp_path: Path, installed: str, source: str
) -> list[tuple[str, str]]:
    systemd = FakeSystemd({installed: "loaded"})
    active = tmp_path / "playback-active"
    arbiter = volume_sync.PlaybackArbiter()
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync, "_lms_request", return_value={}),
        patch.object(volume_sync.time, "sleep"),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
    ):
        assert arbiter.start(source)
        assert arbiter.owner == source
        assert active.read_text().strip() == f"{source}-active"
        assert arbiter.stop(source)
    assert arbiter.owner is None
    assert not active.exists()
    return systemd.actions


def test_airplay_session_runs_without_spotify_installed(tmp_path: Path) -> None:
    actions = _arbiter_session_with_one_receiver(
        tmp_path, volume_sync.AIRPLAY_SERVICE, "airplay"
    )
    assert actions == []


def test_spotify_session_runs_without_airplay_installed(tmp_path: Path) -> None:
    actions = _arbiter_session_with_one_receiver(
        tmp_path, volume_sync.SPOTIFY_SERVICE, "spotify"
    )
    assert actions == []


def test_recovery_with_only_airplay_installed(tmp_path: Path) -> None:
    systemd = FakeSystemd({volume_sync.AIRPLAY_SERVICE: "loaded"})
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", tmp_path / "playback-active"),
        patch.object(volume_sync, "shairport_playback_active", return_value=True),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
    ):
        assert volume_sync.PlaybackArbiter().recover() == "airplay"
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", tmp_path / "playback-active"),
        patch.object(volume_sync, "shairport_playback_active", return_value=False),
        patch.object(volume_sync, "service_is_active", return_value=True),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
    ):
        assert volume_sync.PlaybackArbiter().recover() is None
    assert systemd.actions == [("start", volume_sync.AIRPLAY_SERVICE)]


def test_recovery_with_only_spotify_installed(tmp_path: Path) -> None:
    systemd = FakeSystemd({volume_sync.SPOTIFY_SERVICE: "loaded"})
    active = tmp_path / "playback-active"
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync, "shairport_playback_active", return_value=False),
        patch.object(
            volume_sync,
            "service_is_active",
            side_effect=lambda unit: unit == volume_sync.SPOTIFY_SERVICE,
        ),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
    ):
        assert volume_sync.PlaybackArbiter().recover() == "spotify"
    assert active.read_text().strip() == "spotify-active"
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync, "shairport_playback_active", return_value=False),
        patch.object(volume_sync, "service_is_active", return_value=False),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
    ):
        assert volume_sync.PlaybackArbiter().recover() is None
    assert systemd.actions == [("start", volume_sync.SPOTIFY_SERVICE)]


BOTH_RECEIVERS = {
    volume_sync.AIRPLAY_SERVICE: "loaded",
    volume_sync.SPOTIFY_SERVICE: "loaded",
}


@pytest.mark.parametrize(
    "systemd",
    [
        FakeSystemd({**BOTH_RECEIVERS, volume_sync.SPOTIFY_SERVICE: "masked"}),
        FakeSystemd(BOTH_RECEIVERS, query_failures=frozenset({volume_sync.SPOTIFY_SERVICE})),
        FakeSystemd(BOTH_RECEIVERS, action_failures=frozenset({volume_sync.SPOTIFY_SERVICE})),
    ],
    ids=["masked", "query-failure", "action-failure"],
)
def test_real_receiver_failures_still_raise(tmp_path: Path, systemd) -> None:
    active = tmp_path / "playback-active"
    with (
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
        pytest.raises(RuntimeError, match=volume_sync.SPOTIFY_SERVICE),
    ):
        volume_sync.set_receiver_service(volume_sync.SPOTIFY_SERVICE, True)

    arbiter = volume_sync.PlaybackArbiter()
    arbiter.owner = "airplay"
    active.write_text("airplay-active\n")
    with (
        patch.object(volume_sync, "AIRPLAY_ACTIVE_PATH", active),
        patch.object(volume_sync.subprocess, "run", side_effect=systemd),
        pytest.raises(RuntimeError, match=volume_sync.SPOTIFY_SERVICE),
    ):
        arbiter.stop("airplay")
    assert arbiter.owner == "airplay"
    assert active.read_text().strip() == "airplay-active"


def test_load_state_query_is_absolute_and_unprivileged() -> None:
    systemd = FakeSystemd({})
    with patch.object(volume_sync.subprocess, "run", side_effect=systemd) as run:
        volume_sync.set_receiver_service(volume_sync.SPOTIFY_SERVICE, False)
    command = run.call_args.args[0]
    assert command == [
        "/usr/bin/systemctl", "show", "-p", "LoadState", "--value",
        volume_sync.SPOTIFY_SERVICE,
    ]
    assert systemd.actions == []


if __name__ == "__main__":
    unittest.main()


def test_secure_socket_survives_a_missing_group_and_still_restricts_the_mode(
    tmp_path: Path, capsys
) -> None:
    """secure_socket runs outside run_daemon's try/except; it must not raise."""
    path = tmp_path / "input.sock"
    path.write_bytes(b"")
    path.chmod(0o666)
    with patch.object(
        volume_sync.grp, "getgrnam", side_effect=KeyError("no such group")
    ):
        volume_sync.secure_socket(path)
    assert path.stat().st_mode & 0o777 == 0o660
    assert "unavailable" in capsys.readouterr().err


def test_secure_socket_survives_a_denied_chown_without_widening_the_socket(
    tmp_path: Path, capsys
) -> None:
    path = tmp_path / "input.sock"
    path.write_bytes(b"")
    path.chmod(0o666)
    with (
        patch.object(volume_sync.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=0)),
        patch.object(volume_sync.os, "chown", side_effect=PermissionError("denied")),
    ):
        volume_sync.secure_socket(path)
    # Tightened before the chown is attempted, so a failure never leaves the
    # receiver socket world-writable.
    assert path.stat().st_mode & 0o777 == 0o660
    message = capsys.readouterr().err
    assert "AirPlay and Spotify callbacks" in message
