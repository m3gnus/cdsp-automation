from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPOSITORY = Path(__file__).resolve().parents[1]
INSTALLER = REPOSITORY / "install.sh"


class InstallerUnitTests(unittest.TestCase):
    def test_download_set_includes_complete_speaker_compiler(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("speaker_config.py speaker_xo.py", installer)

    def test_network_volume_install_covers_airplay_and_spotify(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("install_network_volume_sync", installer)
        self.assertIn("build_librespot_volume_sync.sh", installer)
        self.assertIn("librespot-v0.8.0-volume-sync.patch", installer)
        self.assertIn("SPOTIFY_ALSA_DEVICE", installer)

        builder = (REPOSITORY / "scripts" / "build_librespot_volume_sync.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("--features alsa-backend,native-tls", builder)
        self.assertIn("deployment_started=true", builder)
        self.assertIn("deployment_complete=true", builder)
        self.assertIn("CDSP_SPOTIFY_VOLUME_ACK_SOCKET", builder)

    def test_create_unit_enables_the_unit_and_creates_runtime_dir(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            unit_dir = root / "etc-systemd"
            home.mkdir()
            unit_dir.mkdir()
            log_path = root / "systemctl.log"

            command = f"""
set -euo pipefail
export HOME={home!s}
export USER=tester
export CDSP_AUTOMATION_SYSTEMD_UNIT_DIR={unit_dir!s}
source {INSTALLER!s}
systemctl() {{ printf '%s\\n' "$*" >> {log_path!s}; }}
sudo() {{
  if [[ "$1" == systemctl ]]; then
    shift
    systemctl "$@"
  else
    command "$@"
  fi
}}
create_unit "Source Switcher" source_switcher.py cdsp-source-switcher
"""
            subprocess.run(["bash", "-c", command], check=True, env=os.environ.copy())

            unit = (unit_dir / "cdsp-source-switcher.service").read_text(encoding="utf-8")
            self.assertIn("RuntimeDirectory=cdsp-source-switcher", unit)
            self.assertIn("RuntimeDirectoryPreserve=yes", unit)
            self.assertIn("WantedBy=multi-user.target", unit)
            # The switcher owns the audio-ready token, so an operator restart
            # of the engine must restart it too.  BindsTo would instead leave
            # the switcher stopped whenever the engine fails.
            self.assertIn("PartOf=camilladsp.service", unit)
            self.assertNotIn("BindsTo=", unit)

            calls = log_path.read_text(encoding="utf-8").splitlines()
            self.assertIn("daemon-reload", calls)
            self.assertIn("reenable cdsp-source-switcher.service", calls)
            self.assertIn("restart cdsp-source-switcher.service", calls)

    def test_update_refreshes_installed_airplay_callback_bundle(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        refresh = installer.split("refresh_installed_units()", 1)[1].split(
            "show_status()", 1
        )[0]
        self.assertIn("/usr/local/libexec/airplay_volume_bridge.py", refresh)
        self.assertIn(
            '"$SCRIPTS_DIR/speaker_profiles.py" "$SCRIPTS_DIR/audio_eq.py"', refresh
        )

    def test_state_storage_prepares_configured_lock_parents(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        storage = installer.split("ensure_audio_state_storage()", 1)[1].split(
            "create_unit()", 1
        )[0]

        self.assertIn('ensure_user_writable_dir "$STATE_DIR"', storage)
        # The switcher keeps no MOTU state on disk: the device's own state
        # push names its clock, and nothing coordinates a second client.
        self.assertNotIn("MOTU_CLOCK_STATE_PATH", installer)
        self.assertNotIn("motu_access", storage)

    def test_default_env_points_the_control_ui_at_the_installed_base_dir(self) -> None:
        """The UI unit has no User=, so it cannot resolve these from $HOME."""
        with tempfile.TemporaryDirectory() as directory:
            command = f"""
set -euo pipefail
export HOME={directory!s}
export CDSP_AUTOMATION_BASE_DIR={directory!s}/site
source {INSTALLER!s}
default_env
"""
            result = subprocess.run(
                ["bash", "-c", command],
                check=True,
                capture_output=True,
                text=True,
                env=os.environ.copy(),
            )
            rendered = result.stdout.splitlines()
            self.assertIn(f"CDSP_CONFIG_DIR={directory}/site/configs", rendered)

    def test_control_ui_unit_runs_web_ui_from_the_managed_venv(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        heredoc = installer.split("install_control_ui()", 1)[1].split(
            "install_iso226_engine()", 1
        )[0]
        self.assertIn(
            "ExecStart=$VENV_DIR/bin/python3 -u $SCRIPTS_DIR/web_ui.py", heredoc
        )
        self.assertIn("SyslogIdentifier=cdsp-control-ui", heredoc)
        self.assertIn("WantedBy=multi-user.target", heredoc)
        self.assertIn("cdsp-control-ui.service", heredoc)

    def test_control_ui_unit_shares_the_install_group_but_stays_root(self) -> None:
        """Group= alone keeps uid 0 and makes root-created locks group-usable."""
        installer = INSTALLER.read_text(encoding="utf-8")
        heredoc = installer.split("install_control_ui()", 1)[1].split(
            "install_iso226_engine()", 1
        )[0]
        self.assertIn("Group=$INSTALL_GROUP", heredoc)
        self.assertIn("UMask=0007", heredoc)
        self.assertNotIn("\nUser=", heredoc)
        self.assertIn('INSTALL_GROUP="$(/usr/bin/id -gn)"', installer)
        self.assertIn(
            'if [[ ! "$INSTALL_GROUP" =~ ^[a-zA-Z0-9._-]+$ ]]; then', installer
        )

    def test_default_env_publishes_the_control_ui_exposure_keys(self) -> None:
        """0.0.0.0 stays the default so an upgrade cannot take the UI away."""
        with tempfile.TemporaryDirectory() as directory:
            command = f"""
set -euo pipefail
export HOME={directory!s}
export CDSP_AUTOMATION_BASE_DIR={directory!s}/site
source {INSTALLER!s}
default_env
"""
            result = subprocess.run(
                ["bash", "-c", command],
                check=True,
                capture_output=True,
                text=True,
                env=os.environ.copy(),
            )
            rendered = result.stdout.splitlines()
            self.assertIn("INSTALLATION_UI_HOST=0.0.0.0", rendered)
            self.assertIn("INSTALLATION_UI_PORT=8088", rendered)
            # Empty means "unauthenticated", i.e. exactly the old behaviour.
            self.assertIn("INSTALLATION_UI_TOKEN=", rendered)

    def test_control_ui_bind_address_reads_the_env_and_falls_back_to_any(self) -> None:
        """An env file written before these keys existed still yields 0.0.0.0."""
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory) / "site"
            site.mkdir()
            env_file = site / "cdsp-automation.env"
            env_file.write_text("CDSP_HOST=127.0.0.1\n", encoding="utf-8")
            command = f"""
set -euo pipefail
export HOME={directory!s}
export CDSP_AUTOMATION_BASE_DIR={site!s}
source {INSTALLER!s}
echo "fallback=$(control_ui_bind_host):$(control_ui_bind_port)"
printf 'INSTALLATION_UI_HOST=127.0.0.1\\nINSTALLATION_UI_PORT=9000\\n' >> {env_file!s}
echo "configured=$(control_ui_bind_host):$(control_ui_bind_port)"
"""
            result = subprocess.run(
                ["bash", "-c", command],
                check=True,
                capture_output=True,
                text=True,
                env=os.environ.copy(),
            )
            self.assertIn("fallback=0.0.0.0:8088", result.stdout)
            self.assertIn("configured=127.0.0.1:9000", result.stdout)

    def test_control_ui_unit_leaves_the_bind_address_to_the_env_file(self) -> None:
        """An Environment= line would shadow the operator's INSTALLATION_UI_HOST."""
        installer = INSTALLER.read_text(encoding="utf-8")
        heredoc = installer.split("install_control_ui()", 1)[1].split(
            "install_iso226_engine()", 1
        )[0]
        self.assertIn("EnvironmentFile=-$ENV_FILE", heredoc)
        self.assertNotIn("Environment=INSTALLATION_UI_HOST=", heredoc)
        self.assertNotIn("Environment=INSTALLATION_UI_PORT=", heredoc)
        self.assertNotIn("Environment=INSTALLATION_UI_TOKEN=", heredoc)

    # `read -p` prints nothing when stdin is a pipe, so the rendered prompts are
    # captured by standing in for confirm_action and echoing what it was asked.
    _GATE_HARNESS = """
set -euo pipefail
export HOME={home}
export CDSP_AUTOMATION_BASE_DIR={site}
source {installer}
GATE_ANSWERS=({answers})
GATE_ASKED=0
confirm_action() {{
  echo "ASK: $1"
  local answer="${{GATE_ANSWERS[$GATE_ASKED]}}"
  GATE_ASKED=$((GATE_ASKED + 1))
  [[ "$answer" == y ]]
}}
if confirm_control_ui_exposure; then echo GATE=ACTED; else echo GATE=CANCELLED; fi
"""

    def _run_control_ui_gate(
        self, env_contents: str, answers: str
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        site = Path(directory) / "site"
        site.mkdir()
        env_file = site / "cdsp-automation.env"
        env_file.write_text(env_contents, encoding="utf-8")
        command = self._GATE_HARNESS.format(
            home=directory, site=str(site), installer=str(INSTALLER), answers=answers
        )
        result = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result, env_file

    def test_control_ui_gate_names_the_bind_address_and_offers_loopback(self) -> None:
        """Menu option 12 states the exposure, and Yes to the first ask moves
        the UI onto loopback before the install question is even put."""
        result, env_file = self._run_control_ui_gate(
            "INSTALLATION_UI_HOST=0.0.0.0\n", "y y"
        )
        self.assertIn("It will bind to 0.0.0.0:8088", result.stdout)
        self.assertIn("has no authentication", result.stdout)
        self.assertIn(
            "ASK: Bind it to 127.0.0.1 instead (loopback only, reach it over an"
            " SSH tunnel)?",
            result.stdout,
        )
        self.assertIn(
            "ASK: Install a root web server on 127.0.0.1:8088 (loopback only,"
            " unauthenticated)?",
            result.stdout,
        )
        self.assertIn("GATE=ACTED", result.stdout)
        self.assertIn(
            "INSTALLATION_UI_HOST=127.0.0.1",
            env_file.read_text(encoding="utf-8").splitlines(),
        )

    def test_control_ui_gate_keeps_the_lan_default_when_loopback_is_declined(
        self,
    ) -> None:
        """Declining both questions changes nothing about an existing install."""
        contents = "INSTALLATION_UI_HOST=0.0.0.0\nINSTALLATION_UI_TOKEN=s3cret\n"
        result, env_file = self._run_control_ui_gate(contents, "n n")
        self.assertIn(
            "ASK: Install a root web server on 0.0.0.0:8088 (every interface,"
            " a shared secret is required)?",
            result.stdout,
        )
        self.assertIn("GATE=CANCELLED", result.stdout)
        self.assertEqual(contents, env_file.read_text(encoding="utf-8"))

    def test_state_storage_claims_the_shared_locks(self) -> None:
        """Lazy creation never chowns, so a fresh install claims these up front."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            state = root / "state"
            etc = root / "etc"
            base.mkdir()
            log_path = root / "sudo.log"
            # sudo is unavailable here: run the command directly, drop the
            # ownership flags only root can honour, and record the chown so its
            # arguments are still asserted.
            command = f"""
set -euo pipefail
export HOME={root!s}
export CDSP_AUTOMATION_BASE_DIR={base!s}
source {INSTALLER!s}
STATE_DIR={state!s}
SITE_CONFIG_DIR={etc!s}
sudo() {{
  local args=()
  case "$1" in
    chown) shift; printf 'chown %s\\n' "$*" >> {log_path!s} ;;
    -u) shift 2; command "$@" ;;
    install)
      shift
      while [[ $# -gt 0 ]]; do
        case "$1" in
          -o|-g) shift 2 ;;
          *) args+=("$1"); shift ;;
        esac
      done
      command install "${{args[@]}}"
      ;;
    *) command "$@" ;;
  esac
}}
ensure_audio_state_storage
"""
            subprocess.run(["bash", "-c", command], check=True, env=os.environ.copy())

            identity = subprocess.run(
                ["/usr/bin/id", "-un"], capture_output=True, text=True, check=True
            ).stdout.strip()
            group = subprocess.run(
                ["/usr/bin/id", "-gn"], capture_output=True, text=True, check=True
            ).stdout.strip()
            chowned = log_path.read_text(encoding="utf-8").splitlines()
            for lock in (
                state / "audio-eq.json.lock",
                state / "audio-control.lock",
                state / "speaker-selection.json.lock",
            ):
                self.assertTrue(lock.is_file(), lock)
                self.assertEqual(lock.stat().st_mode & 0o777, 0o660)
                self.assertIn(f"chown {identity}:{group} {lock}", chowned)
            # The EQ safety net's directory is prepared like its siblings, so a
            # fresh install never depends on the root UI creating it.
            self.assertTrue((state / "audio-eq-backups").is_dir())

    def _run(
        self, body: str, *, env: dict[str, str] | None = None, stdin: str = ""
    ) -> str:
        """Source the installer and run `body`, returning one ordered stream."""
        environment = os.environ.copy()
        environment.update(env or {})
        result = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\nsource {INSTALLER!s}\n{body}"],
            # A pipe, never the caller's terminal: a `read` the body reaches
            # must end in EOF rather than waiting for whoever ran the suite.
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=environment,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def test_install_all_skips_an_incompatible_engine_and_installs_the_rest(
        self,
    ) -> None:
        """Status 3 means "this engine cannot be replaced here", not a failure."""
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "steps.log"
            output = self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$1" >> {log!s}; }}',
                        "prepare_install() { record prepare; }",
                        "install_trigger() { record trigger; }",
                        "install_source_switcher() { record switcher; }",
                        "install_remote() { record remote; }",
                        "install_airplay_volume_bridge() { record airplay; }",
                        "install_spotify_volume_sync() { record spotify; }",
                        "install_iso226_engine() { record engine; return 3; }",
                        "install_all",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            steps = log.read_text(encoding="utf-8").split()
            self.assertEqual(
                steps,
                [
                    "prepare",
                    "trigger",
                    "switcher",
                    "remote",
                    "airplay",
                    "spotify",
                    "engine",
                ],
            )
            self.assertIn("ISO 226 loudness engine: SKIPPED", output)
            self.assertIn("1 skipped or failed component(s)", output)

    def test_install_all_reports_a_failed_engine_build_without_aborting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "steps.log"
            output = self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$1" >> {log!s}; }}',
                        "prepare_install() { record prepare; }",
                        "install_trigger() { record trigger; }",
                        "install_source_switcher() { :; }",
                        "install_remote() { :; }",
                        "install_airplay_volume_bridge() { return 1; }",
                        "install_spotify_volume_sync() { :; }",
                        "install_iso226_engine() { return 1; }",
                        "install_all",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            self.assertIn("trigger", log.read_text(encoding="utf-8"))
            self.assertIn("AirPlay volume bridge: FAILED", output)
            self.assertIn("ISO 226 loudness engine: FAILED", output)
            self.assertIn("2 skipped or failed component(s)", output)

    def test_uninstall_all_runs_the_engine_helper_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            scripts = base / "scripts"
            scripts.mkdir(parents=True)
            seen = root / "helper.log"
            helper = scripts / "build_camilladsp_iso226.sh"
            helper.write_text(
                f'#!/bin/bash\nprintf "%s\\n" "$1" >> {seen!s}\n',
                encoding="utf-8",
            )
            helper.chmod(0o755)

            self._run(
                "\n".join(
                    [
                        "systemctl() { :; }",
                        'sudo() { if [[ "$1" == systemctl ]]; then shift; systemctl "$@"; fi; }',
                        "remove_unit_file() { :; }",
                        f"SCRIPTS_DIR={scripts!s}",
                        f"SHAIRPORT_CONFIG={root!s}/absent.conf",
                        "uninstall_all",
                    ]
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )

            self.assertEqual(seen.read_text(encoding="utf-8").strip(), "--uninstall")

    # --- Directory ownership uses the primary group, not the username -------

    def test_state_directory_is_created_with_the_primary_group(self) -> None:
        """A user whose primary group is not named after them still gets it."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "sudo.log"
            self._run(
                "\n".join(
                    [
                        "INSTALL_USER=alice",
                        "INSTALL_GROUP=audiousers",
                        f'sudo() {{ printf "%s\\n" "$*" >> {log!s}; }}',
                        f"ensure_user_writable_dir {root!s}/fresh",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            calls = log.read_text(encoding="utf-8")
            self.assertIn(
                f"install -d -m 0750 -o alice -g audiousers {root!s}/fresh", calls
            )
            self.assertNotIn("-g alice", calls)

    def test_volume_sync_marker_directory_uses_the_primary_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = root / "build"
            build.mkdir()
            log = root / "sudo.log"
            builder = REPOSITORY / "scripts" / "build_librespot_volume_sync.sh"
            command = f"""
set -euo pipefail
export CDSP_AUTOMATION_LIBRESPOT_MARKER={root!s}/state/marker.sha256
source {builder!s}
id() {{ case "$1" in -un) echo alice ;; -gn) echo "$FAKE_GROUP" ;; esac; }}
sudo() {{ printf '%s\\n' "$*" >> {log!s}; }}
BUILD_DIR={build!s}
FAKE_GROUP=audiousers
write_marker digest
FAKE_GROUP='bad group'
if write_marker digest; then echo UNSAFE-ACCEPTED; fi
"""
            result = subprocess.run(
                ["bash", "-c", command],
                capture_output=True,
                text=True,
                env=os.environ.copy(),
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("UNSAFE-ACCEPTED", result.stdout)
            self.assertIn("safe primary group", result.stderr)
            calls = log.read_text(encoding="utf-8").splitlines()
            self.assertIn(
                f"install -d -m 0750 -o alice -g audiousers {root!s}/state", calls
            )
            # The unsafe group never reaches sudo.
            self.assertEqual(sum("install -d" in call for call in calls), 1)

    # --- The engine smoke-test uses the configured CamillaDSP directory ------

    def _run_engine_builder(
        self, env_contents: str, status: int = 0
    ) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            scripts = base / "scripts"
            scripts.mkdir(parents=True)
            (base / "cdsp-automation.env").write_text(env_contents, encoding="utf-8")
            seen = root / "builder.log"
            helper = scripts / "build_camilladsp_iso226.sh"
            helper.write_text(
                "#!/bin/bash\n"
                f'printf "%s\\n" "${{CDSP_CONFIG_DIR-<unset>}}" "$#" >> {seen!s}\n'
                f"exit {status}\n",
                encoding="utf-8",
            )
            helper.chmod(0o755)
            output = self._run(
                "\n".join(
                    [
                        "unset CDSP_CONFIG_DIR",
                        "systemctl() { :; }",
                        f"SCRIPTS_DIR={scripts!s}",
                        "status=0",
                        "install_iso226_engine || status=$?",
                        'echo "STATUS=$status"',
                    ]
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )
            return output, seen.read_text(encoding="utf-8")

    def test_engine_builder_receives_a_config_dir_with_spaces_intact(self) -> None:
        output, seen = self._run_engine_builder(
            "CDSP_CONFIG_DIR=/srv/camilla dsp/my configs\n"
        )
        self.assertEqual(seen.splitlines(), ["/srv/camilla dsp/my configs", "1"])
        self.assertIn("STATUS=0", output)

    def test_engine_builder_keeps_its_default_when_config_dir_is_unset(self) -> None:
        for contents in ("", "CDSP_CONFIG_DIR=\n"):
            output, seen = self._run_engine_builder(contents)
            self.assertEqual(seen.splitlines(), ["<unset>", "1"], contents)
            self.assertIn("STATUS=0", output)

    def test_engine_builder_skip_status_still_propagates(self) -> None:
        output, _ = self._run_engine_builder(
            "CDSP_CONFIG_DIR=/srv/configs\n", status=3
        )
        self.assertIn("STATUS=3", output)
        self.assertIn("see the README prerequisite", output)

    # --- The source switcher is a dependency, not a sibling ------------------
    # Only the switcher writes the audio-ready token that permits an unmute,
    # and only the switcher applies a persisted tone/EQ edit.  So a remote, a
    # volume bridge or a web UI installed without it would never be able to
    # unmute and its tone edits would go nowhere.  The installer resolves that
    # rather than shipping the broken combination, and says so.

    def test_remote_only_install_installs_the_switcher_it_depends_on(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "steps.log"
            output = self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$1" >> {log!s}; }}',
                        "getent() { return 1; }",
                        "set_env_value() { :; }",
                        "install_remote_sudoers() { record remote-sudoers; }",
                        'create_unit() { record "unit:$3"; }',
                        "install_source_switcher() { record switcher; }",
                        "reset_install_notes",
                        "install_remote",
                        "print_install_summary",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
                # The remote's own device-name prompt; the default is taken.
                stdin="\n",
            )
            steps = log.read_text(encoding="utf-8").split()
            # The dependency is satisfied before the remote's own unit starts.
            self.assertEqual(
                steps, ["switcher", "remote-sudoers", "unit:cdsp-remote"]
            )
            self.assertIn("REQUIRED DEPENDENCY: Remote Control", output)
            self.assertIn(
                "Also installed, because the components you chose require it:", output
            )
            self.assertIn(
                "Source Switcher: installed because Remote Control requires it", output
            )

    def test_dependency_explains_the_ceiling_and_tone_consequences_to_the_operator(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = self._run(
                "\n".join(
                    [
                        "install_source_switcher() { :; }",
                        "reset_install_notes",
                        'ensure_source_switcher "Web control UI"',
                        "print_install_summary",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            self.assertIn("persisted Bass/Treble/EQ and speaker", output)
            self.assertIn("fail-safe ceiling", output)
            # Installing the switcher is not the same as configuring it.
            self.assertIn("give it its source configs", output)
            # A pulled-in dependency is not a skipped or failed component.
            self.assertIn("All requested components installed.", output)
            self.assertNotIn("skipped or failed component(s)", output)

    def test_an_already_installed_switcher_is_not_reinstalled_by_a_dependent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "steps.log"
            output = self._run(
                "\n".join(
                    [
                        # Every queried unit is reported installed.
                        'systemctl() { echo "$3 enabled"; }',
                        f'install_source_switcher() {{ printf "switcher\\n" >> {log!s}; }}',
                        "reset_install_notes",
                        'ensure_source_switcher "Remote Control"',
                        "print_install_summary",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            self.assertFalse(log.exists(), "an installed switcher was reinstalled")
            self.assertNotIn("REQUIRED DEPENDENCY", output)
            self.assertNotIn("Also installed", output)

    def test_install_all_is_unchanged_and_needs_no_dependency_rescue(self) -> None:
        """Option 1 already installs the switcher, so nothing extra happens."""
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "steps.log"
            output = self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$1" >> {log!s}; }}',
                        "prepare_install() { record prepare; }",
                        "install_trigger() { record trigger; }",
                        "install_source_switcher() { record switcher; "
                        "SOURCE_SWITCHER_INSTALLED_THIS_RUN=1; }",
                        'install_remote() { ensure_source_switcher "Remote Control"; '
                        "record remote; }",
                        "install_airplay_volume_bridge() { "
                        'ensure_source_switcher "AirPlay/Spotify volume bridge"; '
                        "record airplay; }",
                        "install_spotify_volume_sync() { record spotify; }",
                        "install_iso226_engine() { record engine; }",
                        "install_all",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            self.assertEqual(
                log.read_text(encoding="utf-8").split(),
                [
                    "prepare",
                    "trigger",
                    "switcher",
                    "remote",
                    "airplay",
                    "spotify",
                    "engine",
                ],
            )
            self.assertNotIn("REQUIRED DEPENDENCY", output)
            self.assertNotIn("Also installed", output)
            self.assertIn("All requested components installed.", output)

    def test_dependent_menu_entries_name_the_switcher_and_print_a_summary(
        self,
    ) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        dispatch = installer.split('read -r -p "Enter your choice: "', 1)[1]
        # Options 5 and 11 can now pull a component in, so they gained the
        # summary that already closed options 1, 2 and 8.
        self.assertIn(
            "5) reset_install_notes; prepare_install; install_remote; "
            "print_install_summary ;;",
            dispatch,
        )
        self.assertIn(
            "install_control_ui; print_install_summary;",
            dispatch,
        )
        menu = self._run("print_menu")
        self.assertIn("Options 5, 8 and 11 also install option 4", menu)
        self.assertIn("applies tone/EQ and speaker changes", menu)
        # Every dependent routes through the one helper.
        for component in (
            "install_remote()",
            "install_airplay_volume_bridge()",
            "install_control_ui()",
        ):
            body = installer.split(component, 1)[1].split("\n}\n", 1)[0]
            self.assertIn("ensure_source_switcher", body, component)

    def test_docs_no_longer_claim_the_unmuting_components_stand_alone(self) -> None:
        readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        technical = (REPOSITORY / "TECHNICAL.md").read_text(encoding="utf-8")
        self.assertNotIn(
            "Install **Remote Control** by itself for volume, mute", readme
        )
        self.assertNotIn("designed to work together or independently", technical)
        for text, label in ((readme, "README"), (technical, "TECHNICAL")):
            self.assertNotIn("audio-ready token", text, label)
        self.assertIn("each require **Source Switcher**", readme)
        self.assertIn("Each requires the Source Switcher", technical)

    def test_summary_notes_do_not_leak_between_menu_actions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = self._run(
                "\n".join(
                    [
                        "prepare_install() { :; }",
                        "install_trigger() { :; }",
                        "install_source_switcher() { :; }",
                        "install_remote() { :; }",
                        "install_airplay_volume_bridge() { :; }",
                        'install_spotify_volume_sync() { note_skip "Spotify volume sync: SKIPPED (no raspotify)"; }',
                        "install_iso226_engine() { :; }",
                        "install_network_volume_sync",
                        'echo "--- second action ---"',
                        "install_spotify_volume_sync() { :; }",
                        "install_all",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            first, second = output.split("--- second action ---", 1)
            self.assertIn("Spotify volume sync: SKIPPED", first)
            self.assertNotIn("Spotify volume sync: SKIPPED", second)
            self.assertIn("All requested components installed.", second)

    def test_update_never_rebuilds_or_restarts_the_running_engine(self) -> None:
        """A routine update must not replace the live CamillaDSP binary."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            (base / ".venv" / "bin").mkdir(parents=True)
            capability = root / "iso226-engine.json"
            capability.write_text("{}", encoding="utf-8")
            log = root / "calls.log"
            (base / ".venv" / "bin" / "activate").write_text(
                f'pip() {{ printf "pip %s\\n" "$*" >> {log!s}; }}\n'
                "python3() { cat >/dev/null; }\n"
                "deactivate() { :; }\n",
                encoding="utf-8",
            )

            output = self._run(
                "\n".join(
                    [
                        f"STATE_DIR={root!s}",
                        f'systemctl() {{ printf "systemctl %s\\n" "$*" >> {log!s}; }}',
                        'sudo() { if [[ "$1" == systemctl ]]; then shift; systemctl "$@"; fi; }',
                        "download_scripts() { :; }",
                        "ensure_audio_state_storage() { :; }",
                        "ensure_venv() { :; }",
                        f'install_iso226_engine() {{ printf "ENGINE-REBUILT\\n" >> {log!s}; }}',
                        f'refresh_installed_units() {{ printf "refresh\\n" >> {log!s}; }}',
                        "update_utilities",
                    ]
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )
            calls = log.read_text(encoding="utf-8")
            self.assertNotIn("ENGINE-REBUILT", calls)
            self.assertNotIn("restart camilladsp", calls)
            self.assertNotIn("build_camilladsp_iso226", calls)
            self.assertIn("refresh", calls)
            self.assertIn("left running untouched", output)
            self.assertIn("menu option 9", output)

    PYCAMILLADSP_PIN = (
        "git+https://github.com/HEnquist/pycamilladsp.git"
        "@fdc0d163e02dd73206a493402b43c83502ad83d7"
    )

    def _pip_venv(
        self,
        root: Path,
        log: Path,
        *,
        pip_fails: bool = False,
        verify_fails: bool = False,
    ) -> Path:
        """A stub venv whose pip and python3 only record their calls."""
        base = root / "site"
        (base / ".venv" / "bin").mkdir(parents=True)
        pip_status = (
            'if [[ "$*" == *pycamilladsp* ]]; then return 1; fi; ' if pip_fails else ""
        )
        verify_status = "return 1; " if verify_fails else ""
        (base / ".venv" / "bin" / "activate").write_text(
            f'pip() {{ printf "pip %s\\n" "$*" >> {log!s}; {pip_status}return 0; }}\n'
            f'python3() {{ cat >/dev/null; printf "verify %s\\n" "$*" >> {log!s}; '
            f"{verify_status}}}\n"
            "deactivate() { :; }\n",
            encoding="utf-8",
        )
        return base

    def _update_stubs(self, root: Path, log: Path) -> list[str]:
        return [
            f"STATE_DIR={root!s}",
            "download_scripts() { :; }",
            "ensure_audio_state_storage() { :; }",
            "ensure_venv() { :; }",
            "audit_operator_volume_limits() { :; }",
            "source_switcher_present() { return 1; }",
            "print_install_summary() { :; }",
            f'refresh_installed_units() {{ printf "refresh\\n" >> {log!s}; }}',
        ]

    def test_both_install_paths_install_the_same_pinned_pycamilladsp(self) -> None:
        """Install and update pin one tested commit, never upstream HEAD."""
        installer = INSTALLER.read_text(encoding="utf-8")
        self.assertEqual(installer.count("pycamilladsp.git"), 1)
        for function in ("install_dependencies", "update_utilities"):
            body = installer.split(f"{function}() {{", 1)[1].split("\n}", 1)[0]
            self.assertIn("if ! install_pycamilladsp; then", body, function)

        pinned = []
        for action in ("install_dependencies", "update_utilities"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                log = root / "calls.log"
                base = self._pip_venv(root, log)
                self._run(
                    "\n".join(
                        self._update_stubs(root, log)
                        + [
                            "sudo() { :; }",
                            'rustc() { echo "rustc 1.90.0"; }',
                            "curl() { return 1; }",
                            action,
                        ]
                    ),
                    env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
                )
                calls = log.read_text(encoding="utf-8").splitlines()
                installs = [c for c in calls if "pycamilladsp" in c]
                self.assertEqual(len(installs), 1, calls)
                # A venv installed from HEAD must really move to the pin.
                self.assertIn("--force-reinstall", installs[0])
                self.assertIn("--no-deps", installs[0])
                self.assertIn(
                    "verify - fdc0d163e02dd73206a493402b43c83502ad83d7", calls
                )
                pinned.append(installs[0].split()[-1])
        self.assertEqual(pinned, [self.PYCAMILLADSP_PIN] * 2)

    def test_failed_pycamilladsp_install_stops_update_before_unit_refresh(
        self,
    ) -> None:
        """Even on the left of `||`, where set -e is off, no service restarts."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "calls.log"
            base = self._pip_venv(root, log, pip_fails=True)
            output = self._run(
                "\n".join(
                    self._update_stubs(root, log)
                    + ['update_utilities || echo "status=$?"']
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )
            calls = log.read_text(encoding="utf-8")
            self.assertNotIn("refresh", calls)
            self.assertNotIn("verify", calls)
            self.assertIn("status=1", output)
            self.assertIn("could not install pycamilladsp", output)
            self.assertIn("before any service was restarted", output)

    def test_unpinned_pycamilladsp_stops_update_before_unit_refresh(self) -> None:
        """pip succeeded but the venv does not record the pinned commit."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "calls.log"
            base = self._pip_venv(root, log, verify_fails=True)
            output = self._run(
                "\n".join(
                    self._update_stubs(root, log)
                    + ['update_utilities || echo "status=$?"']
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )
            self.assertNotIn("refresh", log.read_text(encoding="utf-8"))
            self.assertIn("status=1", output)
            self.assertIn("did not end up at commit", output)

    def test_dependencies_install_no_compiler_or_rust_toolchain(self) -> None:
        """The patched engines arrive prebuilt; a Pi never compiles Rust."""
        installer = INSTALLER.read_text(encoding="utf-8")
        body = installer.split("install_dependencies() {", 1)[1].split("\n}", 1)[0]
        for needle in ("cargo", "rustup", "rustc", "build-essential", "-dev"):
            self.assertNotIn(needle, body, needle)
        self.assertNotIn("sh.rustup.rs", installer)

    def test_spotify_sync_skips_loudly_when_raspotify_is_absent(self) -> None:
        """No unit means no clone, no cargo, and no aborted installer."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sentinel = root / "built"
            builder = root / "build_librespot_volume_sync.sh"
            builder.write_text(
                f"#!/bin/bash\ntouch {sentinel!s}\n", encoding="utf-8"
            )
            builder.chmod(0o755)
            output = self._run(
                "\n".join(
                    [
                        "systemctl() { return 0; }",
                        f"SCRIPTS_DIR={root!s}",
                        "install_spotify_volume_sync",
                        'echo "status=$?"',
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            self.assertIn("Spotify volume sync: SKIPPED", output)
            self.assertIn("re-run menu option 8", output)
            self.assertIn("status=0", output)
            self.assertFalse(sentinel.exists())

    def test_update_path_refreshes_installed_units_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            base.mkdir()
            dropin_dir = root / "raspotify.service.d"
            dropin_dir.mkdir()
            (dropin_dir / "cdsp-volume-sync.conf").write_text(
                "ExecStart=/usr/local/bin/librespot-cdsp\n", encoding="utf-8"
            )
            log = root / "order.log"

            self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$1" >> {log!s}; }}',
                        # Every managed unit is reported installed.
                        "systemctl() { echo \"$3 enabled\"; }",
                        "sudo() { :; }",
                        "create_unit() { record \"unit:$3\"; }",
                        "install_remote_sudoers() { record remote-sudoers; }",
                        "install_receiver_sudoers() { record receiver-sudoers; }",
                        "configure_shairport_bridge() { record shairport; }",
                        "install_spotify_volume_sync() { record spotify; }",
                        "install_control_ui() { record ui; }",
                        "refresh_installed_units",
                    ]
                ),
                env={
                    "HOME": str(root),
                    "CDSP_AUTOMATION_BASE_DIR": str(base),
                    "CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR": str(dropin_dir),
                },
            )
            steps = log.read_text(encoding="utf-8").split()
            self.assertEqual(
                steps,
                [
                    "unit:cdsp-trigger",
                    "unit:cdsp-source-switcher",
                    "receiver-sudoers",
                    "unit:airplay-volume-bridge",
                    "shairport",
                    "remote-sudoers",
                    "unit:cdsp-remote",
                    "spotify",
                    "ui",
                ],
            )

    def test_update_retires_the_old_motu_clock_sync_service(self) -> None:
        """The switcher is now the MOTU's only client: an update on a Pi that
        still runs cdsp-motu-sync stops, disables and removes it first."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit_dir = root / "units"
            scripts = root / "site" / "scripts"
            for path in (unit_dir, scripts):
                path.mkdir(parents=True)
            (unit_dir / "cdsp-motu-sync.service").write_text("[Unit]\n", encoding="utf-8")
            for stale in ("clock_sync.py", "motu_access.py", "source_switcher.py"):
                (scripts / stale).write_text("", encoding="utf-8")
            log = root / "calls.log"
            self._run(
                "\n".join(
                    [
                        f'record() {{ printf "%s\\n" "$*" >> {log!s}; }}',
                        "systemctl() { :; }",
                        'sudo() { if [[ "$1" == rm ]]; then command "$@"; '
                        'else record "$@"; fi; }',
                        'create_unit() { record "unit:$3"; }',
                        "refresh_installed_units",
                    ]
                ),
                env={
                    "HOME": str(root),
                    "CDSP_AUTOMATION_BASE_DIR": str(root / "site"),
                    "CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir),
                },
            )
            calls = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                calls[:3],
                [
                    "systemctl stop cdsp-motu-sync.service",
                    "systemctl disable cdsp-motu-sync.service",
                    "systemctl daemon-reload",
                ],
            )
            self.assertFalse((unit_dir / "cdsp-motu-sync.service").exists())
            self.assertFalse((scripts / "clock_sync.py").exists())
            self.assertFalse((scripts / "motu_access.py").exists())
            self.assertTrue((scripts / "source_switcher.py").exists())
        installer = INSTALLER.read_text(encoding="utf-8")
        sudoers = installer.split("install_remote_sudoers() {", 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("motu", sudoers)
        self.assertNotIn("cdsp-motu-sync", installer.split("CDSP_SERVICES=(", 1)[1].split(")", 1)[0])

    def test_refresh_rebuilds_spotify_sync_from_the_installed_dropin(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        refresh = installer.split("refresh_installed_units()", 1)[1].split(
            "show_status()", 1
        )[0]
        self.assertIn(
            '[[ -f "$SPOTIFY_DROPIN_PATH" ]]', refresh
        )
        # Exact names only: no glob may claim an administrator's own drop-in.
        self.assertNotIn("*volume-sync.conf", installer)

    def test_receiver_sudoers_authorizes_only_the_four_receiver_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sudoers = Path(directory) / "sudoers.d"
            sudoers.mkdir()
            tools = Path(directory) / "bin"
            tools.mkdir()
            systemctl = tools / "systemctl"
            visudo = tools / "visudo"
            for tool in (systemctl, visudo):
                tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tool.chmod(0o755)

            self._run(
                "sudo() { command \"$@\"; }\ninstall_receiver_sudoers\ninstall_remote_sudoers",
                env={
                    "HOME": directory,
                    "CDSP_AUTOMATION_BASE_DIR": directory,
                    "CDSP_AUTOMATION_SUDOERS_DIR": str(sudoers),
                    "CDSP_AUTOMATION_SYSTEMCTL_BIN": str(systemctl),
                    "CDSP_AUTOMATION_VISUDO_BIN": str(visudo),
                },
            )
            receivers = (sudoers / "cdsp-automation-receivers").read_text(
                encoding="utf-8"
            )
            remote = (sudoers / "cdsp-automation").read_text(encoding="utf-8")
            rule = receivers.strip().splitlines()[-1]
            commands = [
                item.strip()
                for item in rule.split("NOPASSWD:", 1)[1].split(",")
            ]
            self.assertEqual(
                commands,
                [
                    f"{systemctl} start shairport-sync.service",
                    f"{systemctl} stop shairport-sync.service",
                    f"{systemctl} start raspotify.service",
                    f"{systemctl} stop raspotify.service",
                ],
            )
            self.assertNotIn("poweroff", receivers)
            # The four move out of the remote file rather than being duplicated.
            self.assertNotIn("shairport-sync.service", remote)
            self.assertNotIn("raspotify.service", remote)
            self.assertIn("poweroff", remote)
            self.assertIn("restart camilladsp.service", remote)

    def test_airplay_install_authorizes_receivers_before_starting_the_bridge(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "order.log"
            self._run(
                "\n".join(
                    [
                        "sudo() { :; }",
                        f'install_source_switcher() {{ printf "switcher\\n" >> {log!s}; }}',
                        f'install_receiver_sudoers() {{ printf "sudoers\\n" >> {log!s}; }}',
                        f'create_unit() {{ printf "unit\\n" >> {log!s}; }}',
                        f'configure_shairport_bridge() {{ printf "shairport\\n" >> {log!s}; }}',
                        "install_airplay_volume_bridge",
                    ]
                ),
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": directory},
            )
            # The switcher the bridge depends on for its unmute permission comes
            # first, then the bridge's own three steps in their previous order.
            self.assertEqual(
                log.read_text(encoding="utf-8").split(),
                ["switcher", "sudoers", "unit", "shairport"],
            )

    def test_refresh_writes_receiver_authorization_before_narrowing_the_remote_file(
        self,
    ) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        refresh = installer.split("refresh_installed_units()", 1)[1].split(
            "show_status()", 1
        )[0]
        self.assertLess(
            refresh.index("install_receiver_sudoers"),
            refresh.index("install_remote_sudoers"),
        )

    def test_bridge_unit_carries_the_audio_supplementary_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            unit_dir = root / "units"
            base.mkdir()
            unit_dir.mkdir()
            body = "\n".join(
                [
                    "systemctl() { :; }",
                    'sudo() { if [[ "$1" == install ]]; then command "$@"; fi; }',
                    "getent() { [[ \"$2\" == audio ]]; }",
                    "create_unit 'AirPlay Volume Bridge' airplay_volume_bridge.py airplay-volume-bridge --daemon",
                ]
            )
            environment = {
                "HOME": str(root),
                "CDSP_AUTOMATION_BASE_DIR": str(base),
                "CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir),
            }
            self._run(body, env=environment)
            unit = (unit_dir / "airplay-volume-bridge.service").read_text(
                encoding="utf-8"
            )
            self.assertIn("SupplementaryGroups=audio", unit)

            missing = self._run(
                body.replace('[[ "$2" == audio ]]', "false"), env=environment
            )
            unit = (unit_dir / "airplay-volume-bridge.service").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("SupplementaryGroups", unit)
            self.assertIn("group 'audio' does not exist", missing)

    def test_uninstall_removes_both_sudoers_files_and_the_unit_files(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unit_dir = root / "units"
            sudoers = root / "sudoers.d"
            for path in (unit_dir, sudoers):
                path.mkdir()
            units = [f"{name}.service" for name in
                     ("cdsp-trigger", "cdsp-motu-sync", "cdsp-source-switcher",
                      "cdsp-remote", "airplay-volume-bridge", "cdsp-control-ui")]
            for name in units:
                (unit_dir / name).write_text("[Unit]\n", encoding="utf-8")
            (sudoers / "cdsp-automation").write_text("rule\n", encoding="utf-8")
            (sudoers / "cdsp-automation-receivers").write_text("rule\n", encoding="utf-8")
            (unit_dir / "unrelated.service").write_text("[Unit]\n", encoding="utf-8")

            self._run(
                "\n".join(
                    [
                        "systemctl() { :; }",
                        'sudo() { if [[ "$1" == rm ]]; then command "$@"; fi; }',
                        "SCRIPTS_DIR=/nonexistent",
                        "uninstall_all",
                    ]
                ),
                env={
                    "HOME": str(root),
                    "CDSP_AUTOMATION_BASE_DIR": str(root / "site"),
                    "CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir),
                    "CDSP_AUTOMATION_SUDOERS_DIR": str(sudoers),
                },
            )
            for name in units:
                self.assertFalse((unit_dir / name).exists(), name)
            self.assertTrue((unit_dir / "unrelated.service").exists())
            self.assertFalse((sudoers / "cdsp-automation").exists())
            self.assertFalse((sudoers / "cdsp-automation-receivers").exists())

    def test_pulse_ignore_rule_is_installed_once_and_removed_on_uninstall(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rules = root / "rules.d"
            log = root / "udevadm.log"
            env = {
                "HOME": str(root),
                "CDSP_AUTOMATION_BASE_DIR": str(root / "site"),
                "CDSP_AUTOMATION_UDEV_RULES_DIR": str(rules),
                "CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(root / "units"),
                "CDSP_AUTOMATION_SUDOERS_DIR": str(root / "sudoers.d"),
            }
            stubs = [
                f"udevadm() {{ printf '%s\\n' \"$*\" >> {log!s}; }}",
                'sudo() { if [[ "$1" == udevadm ]]; then shift; udevadm "$@"; '
                'else command "$@"; fi; }',
            ]
            self._run("\n".join([*stubs, "install_pulse_ignore_motu"]), env=env)
            rule = (rules / "89-cdsp-pulse-ignore-motu.rules").read_text(
                encoding="utf-8"
            )
            self.assertIn('ATTRS{idVendor}=="07fd"', rule)
            self.assertIn('ATTRS{idProduct}=="000c"', rule)
            self.assertIn('ENV{PULSE_IGNORE}="1"', rule)
            self.assertNotIn("trigger", log.read_text(encoding="utf-8"))
            self.assertIn("control --reload-rules", log.read_text(encoding="utf-8"))

            # Unchanged rule: nothing rewritten, udev left alone.
            log.unlink()
            self._run("\n".join([*stubs, "install_pulse_ignore_motu"]), env=env)
            self.assertFalse(log.exists())

            self._run(
                "\n".join(
                    [
                        "systemctl() { :; }",
                        'sudo() { if [[ "$1" == rm ]]; then command "$@"; fi; }',
                        "SCRIPTS_DIR=/nonexistent",
                        "uninstall_all",
                    ]
                ),
                env=env,
            )
            self.assertFalse((rules / "89-cdsp-pulse-ignore-motu.rules").exists())

    def test_switcher_install_and_update_both_install_the_pulse_rule(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        switcher = installer.split("install_source_switcher() {", 1)[1].split("\n}", 1)[0]
        update = installer.split("update_utilities() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("install_pulse_ignore_motu", switcher)
        self.assertIn("install_pulse_ignore_motu", update)

    def test_default_env_publishes_only_site_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = self._run(
                "default_env",
                env={"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": f"{directory}/site"},
            )
            rendered = output.splitlines()
            self.assertIn("SITE_NAME=CamillaDSP", rendered)
            self.assertIn("SPOTIFY_ALSA_DEVICE=", rendered)
            self.assertIn("AIRPLAY_INTERRUPTED_LMS_PLAYERS=", rendered)
            # Paths and timings are fixed in the scripts, not published here.
            self.assertNotIn("AUDIO_EQ_BACKUP_DIR", output)
            self.assertNotIn("SPOTIFY_VOLUME_COMMAND_SOCKET_PATH", output)
            self.assertNotIn("SOURCE_IDLE_TIMEOUT", output)

    def test_docs_describe_the_control_ui_security_posture_the_code_has(self) -> None:
        """The documented posture drifting from the code is how an operator
        ends up believing a setting exists that does not."""
        readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        technical = (REPOSITORY / "TECHNICAL.md").read_text(encoding="utf-8")
        web_ui = (REPOSITORY / "scripts" / "web_ui.py").read_text(encoding="utf-8")
        for name in (
            "INSTALLATION_UI_HOST",
            "INSTALLATION_UI_PORT",
            "INSTALLATION_UI_TOKEN",
        ):
            self.assertIn(name, readme, name)
            self.assertIn(name, technical, name)
            self.assertIn(name, web_ui, name)
        # Still root, still the documented default exposure.
        self.assertIn("runs as **root** by design", readme)
        self.assertIn("0.0.0.0", readme)
        # The always-on guards.
        for phrase in ("Origin", "hmac.compare_digest"):
            self.assertIn(phrase, technical, phrase)
        # The split that was deliberately not attempted in this pass.
        self.assertIn("narrowly scoped privileged", technical)

    def test_menu_lists_uninstall_at_ten_and_the_ui_at_eleven(self) -> None:
        output = self._run("print_menu")
        # The owner deploys with `printf "2\n0\n" | bash install.sh`.
        self.assertIn("2)  Update Utilities", output)
        self.assertIn("4)  Install Source Switcher", output)
        self.assertIn("10) Uninstall All Utilities", output)
        self.assertIn("11) Install Web Control UI (optional)", output)
        self.assertIn("12) Run Health Check (diagnose)", output)
        self.assertNotIn("13)", output)
        self.assertNotIn("MOTU Clock Sync", output)
        readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        technical = (REPOSITORY / "TECHNICAL.md").read_text(encoding="utf-8")
        self.assertIn("10. **Uninstall All Utilities**", readme)
        self.assertIn("11. **Install Web Control UI**", readme)
        self.assertIn("12. **Run Health Check**", readme)
        self.assertIn("menu option 11", technical)

    def test_destructive_and_exposing_options_require_an_explicit_yes(self) -> None:
        for answer, expected in (("y\n", "ACTED"), ("n\n", "Cancelled"), ("", "Cancelled")):
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    f"set -euo pipefail\nsource {INSTALLER!s}\n"
                    'if confirm_action "Do the thing?"; then echo ACTED; else echo Cancelled; fi',
                ],
                input=answer,
                capture_output=True,
                text=True,
                env=os.environ.copy(),
                check=False,
            )
            # End of input must default to No without aborting under set -e.
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(expected, result.stdout)

    def test_menu_dispatch_gates_uninstall_and_the_root_web_server(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        dispatch = installer.split("read -r -p \"Enter your choice: \"", 1)[1]
        self.assertIn(
            '10) if confirm_action "Remove all CamillaDSP utility services, units and sudoers rules?"; then uninstall_all;',
            dispatch,
        )
        self.assertIn(
            "11) if confirm_control_ui_exposure; then prepare_install; install_control_ui;",
            dispatch,
        )
        # The gate is still an explicit y/N, it just names the exposure first.
        gate = installer.split("confirm_control_ui_exposure() {", 1)[1].split(
            "\nprint_menu()", 1
        )[0]
        self.assertIn("confirm_action", gate)
        self.assertIn("Install a root web server on ${ui_host}:${ui_port}", gate)

    def test_shairport_failure_explains_before_restoring_and_names_the_backup(
        self,
    ) -> None:
        """One ordered stream, because the ordering is the whole fix here."""
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "shairport-sync.conf"
            config.write_text("general =\n{\n};\n", encoding="utf-8")
            body = "\n".join(
                [
                    "shairport-sync() { :; }",
                    "sudo() {",
                    '  if [[ "$*" == *displayConfig* ]]; then echo "EVENT validate" >&2; return 1; fi',
                    '  if [[ "$*" == *--remove* ]]; then echo "EVENT restore" >&2; return $RESTORE_STATUS; fi',
                    '  echo "EVENT other" >&2',
                    "  return 0",
                    "}",
                    "status=0",
                    "configure_shairport_bridge || status=$?",
                    'echo "status=$status"',
                ]
            )
            environment = {
                "HOME": directory,
                "CDSP_AUTOMATION_BASE_DIR": directory,
                "CDSP_AUTOMATION_SHAIRPORT_CONFIG": str(config),
                "RESTORE_STATUS": "1",
            }
            output = self._run(body, env=environment)
            events = [
                "EVENT"
                if line.startswith("EVENT other")
                else line.split(" ", 1)[1]
                if line.startswith("EVENT")
                else "explained"
                if "restoring its previous volume settings" in line
                else "restore-failed"
                if line.startswith("Automatic restore failed")
                else ""
                for line in output.splitlines()
            ]
            # The reason is printed before the restore is even attempted, and
            # the failure of the restore is reported separately afterwards.
            self.assertEqual(
                [event for event in events if event],
                ["EVENT", "validate", "explained", "restore", "restore-failed"],
                output,
            )
            self.assertIn(
                f"{config}.pre-airplay-volume-bridge holds the pre-install file", output
            )
            self.assertIn("status=1", output)

            # A restore that succeeds must not claim a failure.
            environment["RESTORE_STATUS"] = "0"
            recovered = self._run(body, env=environment)
            self.assertIn("Shairport rejected the managed configuration", recovered)
            self.assertNotIn("Automatic restore failed", recovered)
            self.assertIn("status=1", recovered)

    def test_repository_never_names_a_single_deployment(self) -> None:
        """The installer is public; no one deployment's name may appear in it.

        Split on purpose: this file is scanned too, so a contiguous literal
        would make the assertion fail against its own source.  The baseline it
        replaced was 72 matching lines carrying 75 occurrences across 15 files.
        """
        token = "ug" "lan"
        tracked = subprocess.run(
            ["git", "ls-files"],
            cwd=REPOSITORY,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertGreater(len(tracked), 30)
        offenders = [
            name
            for name in tracked
            if (REPOSITORY / name).is_file()
            and token
            in (REPOSITORY / name)
            .read_text(encoding="utf-8", errors="ignore")
            .lower()
        ]
        self.assertEqual(offenders, [])

    def test_sudoers_has_no_wildcard_root_command_authorization(self) -> None:
        installer = INSTALLER.read_text(encoding="utf-8")
        self.assertNotIn("--on-active=*", installer)
        self.assertNotIn("--unit=cdsp-trigger-restart-*", installer)
        self.assertNotIn("command -v systemctl", installer)
        self.assertNotIn("command -v shutdown", installer)
        self.assertNotIn("REMOTE_TRIGGER_RESTART_DELAY_SECONDS", installer)
        self.assertNotIn("$USER ALL=(root)", installer)
        self.assertIn('INSTALL_USER="$(/usr/bin/id -un)"', installer)
        self.assertIn(
            "$SYSTEMCTL_BIN --no-block restart cdsp-remote.service",
            installer,
        )
        self.assertIn("$SYSTEMCTL_BIN poweroff", installer)

    def test_update_audits_operator_volume_limits_before_restarting(self) -> None:
        """The operator learns which configs need a cap before services bounce."""
        source = INSTALLER.read_text(encoding="utf-8")
        body = source.split("update_utilities()", 1)[1].split("\n}", 1)[0]
        self.assertIn("audit_operator_volume_limits", body)
        self.assertLess(
            body.index("audit_operator_volume_limits"), body.index("refresh_installed_units")
        )
        # The audit is advisory: a finding must not abort the update.
        audit = source.split("audit_operator_volume_limits() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("note_skip", audit)

    def test_update_restarts_each_installed_service_exactly_once(self) -> None:
        """An update must not restart a service twice in quick succession.

        refresh_installed_units already restarts every installed unit through
        create_unit. A second blanket pass restarted each again ~2 s later, and
        the source switcher's second start read the first start's temporary
        validation mute as the listener's setting, leaving playback muted.
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "site"
            (base / ".venv" / "bin").mkdir(parents=True)
            log = root / "calls.log"
            (base / ".venv" / "bin" / "activate").write_text(
                "pip() { :; }\npython3() { cat >/dev/null; }\ndeactivate() { :; }\n",
                encoding="utf-8",
            )
            (base / "cdsp-automation.env").write_text("", encoding="utf-8")
            services = [
                "cdsp-trigger", "cdsp-source-switcher",
                "airplay-volume-bridge", "cdsp-remote", "cdsp-control-ui",
            ]
            listed = "\n".join(f"{s}.service enabled enabled" for s in services)
            self._run(
                "\n".join(
                    [
                        # every unit reports as installed, and every restart is logged
                        f"systemctl() {{ if [[ \"$1\" == list-unit-files ]]; then "
                        f"printf '%s\\n' \"{listed}\" | grep -F \"${{@: -1}}\" || true; "
                        f"else printf 'systemctl %s\\n' \"$*\" >> {log!s}; fi; }}",
                        'sudo() { if [[ "$1" == systemctl ]]; then shift; systemctl "$@"; fi; }',
                        "download_scripts() { :; }",
                        "ensure_audio_state_storage() { :; }",
                        "ensure_venv() { :; }",
                        "audit_operator_volume_limits() { :; }",
                        # faithful to create_unit / install_control_ui: one restart each
                        'create_unit() { systemctl restart "$3.service"; }',
                        "install_control_ui() { systemctl restart cdsp-control-ui.service; }",
                        "install_receiver_sudoers() { :; }",
                        "install_remote_sudoers() { :; }",
                        "configure_shairport_bridge() { :; }",
                        "install_spotify_volume_sync() { :; }",
                        "update_utilities",
                    ]
                ),
                env={"HOME": str(root), "CDSP_AUTOMATION_BASE_DIR": str(base)},
            )
            calls = log.read_text(encoding="utf-8").splitlines()
            restarts = [c for c in calls if c.startswith("systemctl restart ")]
            for service in services:
                count = restarts.count(f"systemctl restart {service}.service")
                self.assertEqual(
                    count, 1, f"{service} restarted {count} times: {restarts}"
                )


if __name__ == "__main__":
    unittest.main()

