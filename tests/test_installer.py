from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import web_ui


REPOSITORY = Path(__file__).resolve().parents[1]
INSTALLER = REPOSITORY / "install.sh"
USER = subprocess.run(["/usr/bin/id", "-un"], capture_output=True, text=True, check=True).stdout.strip()

# Stand-ins for every step of `install`, each recording its name.
INSTALL_STEPS = (
    'record() { printf "%s\\n" "$*" >> "$LOG"; }',
    'prepare_install() { record "prepare $*"; }',
    "install_sudoers() { record sudoers; }",
    "install_source_switcher() { record switcher; }",
    "install_trigger() { record trigger; }",
    "install_remote() { record remote; }",
    "install_airplay_volume_bridge() { record airplay; }",
    "install_spotify_volume_sync() { record spotify; }",
    "install_control_ui() { record ui; }",
    "install_iso226_engine() { record engine; }",
)


class InstallerTests(unittest.TestCase):
    def _run_status(
        self, body: str, *, env: dict[str, str] | None = None, stdin: str = ""
    ) -> tuple[int, str]:
        """Source the installer and run `body`; returns status and one stream."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        environment = os.environ.copy()
        environment.update(
            {"HOME": directory, "CDSP_AUTOMATION_BASE_DIR": f"{directory}/site",
             "LOG": f"{directory}/steps.log"}
        )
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
        self.log = Path(environment["LOG"])
        return result.returncode, result.stdout

    def _run(self, body: str, **kwargs) -> str:
        status, output = self._run_status(body, **kwargs)
        self.assertEqual(status, 0, output)
        return output

    def _steps(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    # --- Commands ------------------------------------------------------------

    def test_the_script_runs_when_piped_into_bash_and_needs_a_command(self) -> None:
        """`curl ... | bash -s -- install` must reach main; a bare run changes nothing."""
        piped = subprocess.run(
            ["bash", "-s", "--", "help"], input=INSTALLER.read_text(encoding="utf-8"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(piped.returncode, 0, piped.stderr)
        self.assertIn("Usage: install.sh COMMAND", piped.stdout)
        for arguments in ([], ["bogus"]):
            bare = subprocess.run(
                ["bash", str(INSTALLER), *arguments], capture_output=True, text=True,
                stdin=subprocess.DEVNULL, check=False,
            )
            self.assertEqual(bare.returncode, 2, arguments)
            self.assertIn("Usage: install.sh COMMAND", bare.stderr)

    def test_commands_dispatch_to_their_actions(self) -> None:
        stubs = [
            'cmd_install() { record "install $*"; }',
            "cmd_update() { record update; }",
            "uninstall_all() { record uninstall; }",
            "show_status() { record status; }",
            "run_diagnose() { record diagnose; }",
            "pair_bluetooth_remote() { record pair; }",
            'record() { printf "%s\\n" "$*" >> "$LOG"; }',
        ]
        self._run("\n".join(stubs + [
            "main install --no-ui",
            "main update",
            "main status",
            "main diagnose",
            "main pair-remote",
            "main uninstall",  # stdin is empty: the question defaults to No
            "main uninstall --yes",
        ]))
        self.assertEqual(
            self._steps(),
            ["install --no-ui", "update", "status", "diagnose", "pair", "uninstall"],
        )

    def test_uninstall_asks_and_defaults_to_no(self) -> None:
        for answer, expected in (("y\n", ["uninstall"]), ("n\n", []), ("", [])):
            output = self._run(
                'uninstall_all() { printf "uninstall\\n" >> "$LOG"; }\ncmd_uninstall',
                stdin=answer,
            )
            self.assertEqual(self._steps(), expected, answer)
            if not expected:
                self.assertIn("pass --yes", output)

    def test_install_installs_everything_with_the_engine_last(self) -> None:
        output = self._run("\n".join(INSTALL_STEPS + ("cmd_install",)))
        # Sudoers before any unit starts; the switcher before what obeys it.
        self.assertEqual(
            self._steps(),
            ["prepare with-trigger", "sudoers", "switcher", "trigger", "remote",
             "airplay", "spotify", "ui", "engine"],
        )
        self.assertIn("All requested components installed.", output)

    def test_install_options_leave_components_out_and_set_site_values(self) -> None:
        self._run("\n".join(INSTALL_STEPS + (
            "cmd_install --no-trigger --no-remote --no-volume-sync --no-ui --no-engine"
            " --remote-name 'My Remote Keyboard' --ui-host 127.0.0.1",
            'cat "$ENV_FILE" >> "$LOG"',
        )))
        steps = self._steps()
        self.assertEqual(steps[:3], ["prepare ", "sudoers", "switcher"])
        self.assertIn("REMOTE_NAME=My Remote Keyboard", steps)
        self.assertIn("INSTALLATION_UI_HOST=127.0.0.1", steps)
        for component in ("trigger", "remote", "airplay", "spotify", "ui", "engine"):
            self.assertNotIn(component, steps)

    def test_install_rejects_unknown_options_before_doing_anything(self) -> None:
        for arguments in ("--bogus", "--ui-host", "--ui-host 'a b'", "--remote-name"):
            status, output = self._run_status(
                "\n".join(INSTALL_STEPS + (f"cmd_install {arguments}",))
            )
            self.assertEqual(status, 2, arguments)
            self.assertEqual(self._steps(), [], arguments)

    def test_failed_components_are_summarized_without_aborting(self) -> None:
        output = self._run("\n".join(INSTALL_STEPS + (
            "install_airplay_volume_bridge() { return 1; }",
            "install_iso226_engine() { return 3; }",
            "cmd_install",
            'echo "--- second run ---"',
            "install_airplay_volume_bridge() { :; }",
            "install_iso226_engine() { :; }",
            "cmd_install",
        )))
        first, second = output.split("--- second run ---")
        self.assertIn("AirPlay volume bridge: FAILED", first)
        self.assertIn("ISO 226 loudness engine: SKIPPED", first)
        self.assertIn("2 skipped or failed component(s)", first)
        self.assertIn("ui", self._steps())
        # Notes from one run never leak into the next one's summary.
        self.assertIn("All requested components installed.", second)

    def test_a_failed_pycamilladsp_pin_aborts_install_before_any_service(self) -> None:
        status, _ = self._run_status("\n".join(INSTALL_STEPS[:1] + INSTALL_STEPS[2:] + (
            "apt_install() { :; }",
            "download_scripts() { :; }",
            "ensure_audio_state_storage() { :; }",
            "install_python_deps() { return 1; }",
            "cmd_install",
        )))
        self.assertNotEqual(status, 0)
        self.assertEqual(self._steps(), [])

    # --- Dependencies --------------------------------------------------------

    def test_packages_come_from_apt_without_toolchain_git_or_bluez(self) -> None:
        packages = self._run('printf "%s\\n" "${BASE_PACKAGES[@]}"').split()
        for package in ("python3-yaml", "python3-websocket", "python3-evdev", "curl"):
            self.assertIn(package, packages)
        for absent in ("git", "wget", "bluez", "python3-rpi-lgpio", "cargo", "build-essential"):
            self.assertNotIn(absent, packages)

    def test_apt_runs_only_for_missing_packages(self) -> None:
        stubs = (
            'dpkg-query() { [[ "${@: -1}" == present ]] && echo "install ok installed"; }\n'
            'sudo() { record "$*"; }\n'
        )
        self._run(stubs + INSTALL_STEPS[0] + "\napt_install present\napt_install present absent")
        self.assertEqual(self._steps(), ["apt-get update", "apt-get install -y absent"])

    def _venv(self, *, pip_fails: bool = False, recorded_url: str | None = None) -> str:
        """Stub venv executables that record their calls; returns the base dir."""
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        bin_dir = base / ".venv" / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "pip").write_text(
            f'#!/bin/bash\necho "pip $*" >> "$LOG"\nexit {1 if pip_fails else 0}\n'
        )
        # The verifier is handed the expected URL; answer as if pip recorded
        # `recorded_url` (the expected one unless the test says otherwise).
        url = '"$2"' if recorded_url is None else f'"{recorded_url}"'
        (bin_dir / "python3").write_text(
            f'#!/bin/bash\ncat > /dev/null\necho "verify $2" >> "$LOG"\n[[ {url} == "$2" ]]\n'
        )
        for tool in ("pip", "python3"):
            (bin_dir / tool).chmod(0o755)
        return str(base)

    def test_pycamilladsp_is_installed_from_the_pinned_tarball(self) -> None:
        url = (
            "https://github.com/HEnquist/pycamilladsp/archive/"
            "fdc0d163e02dd73206a493402b43c83502ad83d7.tar.gz"
        )
        base = self._venv()
        self._run("install_python_deps", env={"CDSP_AUTOMATION_BASE_DIR": base})
        self.assertEqual(
            self._steps(),
            [f"pip install --quiet --force-reinstall --no-deps {url}", f"verify {url}"],
        )

        for venv, message in (
            (self._venv(pip_fails=True), "could not install pycamilladsp"),
            (self._venv(recorded_url="https://example.invalid/HEAD.tar.gz"), "did not end up at commit"),
        ):
            output = self._run(
                "\n".join([
                    "apt_install() { :; }", "download_scripts() { :; }",
                    "ensure_audio_state_storage() { :; }",
                    'refresh_installed_units() { echo REFRESHED >> "$LOG"; }',
                    'cmd_update || echo "status=$?"',
                ]),
                env={"CDSP_AUTOMATION_BASE_DIR": venv},
            )
            self.assertIn(message, output)
            self.assertIn("before any service was restarted", output)
            self.assertIn("status=1", output)
            self.assertNotIn("REFRESHED", self._steps())

    # --- Files ---------------------------------------------------------------

    def test_every_script_is_fetched_from_github_when_piped(self) -> None:
        tracked = subprocess.run(
            ["git", "ls-files", "scripts/*.py", "scripts/*.sh", "scripts/ui"], cwd=REPOSITORY,
            capture_output=True, text=True, check=True,
        ).stdout.split()
        output = self._run("\n".join([
            'REPO_DIR=""',
            'mkdir -p "$SCRIPTS_DIR/fonts"',
            'curl() { local out; while [[ $# -gt 1 ]]; do [[ "$1" == -o ]] && out="$2"; shift; done; '
            'printf "%s\\n" "$1" >> "$LOG"; : > "$out"; }',
            "download_scripts",
            '[[ ! -e "$SCRIPTS_DIR/fonts" ]] || echo FONTS-KEPT',
        ]))
        base = "https://raw.githubusercontent.com/m3gnus/cdsp-automation/main/"
        fetched = [url.removeprefix(base) for url in self._steps()]
        self.assertEqual(
            sorted(f for f in fetched if f != "install.sh"), sorted(tracked)
        )
        self.assertIn("install.sh", fetched)
        # The Pi needs no patch files: the builders pin their release tags.
        self.assertFalse(any(f.endswith(".patch") for f in fetched), output)
        # The fonts directory of earlier releases goes.
        self.assertNotIn("FONTS-KEPT", output)

    def test_new_env_file_holds_only_site_values_and_an_old_one_is_kept(self) -> None:
        self._run('ensure_env_file\ncat "$ENV_FILE" >> "$LOG"')
        keys = [line.split("=", 1)[0] for line in self._steps() if "=" in line and not line.startswith("#")]
        self.assertEqual(keys, ["CDSP_CONFIG_DIR", "POWER_GPIO", "MOTU_WS_URL", "REMOTE_NAME"])

        old = "CDSP_HOST=127.0.0.1\nINSTALLATION_UI_HOST=0.0.0.0\nSITE_NAME=Den\n"
        self._run(
            'mkdir -p "$BASE_DIR"\nprintf "%s" "$OLD" > "$ENV_FILE"\nensure_env_file\n'
            'cat "$ENV_FILE" > "$LOG"',
            env={"OLD": old},
        )
        self.assertEqual(self.log.read_text(encoding="utf-8"), old)

    def test_state_storage_is_the_install_users_and_old_root_locks_are_handed_over(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        self._run("\n".join([
            INSTALL_STEPS[0],
            "id() { echo 1234; }",
            f"STATE_DIR={root}/state",
            f"SITE_CONFIG_DIR={root}/etc",
            'sudo() { record "$*"; if [[ "$1" == install ]]; then command mkdir -p "${@: -1}"; fi; }',
            "ensure_audio_state_storage",
        ]))
        steps = self._steps()
        for sub in ("", "/speaker-audio", "/generated-configs", "/audio-eq-backups"):
            self.assertIn(f"install -d -m 0750 -o {USER} -g 1234 {root}/state{sub}", steps)
        self.assertIn(
            f"find {root}/state -type f -name *.lock ! -user {USER} -exec chown {USER}:1234 {{}} +",
            steps,
        )

    def test_the_volume_callback_runs_from_its_three_file_copy(self) -> None:
        """Shairport and librespot run `--notify...` with only the libexec copy."""
        callback_files = self._run('printf "%s\\n" "${CALLBACK_FILES[@]}"').split()
        with tempfile.TemporaryDirectory() as directory:
            for name in callback_files:
                shutil.copy(REPOSITORY / "scripts" / name, directory)
            environment = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            for arguments in (["--notify", "-12.5"], ["--notify-spotify"]):
                result = subprocess.run(
                    ["/usr/bin/python3", f"{directory}/airplay_volume_bridge.py", *arguments],
                    capture_output=True, text=True, cwd=directory, check=False,
                    env={**environment, "PLAYER_EVENT": "playing"},
                )
                # It gets as far as the absent daemon socket, never an ImportError.
                self.assertNotIn("Error", result.stderr.replace("FileNotFoundError", ""), result.stderr)
                self.assertNotIn("ModuleNotFound", result.stderr)

    # --- Units and root access ------------------------------------------------

    def _units(self, body: str, groups: str = "audio systemd-journal") -> Path:
        unit_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, unit_dir, True)
        self._run(
            "\n".join([
                "systemctl() { :; }",
                'sudo() { if [[ "$1" == install ]]; then command "$@"; fi; }',
                f'getent() {{ [[ " {groups} " == *" $2 "* ]]; }}',
                body,
            ]),
            env={"CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir)},
        )
        return unit_dir

    def test_create_unit_enables_the_unit_and_creates_runtime_dir(self) -> None:
        unit_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, unit_dir, True)
        self._run(
            "\n".join([
                INSTALL_STEPS[0],
                "systemctl() { record \"$*\"; }",
                'sudo() { if [[ "$1" == systemctl ]]; then shift; systemctl "$@"; else command "$@"; fi; }',
                'create_unit "Source Switcher" source_switcher.py cdsp-source-switcher',
            ]),
            env={"CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir)},
        )
        unit = (unit_dir / "cdsp-source-switcher.service").read_text(encoding="utf-8")
        self.assertIn("RuntimeDirectory=cdsp-source-switcher", unit)
        self.assertIn("RuntimeDirectoryPreserve=yes", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        # An operator restart of the engine must restart the switcher too.
        # BindsTo would instead leave it stopped whenever the engine fails.
        self.assertIn("PartOf=camilladsp.service", unit.split("[Service]")[0])
        self.assertNotIn("BindsTo=", unit)
        self.assertEqual(
            self._steps(),
            ["daemon-reload", "reenable cdsp-source-switcher.service",
             "restart cdsp-source-switcher.service"],
        )

    def test_control_ui_unit_runs_as_the_install_user(self) -> None:
        unit_dir = self._units("create_unit 'Control UI' web_ui.py cdsp-control-ui")
        unit = (unit_dir / "cdsp-control-ui.service").read_text(encoding="utf-8")
        service = unit.split("[Service]", 1)[1]
        self.assertIn(f"\nUser={USER}\n", service)
        self.assertIn("SupplementaryGroups=systemd-journal", service)
        self.assertNotIn("Group=", service.replace("SupplementaryGroups=", ""))
        self.assertNotIn("UMask", service)
        self.assertRegex(service, r"ExecStart=\S+/\.venv/bin/python3 -u \S+/scripts/web_ui\.py")
        # The bind address is the env file's, never pinned by the unit.
        self.assertIn("EnvironmentFile=-", service)
        self.assertNotIn("Environment=INSTALLATION_UI", service)

        unit_dir = self._units("create_unit 'Control UI' web_ui.py cdsp-control-ui", groups="")
        self.assertNotIn(
            "SupplementaryGroups", (unit_dir / "cdsp-control-ui.service").read_text()
        )

    def test_bridge_unit_carries_the_audio_supplementary_group(self) -> None:
        body = "create_unit 'AirPlay Volume Bridge' airplay_volume_bridge.py airplay-volume-bridge --daemon"
        unit = (self._units(body) / "airplay-volume-bridge.service").read_text()
        self.assertIn("SupplementaryGroups=audio", unit)
        self.assertIn("Before=shairport-sync.service raspotify.service", unit.split("[Service]")[0])
        unit = (self._units(body, groups="") / "airplay-volume-bridge.service").read_text()
        self.assertNotIn("SupplementaryGroups", unit)

    def test_control_ui_install_notes_an_open_lan_exposure(self) -> None:
        stubs = "create_unit() { :; }\n"
        output = self._run(stubs + "install_control_ui")
        self.assertIn("0.0.0.0:8088", output)
        self.assertIn("anyone on this network can use it", output)
        output = self._run(stubs + "set_env_value INSTALLATION_UI_HOST 127.0.0.1\ninstall_control_ui")
        self.assertIn("ssh -N -L 8088:127.0.0.1:8088", output)
        self.assertNotIn("anyone on this network", output)
        output = self._run(stubs + "set_env_value INSTALLATION_UI_TOKEN s3cret\ninstall_control_ui")
        self.assertNotIn("anyone on this network", output)

    def _sudoers(self, visudo: str = "#!/bin/sh\nexit 0\n") -> tuple[Path, int, str]:
        """install_sudoers into a sandbox; systemctl is named by its sandbox path."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        sudoers, tools = root / "sudoers.d", root / "bin"
        sudoers.mkdir()
        tools.mkdir()
        (sudoers / "cdsp-automation-receivers").write_text("old\n")
        (tools / "systemctl").write_text("#!/bin/sh\n")
        (tools / "visudo").write_text(visudo)
        for tool in ("systemctl", "visudo"):
            (tools / tool).chmod(0o755)
        status, output = self._run_status(
            'sudo() { command "$@"; }\ninstall_sudoers',
            env={
                "CDSP_AUTOMATION_SUDOERS_DIR": str(sudoers),
                "CDSP_AUTOMATION_SYSTEMCTL_BIN": str(tools / "systemctl"),
                "CDSP_AUTOMATION_VISUDO_BIN": str(tools / "visudo"),
            },
        )
        return sudoers, status, output

    def test_one_sudoers_file_grants_exactly_the_commands_the_services_run(self) -> None:
        sudoers, status, output = self._sudoers()
        self.assertEqual(status, 0, output)
        self.assertEqual(sorted(p.name for p in sudoers.iterdir()), ["cdsp-automation"])
        commands: set[str] = set()
        for line in (sudoers / "cdsp-automation").read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(rf"{USER} ALL=\(root\) NOPASSWD: (.+)", line)
            self.assertIsNotNone(match, line)
            commands.update(
                item.strip().replace(str(sudoers.parent / "bin"), "/usr/bin")
                for item in match.group(1).split(",")
            )
        for command in commands:
            self.assertRegex(command, r"^/usr/bin/systemctl [a-z -]+(\.service)?$")
            self.assertNotIn("*", command)

        expected = {
            # HID remote
            "/usr/bin/systemctl restart camilladsp.service",
            "/usr/bin/systemctl restart camillagui.service",
            "/usr/bin/systemctl restart cdsp-source-switcher.service",
            "/usr/bin/systemctl --no-block restart cdsp-remote.service",
            "/usr/bin/systemctl poweroff",
            # AirPlay/Spotify bridge
            "/usr/bin/systemctl start shairport-sync.service",
            "/usr/bin/systemctl stop shairport-sync.service",
            "/usr/bin/systemctl start raspotify.service",
            "/usr/bin/systemctl stop raspotify.service",
            # The control UI's own restart
            "/usr/bin/systemctl --no-block restart cdsp-control-ui.service",
        }
        # Every service button the control UI offers, and nothing more.
        for unit, meta in web_ui.SERVICE_CATALOG.items():
            if unit != web_ui.UI_SERVICE:
                expected.update(f"/usr/bin/systemctl {a} {unit}" for a in meta["controls"])
        self.assertEqual(commands, expected)
        self.assertEqual(web_ui.SYSTEMCTL_BIN, "/usr/bin/systemctl")

    def test_a_sudoers_file_visudo_rejects_is_never_installed(self) -> None:
        sudoers, status, _ = self._sudoers("#!/bin/sh\nexit 1\n")
        self.assertNotEqual(status, 0)
        self.assertFalse((sudoers / "cdsp-automation").exists())
        # The old rules stay until valid new ones replace them.
        self.assertTrue((sudoers / "cdsp-automation-receivers").exists())

    @unittest.skipUnless(shutil.which("visudo") or Path("/usr/sbin/visudo").exists(), "no visudo")
    def test_the_rendered_sudoers_file_parses(self) -> None:
        output = self._run("render_sudoers")
        with tempfile.NamedTemporaryFile("w", suffix=".sudoers") as handle:
            handle.write(output)
            handle.flush()
            visudo = shutil.which("visudo") or "/usr/sbin/visudo"
            result = subprocess.run([visudo, "-cf", handle.name], capture_output=True, text=True)
        if "Permission denied" in result.stderr + result.stdout:
            self.skipTest("visudo is not executable here")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    # --- Update, uninstall ---------------------------------------------------

    def test_update_refreshes_installed_units_in_order(self) -> None:
        dropin_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, dropin_dir, True)
        (dropin_dir / "cdsp-volume-sync.conf").write_text("ExecStart=/usr/local/bin/librespot-cdsp\n")
        self._run(
            "\n".join([
                INSTALL_STEPS[0],
                # Every managed unit is reported installed.
                'systemctl() { echo "$3 enabled"; }',
                "sudo() { :; }",
                "remove_motu_sync() { record motu-retired; }",
                "install_sudoers() { record sudoers; }",
                "install_pulse_ignore_motu() { record pulse-rule; }",
                'create_unit() { record "unit:$3"; }',
                "install_volume_callback() { record callback; }",
                "configure_shairport_bridge() { record shairport; }",
                "install_spotify_volume_sync() { record spotify; }",
                "install_control_ui() { record ui; }",
                "refresh_installed_units",
            ]),
            env={"CDSP_AUTOMATION_RASPOTIFY_DROPIN_DIR": str(dropin_dir)},
        )
        self.assertEqual(
            self._steps(),
            ["motu-retired", "sudoers", "unit:cdsp-trigger", "pulse-rule",
             "unit:cdsp-source-switcher", "callback", "unit:airplay-volume-bridge",
             "shairport", "unit:cdsp-remote", "spotify", "ui"],
        )

    def _update(self, extra: list[str]) -> str:
        base = self._venv()
        return self._run(
            "\n".join([
                INSTALL_STEPS[0],
                "apt_install() { :; }",
                "download_scripts() { :; }",
                "ensure_audio_state_storage() { :; }",
                "install_python_deps() { :; }",
                *extra,
                "cmd_update",
            ]),
            env={"CDSP_AUTOMATION_BASE_DIR": base},
        )

    def test_update_audits_volume_limits_and_never_touches_the_engine(self) -> None:
        output = self._update([
            "STATE_DIR=$(mktemp -d); echo '{}' > \"$STATE_DIR/iso226-engine.json\"",
            'systemctl() { record "systemctl $*"; }',
            "audit_operator_volume_limits() { record audit; }",
            "install_iso226_engine() { record ENGINE; }",
            "refresh_installed_units() { record refresh; }",
        ])
        steps = self._steps()
        self.assertNotIn("ENGINE", steps)
        self.assertFalse(any("camilladsp" in step for step in steps), steps)
        self.assertLess(steps.index("audit"), steps.index("refresh"))
        self.assertIn("left running untouched", output)

    def test_update_restarts_each_installed_service_exactly_once(self) -> None:
        """A second blanket restart once left playback muted: the switcher read
        its first start's validation mute as the listener's setting."""
        services = ["cdsp-trigger", "cdsp-source-switcher", "airplay-volume-bridge",
                    "cdsp-remote", "cdsp-control-ui"]
        listed = "\\n".join(f"{s}.service enabled" for s in services)
        self._update([
            f'systemctl() {{ if [[ "$1" == list-unit-files ]]; then printf "{listed}\\n" | grep -F "${{@: -1}}" || true; '
            'else record "systemctl $*"; fi; }',
            'sudo() { if [[ "$1" == systemctl ]]; then shift; systemctl "$@"; fi; }',
            "audit_operator_volume_limits() { :; }",
            "install_sudoers() { :; }",
            "install_volume_callback() { :; }",
            "install_pulse_ignore_motu() { :; }",
            "configure_shairport_bridge() { :; }",
            "install_spotify_volume_sync() { :; }",
            'getent() { return 1; }',
        ])
        restarts = [s for s in self._steps() if s.startswith("systemctl restart ")]
        self.assertEqual(sorted(restarts), sorted(f"systemctl restart {s}.service" for s in services))

    def test_update_retires_the_old_motu_clock_sync_service(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        unit_dir, scripts = root / "units", root / "site" / "scripts"
        for path in (unit_dir, scripts):
            path.mkdir(parents=True)
        (unit_dir / "cdsp-motu-sync.service").write_text("[Unit]\n")
        for stale in ("clock_sync.py", "motu_access.py", "source_switcher.py"):
            (scripts / stale).write_text("")
        self._run(
            "\n".join([
                INSTALL_STEPS[0],
                "systemctl() { :; }",
                'sudo() { if [[ "$1" == rm ]]; then command "$@"; else record "$@"; fi; }',
                "install_sudoers() { :; }",
                "refresh_installed_units",
            ]),
            env={"CDSP_AUTOMATION_BASE_DIR": str(root / "site"),
                 "CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir)},
        )
        self.assertEqual(
            self._steps()[:3],
            ["systemctl stop cdsp-motu-sync.service",
             "systemctl disable cdsp-motu-sync.service", "systemctl daemon-reload"],
        )
        self.assertFalse((unit_dir / "cdsp-motu-sync.service").exists())
        self.assertFalse((scripts / "clock_sync.py").exists())
        self.assertFalse((scripts / "motu_access.py").exists())
        self.assertTrue((scripts / "source_switcher.py").exists())

    def test_uninstall_removes_units_rules_and_callback_but_keeps_user_data(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        unit_dir, sudoers, rules, scripts = (root / n for n in ("units", "sudoers.d", "rules.d", "scripts"))
        for path in (unit_dir, sudoers, rules, scripts):
            path.mkdir()
        units = [f"{name}.service" for name in
                 ("cdsp-trigger", "cdsp-motu-sync", "cdsp-source-switcher",
                  "cdsp-remote", "airplay-volume-bridge", "cdsp-control-ui")]
        for name in units + ["unrelated.service"]:
            (unit_dir / name).write_text("[Unit]\n")
        for name in ("cdsp-automation", "cdsp-automation-receivers"):
            (sudoers / name).write_text("rule\n")
        (rules / "89-cdsp-pulse-ignore-motu.rules").write_text("rule\n")
        seen = root / "helper.log"
        helper = scripts / "build_camilladsp_iso226.sh"
        helper.write_text(f'#!/bin/bash\nprintf "%s\\n" "$1" >> {seen}\n')
        helper.chmod(0o755)
        output = self._run(
            "\n".join([
                INSTALL_STEPS[0],
                "systemctl() { :; }",
                'sudo() { if [[ "$1" == rm ]]; then record "$*"; command "$@" 2>/dev/null || true; fi; }',
                f"SCRIPTS_DIR={scripts}",
                f"SHAIRPORT_CONFIG={root}/absent.conf",
                "uninstall_all",
            ]),
            env={"CDSP_AUTOMATION_SYSTEMD_UNIT_DIR": str(unit_dir),
                 "CDSP_AUTOMATION_SUDOERS_DIR": str(sudoers),
                 "CDSP_AUTOMATION_UDEV_RULES_DIR": str(rules)},
        )
        for name in units:
            self.assertFalse((unit_dir / name).exists(), name)
        self.assertTrue((unit_dir / "unrelated.service").exists())
        self.assertEqual(list(sudoers.iterdir()), [])
        self.assertEqual(list(rules.iterdir()), [])
        self.assertEqual(seen.read_text().strip(), "--uninstall")
        removed = " ".join(self._steps())
        for name in ("airplay_volume_bridge.py", "settings.py", "cdsp_common.py", "speaker_profiles.py"):
            self.assertIn(f"/usr/local/libexec/{name}", removed)
        self.assertNotIn("/var/lib/cdsp-automation", removed)
        self.assertNotIn("configs", removed)
        self.assertIn("left in place", output)

    # --- Components ----------------------------------------------------------

    def test_spotify_sync_skips_loudly_when_raspotify_is_absent(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        builder = root / "build_librespot_volume_sync.sh"
        builder.write_text(f"#!/bin/bash\ntouch {root}/built\n")
        builder.chmod(0o755)
        output = self._run(
            f"systemctl() {{ return 0; }}\nSCRIPTS_DIR={root}\ninstall_spotify_volume_sync\necho status=$?"
        )
        self.assertIn("Spotify volume sync: SKIPPED", output)
        self.assertIn("status=0", output)
        self.assertFalse((root / "built").exists())

    def _run_engine_builder(self, env_contents: str, status: int = 0) -> tuple[str, list[str]]:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "site").mkdir()
        (root / "site" / "cdsp-automation.env").write_text(env_contents)
        helper = root / "build_camilladsp_iso226.sh"
        helper.write_text(
            f'#!/bin/bash\nprintf "%s\\n" "${{CDSP_CONFIG_DIR-<unset>}}" "$#" >> {root}/seen\nexit {status}\n'
        )
        helper.chmod(0o755)
        output = self._run(
            f"unset CDSP_CONFIG_DIR\nsystemctl() {{ :; }}\nSCRIPTS_DIR={root}\n"
            'status=0\ninstall_iso226_engine || status=$?\necho "STATUS=$status"',
            env={"CDSP_AUTOMATION_BASE_DIR": str(root / "site")},
        )
        return output, (root / "seen").read_text().splitlines()

    def test_engine_builder_gets_the_configured_config_dir_intact(self) -> None:
        output, seen = self._run_engine_builder("CDSP_CONFIG_DIR=/srv/camilla dsp/my configs\n")
        self.assertEqual(seen, ["/srv/camilla dsp/my configs", "0"])
        self.assertIn("STATUS=0", output)
        for contents in ("", "CDSP_CONFIG_DIR=\n"):
            _, seen = self._run_engine_builder(contents)
            self.assertEqual(seen, ["<unset>", "0"], contents)
        output, _ = self._run_engine_builder("", status=3)
        self.assertIn("STATUS=3", output)
        self.assertIn("see the README prerequisite", output)

    def test_volume_sync_marker_directory_uses_the_primary_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "build").mkdir()
            log = root / "sudo.log"
            builder = REPOSITORY / "scripts" / "build_librespot_volume_sync.sh"
            command = f"""
set -euo pipefail
export CDSP_AUTOMATION_LIBRESPOT_MARKER={root!s}/state/marker.sha256
source {builder!s}
id() {{ case "$1" in -un) echo alice ;; -gn) echo "$FAKE_GROUP" ;; esac; }}
sudo() {{ printf '%s\\n' "$*" >> {log!s}; }}
BUILD_DIR={root!s}/build
FAKE_GROUP=audiousers
write_marker tag
FAKE_GROUP='bad group'
if write_marker tag; then echo UNSAFE-ACCEPTED; fi
"""
            result = subprocess.run(
                ["bash", "-c", command], capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("UNSAFE-ACCEPTED", result.stdout)
            self.assertIn("safe primary group", result.stderr)
            calls = log.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"install -d -m 0750 -o alice -g audiousers {root!s}/state", calls)
            self.assertEqual(sum("install -d" in call for call in calls), 1)

    def test_pulse_ignore_rule_is_installed_once(self) -> None:
        rules = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, rules, True)
        body = "\n".join([
            INSTALL_STEPS[0],
            "udevadm() { :; }",
            'sudo() { if [[ "$1" == udevadm ]]; then record "$*"; else command "$@"; fi; }',
            "install_pulse_ignore_motu",
        ])
        env = {"CDSP_AUTOMATION_UDEV_RULES_DIR": str(rules)}
        self._run(body, env=env)
        rule = (rules / "89-cdsp-pulse-ignore-motu.rules").read_text()
        self.assertIn('ATTRS{idVendor}=="07fd"', rule)
        self.assertIn('ATTRS{idProduct}=="000c"', rule)
        self.assertIn('ENV{PULSE_IGNORE}="1"', rule)
        self.assertEqual(self._steps(), ["udevadm control --reload-rules"])
        # Unchanged rule: nothing rewritten, udev left alone.
        self._run(body, env=env)
        self.assertEqual(self._steps(), [])

    def test_shairport_failure_explains_before_restoring_and_names_the_backup(self) -> None:
        """One ordered stream, because the ordering is the whole fix here."""
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "shairport-sync.conf"
            config.write_text("general =\n{\n};\n", encoding="utf-8")
            body = "\n".join([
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
            ])
            environment = {
                "CDSP_AUTOMATION_SHAIRPORT_CONFIG": str(config),
                "RESTORE_STATUS": "1",
            }
            output = self._run(body, env=environment)
            events = []
            for line in output.splitlines():
                if line.startswith("EVENT other"):
                    events.append("EVENT")
                elif line.startswith("EVENT"):
                    events.append(line.split(" ", 1)[1])
                elif "restoring its previous volume settings" in line:
                    events.append("explained")
                elif line.startswith("Automatic restore failed"):
                    events.append("restore-failed")
            # The reason is printed before the restore is even attempted, and
            # the failure of the restore is reported separately afterwards.
            self.assertEqual(events, ["EVENT", "validate", "explained", "restore", "restore-failed"], output)
            self.assertIn(f"{config}.pre-airplay-volume-bridge holds the pre-install file", output)
            self.assertIn("status=1", output)

            environment["RESTORE_STATUS"] = "0"
            recovered = self._run(body, env=environment)
            self.assertIn("Shairport rejected the managed configuration", recovered)
            self.assertNotIn("Automatic restore failed", recovered)
            self.assertIn("status=1", recovered)

    def test_repository_never_names_a_single_deployment(self) -> None:
        """The installer is public; no one deployment's name may appear in it.

        Split on purpose: this file is scanned too, so a contiguous literal
        would make the assertion fail against its own source.
        """
        token = "ug" "lan"
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=REPOSITORY, capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertGreater(len(tracked), 30)
        offenders = [
            name for name in tracked
            if (REPOSITORY / name).is_file()
            and token in (REPOSITORY / name).read_text(encoding="utf-8", errors="ignore").lower()
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
