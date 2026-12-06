"""Tests for the Bunnify server macOS LaunchAgent."""

from __future__ import annotations

import subprocess
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from django.test import SimpleTestCase

from app.client import HealthStatus


class ServerAgentTests(SimpleTestCase):
    def test_format_agent_plist_matches_example_placeholders(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist

        root = Path(__file__).resolve().parents[1]
        example = (
            root / "etc" / "launchd" / "com.thehcma.bunnify.plist.example"
        ).read_text(encoding="utf-8")
        home = Path("/Users/test")
        expected = example.replace(
            "    <string>__BUNNIFY_SERVER__</string>\n"
            "    <string>--foreground</string>\n"
            "    <string>--noninteractive</string>\n"
            "    <string>--port</string>\n"
            "    <string>8000</string>\n"
            "    <string>--pid-dir</string>\n"
            "    <string>__HOME__/.local/share/bunnify/run/launchd</string>",
            "    <string>/opt/bunnify-server</string>\n"
            "    <string>--foreground</string>\n"
            "    <string>--noninteractive</string>\n"
            "    <string>--port</string>\n"
            "    <string>8000</string>\n"
            "    <string>--pid-dir</string>\n"
            "    <string>/Users/test/.local/share/bunnify/run/launchd</string>",
        ).replace("__HOME__", "/Users/test")
        self.assertEqual(
            format_agent_plist(
                home=home,
                program_arguments=[
                    "/opt/bunnify-server",
                    "--foreground",
                    "--noninteractive",
                    "--port",
                    "8000",
                    "--pid-dir",
                    "/Users/test/.local/share/bunnify/run/launchd",
                ],
            ),
            expected,
        )
        self.assertIn(AGENT_LABEL, expected)
        self.assertIn("<key>KeepAlive</key>", expected)
        self.assertIn("<key>RunAtLoad</key>", expected)

    def test_install_bootstraps_and_waits_for_health(self) -> None:
        from app.server_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=False),
                patch("app.server_agent.check_health", return_value=True),
                patch(
                    "app.server_agent._port_served_by_pid_dir",
                    side_effect=lambda port, pid_dir: pid_dir.name == "launchd",
                ),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                    timeout_s=1,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 0)
            self.assertTrue(plist.is_file())
            text = plist.read_text(encoding="utf-8")
            # install_agent resolves the program path (e.g. Windows'
            # 8.3-style TEMP dir names get expanded to their long form), so
            # compare against that same resolved form.
            self.assertIn(str(program.resolve()), text)
            self.assertIn("<string>8123</string>", text)
            self.assertIn(str(pid_dir), text)
            self.assertTrue(any(call[1] == "bootstrap" for call in ctl.calls))
            self.assertIn("listening at http://127.0.0.1:8123", stderr.getvalue())

    def test_install_writes_bookmarks_into_plist(self) -> None:
        from app.server_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            bookmarks = home / "custom" / "bookmarks.json"
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=False),
                patch("app.server_agent.check_health", return_value=True),
                patch(
                    "app.server_agent._port_served_by_pid_dir",
                    side_effect=lambda port, pid_dir: pid_dir.name == "launchd",
                ),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    bookmarks=bookmarks,
                    print_err=lambda _m: None,
                    program=program,
                    timeout_s=1,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 0)
            text = plist.read_text(encoding="utf-8")
            self.assertIn("--bookmarks", text)
            self.assertIn(str(bookmarks.resolve()), text)

    def test_install_stamps_build_marker_into_plist(self) -> None:
        from app.process_marker import BUILD_MARKER_FLAG, marker_from_arguments
        from app.server_agent import (
            AGENT_LABEL,
            _plist_program_arguments,
            install_agent,
        )

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=False),
                patch("app.server_agent.check_health", return_value=True),
                patch(
                    "app.server_agent._port_served_by_pid_dir",
                    side_effect=lambda port, pid_dir: pid_dir.name == "launchd",
                ),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=lambda _m: None,
                    program=program,
                    timeout_s=1,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 0)
            self.assertIn(BUILD_MARKER_FLAG, plist.read_text(encoding="utf-8"))

            argv = _plist_program_arguments(plist)
            assert argv is not None
            marker = marker_from_arguments(argv)
            assert marker is not None
            self.assertEqual(marker.component, "bunnify-server")

    def test_install_rejects_non_darwin(self) -> None:
        from app.server_agent import install_agent

        stderr = StringIO()
        code = install_agent(platform="linux", print_err=stderr.write)
        self.assertEqual(code, 1)
        self.assertIn("macOS", stderr.getvalue())

    def test_uninstall_removes_plist_and_bootouts(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, uninstall_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "bunnify-server"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[
                        str(program),
                        "--foreground",
                        "--noninteractive",
                        "--port",
                        "8000",
                        "--pid-dir",
                        str(home / "run" / "launchd"),
                    ],
                ),
                encoding="utf-8",
            )
            with patch("app.server_agent.stop_local_server") as stop:
                code = uninstall_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=home / "run" / "launchd",
                    platform="darwin",
                    print_err=lambda _m: None,
                )
            self.assertEqual(code, 0)
            self.assertFalse(plist.exists())
            self.assertFalse(ctl.loaded)
            self.assertTrue(any(call[1] == "bootout" for call in ctl.calls))
            stop.assert_called_once_with(
                home / "run" / "launchd",
                port=8000,
                port_timeout_s=5,
            )

    def test_run_agent_command_install_parses_port(self) -> None:
        from app.server_agent import run_agent_command

        with patch("app.server_agent.install_agent", return_value=0) as install:
            code = run_agent_command("install", ["--port", "9001"])
        self.assertEqual(code, 0)
        self.assertEqual(install.call_args.kwargs["port"], 9001)

    def test_install_rolls_back_plist_when_bootstrap_fails(self) -> None:
        from app.server_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=True),
                patch("app.server_agent._reload_agent", return_value=False),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 1)
            self.assertFalse(plist.exists())
            self.assertIn("launchctl bootstrap failed", stderr.getvalue())

    def test_install_rolls_back_plist_when_health_fails(self) -> None:
        from app.server_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=True),
                patch("app.server_agent.check_health", return_value=False),
                patch("app.server_agent._port_served_by_pid_dir", return_value=False),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=lambda _m: None,
                    program=program,
                    timeout_s=0.2,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 1)
            self.assertFalse(plist.exists())
            self.assertFalse(ctl.loaded)

    def test_install_restores_previous_plist_when_bootstrap_fails(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            COMMAND_NAME,
            format_agent_plist,
            install_agent,
        )

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            restored_pid_dir = home / "run" / "launchd-previous"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            previous_plist_text = format_agent_plist(
                home=home,
                program_arguments=[
                    str(program),
                    "--foreground",
                    "--noninteractive",
                    "--port",
                    "8000",
                    "--pid-dir",
                    str(restored_pid_dir),
                ],
            )
            plist.write_text(previous_plist_text, encoding="utf-8")
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server") as stop,
                patch("app.server_agent.port_is_free", return_value=True),
                patch("app.server_agent._reload_agent", return_value=False),
                patch(
                    "app.server_agent._wait_for_managed_health",
                    side_effect=lambda base_url, *, pid_dir, port, timeout_s: (
                        port == 8000 and pid_dir == restored_pid_dir
                    ),
                ),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                )
            self.assertEqual(code, 1)
            self.assertTrue(plist.is_file())
            self.assertEqual(plist.read_text(encoding="utf-8"), previous_plist_text)
            # The restored plist must actually be re-bootstrapped into
            # launchd, not just written to disk -- otherwise local mode is
            # left uninstalled despite the "restored" message below.
            self.assertTrue(ctl.loaded)
            self.assertIn(
                "restored the previous LaunchAgent configuration",
                stderr.getvalue(),
            )
            # Callers surface messages[-1] as the reported failure detail, so
            # the root-cause line must be last -- not just present anywhere.
            self.assertTrue(
                stderr.getvalue().endswith(
                    f"{COMMAND_NAME}: launchctl bootstrap failed for {plist}."
                ),
                stderr.getvalue(),
            )
            # _wait_for_managed_health is asserted (via side_effect) to have
            # been probed on the *restored* plist's port (8000) and pid_dir
            # (restored_pid_dir, distinct from the failed attempt's pid_dir),
            # proving install_agent re-derives both from the restored plist
            # rather than reusing the failed attempt's. Only one stop against
            # this pid_dir (the initial rollback stop, before the restore)
            # should run; a second one here would target the
            # just-restored (healthy) server instead.
            pid_dir_calls = [c for c in stop.call_args_list if c.args[0] == pid_dir]
            self.assertEqual(
                pid_dir_calls, [call(pid_dir, port=8123, port_timeout_s=5)]
            )

    def test_install_preserves_previous_plist_when_restore_also_fails(self) -> None:
        """A restore whose retry never becomes healthy must not delete the
        last-known-good plist -- it stays on disk (unloaded) so a later
        `install` can retry against it instead of leaving local mode with
        nothing to fall back to. Regression test for the bug fixed alongside
        `_rollback_outcome_message`: `_rollback_failed_install` used to call
        `plist.unlink(missing_ok=True)` unconditionally, even after a restore
        attempt, silently deleting a previously-working configuration.
        """
        from app.server_agent import AGENT_LABEL, format_agent_plist, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            restored_pid_dir = home / "run" / "launchd-previous"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            previous_plist_text = format_agent_plist(
                home=home,
                program_arguments=[
                    str(program),
                    "--foreground",
                    "--noninteractive",
                    "--port",
                    "8000",
                    "--pid-dir",
                    str(restored_pid_dir),
                ],
            )
            plist.write_text(previous_plist_text, encoding="utf-8")
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server") as stop,
                patch("app.server_agent.port_is_free", return_value=True),
                patch("app.server_agent._reload_agent", return_value=False),
                patch("app.server_agent._wait_for_managed_health", return_value=False),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                )
            self.assertEqual(code, 1)
            self.assertTrue(plist.is_file())
            self.assertEqual(plist.read_text(encoding="utf-8"), previous_plist_text)
            # "Kept on disk" must mean unloaded, not just present -- otherwise
            # the "(unloaded) ... local mode is now down" message would lie.
            self.assertFalse(ctl.loaded)
            self.assertIn(
                "kept the previous LaunchAgent configuration on disk",
                stderr.getvalue(),
            )
            self.assertIn(
                "local mode is now down",
                stderr.getvalue(),
            )
            # Cleanup after a failed restore must target the *restored*
            # plist's port (8000) and pid_dir (restored_pid_dir, distinct
            # from the failed attempt's pid_dir), not the failed attempt's.
            stop.assert_any_call(restored_pid_dir, port=8000, port_timeout_s=5)

    def test_install_removes_plist_when_fresh_install_never_becomes_healthy(
        self,
    ) -> None:
        """With no previous configuration to restore (fresh install), a
        failed rollback still removes the non-functional plist."""
        from app.server_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=True),
                patch("app.server_agent._reload_agent", return_value=False),
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                )
            self.assertEqual(code, 1)
            self.assertFalse(plist.exists())
            self.assertIn(
                "removed the non-functional LaunchAgent configuration",
                stderr.getvalue(),
            )

    def test_install_restores_previous_plist_when_health_check_fails(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            COMMAND_NAME,
            format_agent_plist,
            install_agent,
        )

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            restored_pid_dir = home / "run" / "launchd-previous"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            previous_plist_text = format_agent_plist(
                home=home,
                program_arguments=[
                    str(program),
                    "--foreground",
                    "--noninteractive",
                    "--port",
                    "8000",
                    "--pid-dir",
                    str(restored_pid_dir),
                ],
            )
            plist.write_text(previous_plist_text, encoding="utf-8")
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=True),
                patch(
                    "app.server_agent._wait_for_managed_health",
                    side_effect=lambda base_url, *, pid_dir, port, timeout_s: (
                        port == 8000 and pid_dir == restored_pid_dir
                    ),
                ),
            ):
                # `_reload_agent` is left un-mocked here (unlike the
                # bootstrap-failure test above) so this exercises the
                # *second* `_rollback_failed_install` call site -- the one
                # reached when the new plist loads but its server never
                # becomes healthy, which is the more common upgrade failure.
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                    timeout_s=0.2,
                )
            self.assertEqual(code, 1)
            self.assertTrue(plist.is_file())
            self.assertEqual(plist.read_text(encoding="utf-8"), previous_plist_text)
            # The restored plist must actually be re-bootstrapped into
            # launchd, not just written to disk -- otherwise local mode is
            # left uninstalled despite the "restored" message below.
            self.assertTrue(ctl.loaded)
            self.assertIn(
                "restored the previous LaunchAgent configuration",
                stderr.getvalue(),
            )
            self.assertTrue(
                stderr.getvalue().endswith(
                    f"{COMMAND_NAME}: server at http://127.0.0.1:8123 "
                    "did not become healthy."
                ),
                stderr.getvalue(),
            )

    def test_install_rejects_foreign_server_on_port(self) -> None:
        from app.server_agent import AGENT_LABEL, install_agent

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            stderr = StringIO()
            with (
                patch("app.server_agent.stop_local_server"),
                patch("app.server_agent.port_is_free", return_value=False),
                patch("app.server_agent.check_health", return_value=True),
                patch("app.server_agent._port_served_by_pid_dir", return_value=False),
            ):
                code = install_agent(
                    home=home,
                    pid_dir=pid_dir,
                    platform="darwin",
                    port=8123,
                    print_err=stderr.write,
                    program=program,
                )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 1)
            self.assertFalse(plist.exists())
            self.assertIn("another Bunnify server", stderr.getvalue())

    def test_upgrade_agent_preserves_port_and_bookmarks(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, upgrade_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "run" / "launchd"
            bookmarks = home / "custom" / "bookmarks.json"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[
                        str(program),
                        "--foreground",
                        "--noninteractive",
                        "--port",
                        "8123",
                        "--pid-dir",
                        str(pid_dir),
                        "--bookmarks",
                        str(bookmarks),
                    ],
                ),
                encoding="utf-8",
            )
            with patch("app.server_agent.install_agent", return_value=0) as install:
                code = upgrade_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=lambda _m: None,
                )
            self.assertEqual(code, 0)
            install.assert_called_once()
            self.assertEqual(install.call_args.kwargs["port"], 8123)
            self.assertEqual(install.call_args.kwargs["bookmarks"], bookmarks)

    def test_upgrade_agent_unescapes_xml_entities_in_plist(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, upgrade_agent

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "bunnify-server"
            _write_executable(program)
            pid_dir = home / "Smith&Co" / "run" / "launchd"
            bookmarks = home / "Smith&Co" / "bookmarks.json"
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[
                        str(program),
                        "--foreground",
                        "--noninteractive",
                        "--port",
                        "8123",
                        "--pid-dir",
                        str(pid_dir),
                        "--bookmarks",
                        str(bookmarks),
                    ],
                ),
                encoding="utf-8",
            )
            with patch("app.server_agent.install_agent", return_value=0) as install:
                code = upgrade_agent(
                    home=home,
                    platform="darwin",
                    print_err=lambda _m: None,
                )
            self.assertEqual(code, 0)
            self.assertEqual(install.call_args.kwargs["bookmarks"], bookmarks)
            self.assertEqual(install.call_args.kwargs["pid_dir"], None)
            self.assertEqual(
                install.call_args.kwargs["port"],
                8123,
            )
            self.assertEqual(
                str(install.call_args.kwargs["bookmarks"]),
                str(bookmarks),
            )

    def test_status_agent_reports_loaded_healthy(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, status_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bunnify-server"
            _write_executable(program)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[
                        str(program),
                        "--foreground",
                        "--noninteractive",
                        "--port",
                        "8123",
                        "--pid-dir",
                        str(home / "run" / "launchd"),
                    ],
                ),
                encoding="utf-8",
            )
            stdout = StringIO()
            with (
                patch(
                    "app.server_agent.fetch_health",
                    return_value=HealthStatus(ok=True),
                ),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_fn=stdout.write,
                )
            self.assertEqual(code, 0)
            output = stdout.getvalue()
            self.assertIn("healthy: yes", output)
            self.assertIn("launchd: loaded", output)
            self.assertIn("url: http://127.0.0.1:8123", output)

    def test_server_cli_dispatches_install(self) -> None:
        from app.server_cli import main

        with patch("app.server_agent.run_agent_command", return_value=0) as run:
            code = main(["install", "--port", "8000"])
        self.assertEqual(code, 0)
        run.assert_called_once_with("install", ["--port", "8000"])

    def test_wait_for_managed_health_accepts_port_file_match(self) -> None:
        from app.server_agent import _wait_for_managed_health

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            port_file = pid_dir / ".bunnify.port"
            port_file.write_text("8123", encoding="utf-8")
            with (
                patch("app.server_agent.check_health", return_value=True),
                patch("app.server_agent._port_served_by_pid_dir", return_value=False),
                patch("app.server_agent.time.sleep"),
            ):
                healthy = _wait_for_managed_health(
                    "http://127.0.0.1:8123",
                    pid_dir=pid_dir,
                    port=8123,
                    timeout_s=1.0,
                )
        self.assertTrue(healthy)

    def test_managed_port_file_matches_reads_recorded_port(self) -> None:
        from app.server_agent import _managed_port_file_matches

        with TemporaryDirectory() as tmp:
            port_file = Path(tmp) / ".bunnify.port"
            port_file.write_text("8123\n", encoding="utf-8")
            self.assertTrue(_managed_port_file_matches(port_file, 8123))
            self.assertFalse(_managed_port_file_matches(port_file, 9000))


class ServerProgramArgumentsTests(SimpleTestCase):
    """The agent runs the install that runs the command, not the first on PATH."""

    def _install(self, root: Path, name: str) -> Path:
        python = _write_executable(root / name / "bin" / "python")
        _write_executable(root / name / "bin" / "bunnify-server")
        return python

    def test_a_decoy_first_on_path_does_not_win(self) -> None:
        from app.server_agent import server_program_arguments

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            python = self._install(root, "pipx")
            decoy = _write_executable(root / "decoy" / "bunnify-server")
            with patch("app.server_agent.shutil.which", return_value=str(decoy)):
                argv = server_program_arguments(environ={}, executable=str(python))
            self.assertEqual(argv, [str(python.parent / "bunnify-server")])

    def test_the_environment_variable_is_a_deliberate_choice(self) -> None:
        from app.server_agent import PROGRAM_ENV_VAR, server_program_arguments

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            python = self._install(root, "pipx")
            chosen = _write_executable(root / "checkout" / "bunnify-server")
            argv = server_program_arguments(
                environ={PROGRAM_ENV_VAR: str(chosen)}, executable=str(python)
            )
            self.assertEqual(argv, [str(chosen)])

    def test_path_is_the_fallback_without_a_console_script(self) -> None:
        from app.server_agent import server_program_arguments

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            python = _write_executable(root / "plain" / "bin" / "python")
            found = _write_executable(root / "other" / "bunnify-server")
            with patch("app.server_agent.shutil.which", return_value=str(found)):
                argv = server_program_arguments(environ={}, executable=str(python))
            self.assertEqual(argv, [str(found)])

    def test_the_module_is_the_last_resort(self) -> None:
        from app.server_agent import server_program_arguments

        with TemporaryDirectory() as tmp:
            python = _write_executable(Path(tmp) / "plain" / "bin" / "python")
            with patch("app.server_agent.shutil.which", return_value=None):
                argv = server_program_arguments(environ={}, executable=str(python))
            self.assertEqual(argv, [str(python.resolve()), "-m", "app.server_cli"])

    def test_an_environment_pin_is_recorded_in_the_plist(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            PROGRAM_ENV_VAR,
            _choose_program,
            _plist_program_pinned,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            chosen = _write_executable(home / "checkout" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            argv, pinned = _choose_program(
                None,
                plist=plist,
                err=lambda _m: None,
                environ={PROGRAM_ENV_VAR: str(chosen)},
            )
            self.assertEqual((argv, pinned), ([str(chosen)], True))
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=argv or [], pinned=True
                ),
                encoding="utf-8",
            )
            self.assertTrue(_plist_program_pinned(plist))

    def test_a_pin_survives_an_upgrade_that_does_not_set_the_variable(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            pinned_program = _write_executable(home / "checkout" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(pinned_program), "--port", "8123"],
                    pinned=True,
                ),
                encoding="utf-8",
            )
            argv, pinned = _choose_program(
                None, plist=plist, err=lambda _m: None, environ={}
            )
            self.assertEqual((argv, pinned), ([str(pinned_program)], True))

    def test_auto_clears_the_pin(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            PROGRAM_AUTO,
            PROGRAM_ENV_VAR,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            pinned_program = _write_executable(home / "checkout" / "bunnify-server")
            discovered = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(pinned_program)], pinned=True
                ),
                encoding="utf-8",
            )
            with patch("app.server_agent.shutil.which", return_value=str(discovered)):
                argv, pinned = _choose_program(
                    None,
                    plist=plist,
                    err=lambda _m: None,
                    environ={PROGRAM_ENV_VAR: PROGRAM_AUTO},
                )
            self.assertFalse(pinned)
            self.assertNotEqual(argv, [str(pinned_program)])

    def test_a_missing_pinned_program_falls_back_and_says_so(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            gone = home / "checkout" / "bunnify-server"
            discovered = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(gone)], pinned=True
                ),
                encoding="utf-8",
            )
            messages: list[str] = []
            with patch("app.server_agent.shutil.which", return_value=str(discovered)):
                argv, pinned = _choose_program(
                    None, plist=plist, err=messages.append, environ={}
                )
            self.assertFalse(pinned)
            self.assertIsNotNone(argv)
            self.assertIn("pinned program", "\n".join(messages))

    def test_a_broken_plist_is_not_pinned(self) -> None:
        from app.server_agent import _plist_program_pinned

        with TemporaryDirectory() as tmp:
            plist = Path(tmp) / "agent.plist"
            plist.write_text("<?xml version='1.0'?><plist><dict>", encoding="utf-8")
            self.assertFalse(_plist_program_pinned(plist))
            plist.write_bytes(
                b'<?xml version="1.0"?><plist version="1.0"><array/></plist>'
            )
            self.assertFalse(_plist_program_pinned(plist))
            self.assertFalse(_plist_program_pinned(Path(tmp) / "missing.plist"))
            # Structural failures inside the parser (an empty stack) too.
            plist.write_bytes(
                b'<?xml version="1.0"?><plist version="1.0"><key>x</key></plist>'
            )
            self.assertFalse(_plist_program_pinned(plist))
            # A binary plist is valid and its arguments are read.
            import plistlib

            from app.server_agent import _plist_program_arguments

            plist.write_bytes(
                plistlib.dumps({"ProgramArguments": ["/x"]}, fmt=plistlib.FMT_BINARY)
            )
            self.assertEqual(_plist_program_arguments(plist), ["/x"])

    def test_a_path_with_a_placeholder_token_comes_out_unchanged(self) -> None:
        from app.server_agent import _plist_program_arguments, format_agent_plist

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = "/tmp/__PINNED__/__HOME__/bunnify-server"
            plist = home / "agent.plist"
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[program, "--port", "8123"],
                    pinned=True,
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                _plist_program_arguments(plist), [program, "--port", "8123"]
            )

    def test_an_explicit_program_equal_to_the_pin_keeps_the_pin(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            pinned_program = _write_executable(home / "checkout" / "bunnify-server")
            other = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(pinned_program), "--port", "8123"],
                    pinned=True,
                ),
                encoding="utf-8",
            )
            same = _choose_program(
                [str(pinned_program)], plist=plist, err=lambda _m: None, environ={}
            )
            self.assertEqual(same, ([str(pinned_program)], True))
            different = _choose_program(
                [str(other)], plist=plist, err=lambda _m: None, environ={}
            )
            self.assertEqual(different, ([str(other)], False))

    def test_the_same_program_through_a_symlink_keeps_the_pin(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            real = _write_executable(home / "checkout" / "bunnify-server")
            link = home / "bin" / "bunnify-server"
            link.parent.mkdir()
            try:
                link.symlink_to(real)
            except OSError:
                self.skipTest("symlinks are not available here")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(real)], pinned=True
                ),
                encoding="utf-8",
            )
            argv, pinned = _choose_program(
                [str(link)], plist=plist, err=lambda _m: None, environ={}
            )
            self.assertEqual(argv, [str(link)])
            self.assertTrue(pinned)

    def test_a_home_with_a_placeholder_token_comes_out_unchanged(self) -> None:
        from app.server_agent import _plist_string, format_agent_plist

        home = Path("/Users/__PROGRAM_ARGUMENTS__")
        text = format_agent_plist(
            home=home, program_arguments=["/x/bunnify-server"], pinned=True
        )
        self.assertEqual(
            _plist_string(text, "StandardErrorPath"),
            "/Users/__PROGRAM_ARGUMENTS__/Library/Logs/bunnify.err.log",
        )
        self.assertEqual(text.count("<string>/x/bunnify-server</string>"), 1)

    def test_an_auto_environment_clears_the_pin_for_an_explicit_program(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            PROGRAM_AUTO,
            PROGRAM_ENV_VAR,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = _write_executable(home / "checkout" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(program)], pinned=True
                ),
                encoding="utf-8",
            )
            auto = _choose_program(
                [str(program)],
                plist=plist,
                err=lambda _m: None,
                environ={PROGRAM_ENV_VAR: PROGRAM_AUTO},
            )
            self.assertEqual(auto, ([str(program)], False))
            unset = _choose_program(
                [str(program)], plist=plist, err=lambda _m: None, environ={}
            )
            self.assertEqual(unset, ([str(program)], True))

    def test_keeping_a_pin_that_differs_says_so(self) -> None:
        from app.server_agent import (
            AGENT_LABEL,
            _choose_program,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            pinned_program = _write_executable(home / "checkout" / "bunnify-server")
            discovered = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / f"{AGENT_LABEL}.plist"
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(pinned_program)], pinned=True
                ),
                encoding="utf-8",
            )
            messages: list[str] = []
            with patch("app.server_agent.shutil.which", return_value=str(discovered)):
                argv, pinned = _choose_program(
                    None, plist=plist, err=messages.append, environ={}
                )
            self.assertEqual((argv, pinned), ([str(pinned_program)], True))
            text = "\n".join(messages)
            self.assertIn("keeping the pinned program", text)
            self.assertIn("BUNNIFY_SERVER_PROGRAM=auto", text)

    def test_upgrade_says_when_the_program_changed(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, upgrade_agent

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = _write_executable(home / "checkout" / "bunnify-server")
            new = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)

            def write(program: Path) -> str:
                return format_agent_plist(
                    home=home, program_arguments=[str(program), "--port", "8123"]
                )

            plist.write_text(write(old), encoding="utf-8")

            def fake_install(**_kwargs: object) -> int:
                plist.write_text(write(new), encoding="utf-8")
                return 0

            messages: list[str] = []
            with patch("app.server_agent.install_agent", side_effect=fake_install):
                code = upgrade_agent(
                    home=home, platform="darwin", print_err=messages.append
                )
            self.assertEqual(code, 0)
            self.assertIn(f"program changed: {old} -> {new}", "\n".join(messages))

    def test_upgrade_is_quiet_when_the_program_is_unchanged(self) -> None:
        from app.server_agent import AGENT_LABEL, format_agent_plist, upgrade_agent

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = _write_executable(home / "pipx" / "bunnify-server")
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home, program_arguments=[str(program), "--port", "8123"]
                ),
                encoding="utf-8",
            )
            messages: list[str] = []
            with patch("app.server_agent.install_agent", return_value=0):
                upgrade_agent(home=home, platform="darwin", print_err=messages.append)
            self.assertNotIn("program changed", "\n".join(messages))


class _FakeLaunchctl:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.loaded = False

    def __call__(
        self, argv: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if len(argv) >= 2 and argv[1] == "print":
            return subprocess.CompletedProcess(argv, 0 if self.loaded else 1, "", "")
        if len(argv) >= 2 and argv[1] == "bootstrap":
            self.loaded = True
        if len(argv) >= 2 and argv[1] == "bootout":
            self.loaded = False
        return subprocess.CompletedProcess(argv, 0, "", "")


def _write_executable(path: Path, *, content: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


class ServerOriginTests(SimpleTestCase):
    def _home_with_program(self, home: Path, program: Path) -> None:
        from app.server_agent import agent_plist_path, format_agent_plist

        plist = agent_plist_path(home=home)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(
            format_agent_plist(home=home, program_arguments=[str(program)]),
            encoding="utf-8",
        )

    def test_a_pipx_venv_program_is_the_pipx_install(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / ".local/pipx/venvs/bunnify/bin/bunnify-server"
            program.parent.mkdir(parents=True)
            program.write_text("", encoding="utf-8")
            self._home_with_program(home, program)
            origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.kind, "pipx")
        self.assertIn("pipx install", origin.describe())

    def test_a_program_in_a_source_checkout_names_the_checkout(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            root = Path(tmp) / "src" / "bunnify"
            (root / "app").mkdir(parents=True)
            (root / "scripts").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\nname = "bunnify"\n', encoding="utf-8"
            )
            program = root / "scripts" / "bunnify-server"
            program.write_text("", encoding="utf-8")
            self._home_with_program(home, program)
            origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.kind, "checkout")
        self.assertEqual(Path(origin.root or "").name, "bunnify")
        self.assertIn("source checkout", origin.describe())

    def test_any_other_program_is_reported_as_is(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            program = Path(tmp) / "elsewhere" / "bunnify-server"
            program.parent.mkdir()
            program.write_text("", encoding="utf-8")
            self._home_with_program(home, program)
            origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.port, 8000)
        self.assertEqual(origin.kind, "other")
        self.assertEqual(origin.describe(), str(program))

    def test_no_plist_means_no_origin(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            self.assertIsNone(describe_server_origin(home=Path(tmp)))

    def test_upgrade_hint_depends_on_where_the_server_runs(self) -> None:
        import shlex

        from app.server_agent import ServerOrigin, server_upgrade_hint

        # Deterministic whatever PIPX_BIN_DIR the test process inherited.
        with patch.dict("os.environ", {"PIPX_BIN_DIR": "/opt/my bin"}):
            command = shlex.quote(str(Path("/opt/my bin") / "bunnify-server"))
            clear_pin = f"BUNNIFY_SERVER_PROGRAM=auto {command} upgrade"
            self.assertEqual(server_upgrade_hint(None), "Run: bunnify-server upgrade")
            self.assertEqual(
                server_upgrade_hint(ServerOrigin("pipx", "/p", "/q")),
                "Run: bunnify-server upgrade",
            )
            # A checkout always clears the pin: one inherited from the shell
            # would otherwise keep the server on the checkout too.
            for pinned in (False, True):
                checkout = server_upgrade_hint(
                    ServerOrigin("checkout", "/s/b", "/q", "/s", pinned=pinned)
                )
                self.assertIn("source checkout (/s)", checkout)
                self.assertIn(f"`{clear_pin}`", checkout)
            elsewhere = server_upgrade_hint(
                ServerOrigin("other", "/opt/old/bin/bunnify-server", "/q", pinned=True)
            )
            self.assertIn("pinned to /opt/old/bin/bunnify-server", elsewhere)
            self.assertIn(f"`{clear_pin}`", elsewhere)
            pipx_pinned = server_upgrade_hint(
                ServerOrigin("pipx", "/p", "/q", pinned=True)
            )
            self.assertIn(f"`{clear_pin}`", pipx_pinned)

    def test_ownership_uses_the_pid_dir_recorded_in_the_plist(self) -> None:
        from app.server_agent import (
            agent_plist_path,
            describe_server_origin,
            format_agent_plist,
            server_origin_for_url,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            program = Path(tmp) / "bin" / "bunnify-server"
            program.parent.mkdir()
            program.write_text("", encoding="utf-8")
            custom = Path(tmp) / "custom-run"
            plist = agent_plist_path(home=home)
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program), "--pid-dir", str(custom)],
                ),
                encoding="utf-8",
            )
            origin = describe_server_origin(home=home)
            assert origin is not None
            self.assertEqual(origin.pid_dir, str(custom))
            with (
                patch("app.server_agent.describe_server_origin", return_value=origin),
                patch(
                    "app.server_agent._port_served_by_pid_dir", return_value=True
                ) as owned,
            ):
                self.assertEqual(server_origin_for_url("http://127.0.0.1:8000"), origin)
            owned.assert_called_once_with(8000, custom)

    def test_ownership_falls_back_to_the_default_pid_dir(self) -> None:
        from app.server_agent import (
            ServerOrigin,
            launchd_pid_dir,
            server_origin_for_url,
        )

        origin = ServerOrigin("pipx", "/p", "/q", port=8000)
        with (
            patch("app.server_agent.describe_server_origin", return_value=origin),
            patch(
                "app.server_agent._port_served_by_pid_dir", return_value=True
            ) as owned,
        ):
            server_origin_for_url("http://127.0.0.1:8000")
        owned.assert_called_once_with(8000, launchd_pid_dir())

    def test_a_non_table_project_is_not_a_bunnify_checkout(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "work" / "broken"
            (broken / "app").mkdir(parents=True)
            (broken / "bin").mkdir()
            (broken / "pyproject.toml").write_text(
                'project = "broken"\n', encoding="utf-8"
            )
            program = broken / "bin" / "bunnify-server"
            program.write_text("", encoding="utf-8")
            home = root / "home"
            self._home_with_program(home, program)
            origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.kind, "other")

    def test_an_unrelated_project_is_not_a_bunnify_checkout(self) -> None:
        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            widget = root / "work" / "widget"
            (widget / "app").mkdir(parents=True)
            (widget / ".venv" / "bin").mkdir(parents=True)
            (widget / "pyproject.toml").write_text(
                '[project]\nname = "widget"\n', encoding="utf-8"
            )
            program = widget / ".venv" / "bin" / "bunnify-server"
            program.write_text("", encoding="utf-8")
            home = root / "home"
            self._home_with_program(home, program)
            origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.kind, "other")

    def test_every_origin_kind_records_the_pin(self) -> None:
        from app.server_agent import (
            agent_plist_path,
            describe_server_origin,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "src" / "bunnify"
            (checkout / "app").mkdir(parents=True)
            (checkout / "scripts").mkdir()
            (checkout / "pyproject.toml").write_text(
                '[project]\nname = "bunnify"\n', encoding="utf-8"
            )
            pipx = root / ".local/pipx/venvs/bunnify/bin"
            pipx.mkdir(parents=True)
            other = root / "elsewhere"
            other.mkdir()
            programs = {
                "checkout": checkout / "scripts" / "bunnify-server",
                "pipx": pipx / "bunnify-server",
                "other": other / "bunnify-server",
            }
            for kind, program in programs.items():
                program.write_text("", encoding="utf-8")
                home = root / f"home-{kind}"
                plist = agent_plist_path(home=home)
                plist.parent.mkdir(parents=True)
                plist.write_text(
                    format_agent_plist(
                        home=home, program_arguments=[str(program)], pinned=True
                    ),
                    encoding="utf-8",
                )
                with self.subTest(kind=kind):
                    origin = describe_server_origin(home=home)
                    assert origin is not None
                    self.assertEqual(origin.kind, kind)
                    self.assertTrue(origin.pinned)

    def test_a_custom_pipx_home_is_still_the_pipx_install(self) -> None:
        import os

        from app.server_agent import describe_server_origin

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipx_home = root / "opt" / "apps"
            program = pipx_home / "venvs" / "bunnify" / "bin" / "bunnify-server"
            program.parent.mkdir(parents=True)
            program.write_text("", encoding="utf-8")
            home = root / "home"
            self._home_with_program(home, program)
            with patch.dict(os.environ, {"PIPX_HOME": str(pipx_home)}):
                origin = describe_server_origin(home=home)
        assert origin is not None
        self.assertEqual(origin.kind, "pipx")

    def test_origin_records_a_pinned_program(self) -> None:
        from app.server_agent import (
            agent_plist_path,
            describe_server_origin,
            format_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "elsewhere" / "bunnify-server"
            program.parent.mkdir()
            program.write_text("", encoding="utf-8")
            plist = agent_plist_path(home=home)
            plist.parent.mkdir(parents=True)
            for pinned in (True, False):
                plist.write_text(
                    format_agent_plist(
                        home=home, program_arguments=[str(program)], pinned=pinned
                    ),
                    encoding="utf-8",
                )
                origin = describe_server_origin(home=home)
                assert origin is not None
                self.assertEqual(origin.pinned, pinned)

    def test_origin_for_url_needs_this_machine_the_port_and_an_owned_listener(
        self,
    ) -> None:
        from app.server_agent import ServerOrigin, server_origin_for_url

        origin = ServerOrigin("pipx", "/p", "/q", port=8000)
        with patch("app.server_agent.describe_server_origin", return_value=origin):
            with patch("app.server_agent._port_served_by_pid_dir", return_value=True):
                self.assertEqual(server_origin_for_url("http://127.0.0.1:8000"), origin)
                self.assertEqual(server_origin_for_url("http://localhost:8000"), origin)
                self.assertIsNone(server_origin_for_url("http://127.0.0.1:8765"))
                self.assertIsNone(server_origin_for_url("http://localhost"))
                self.assertIsNone(server_origin_for_url("http://127.0.0.1:99999"))
                # Another machine on the same port is not this LaunchAgent's server.
                self.assertIsNone(server_origin_for_url("http://remote.example:8000"))
            with patch("app.server_agent._port_served_by_pid_dir", return_value=False):
                # A plist left on disk, or a manually started server on the
                # port, is not a listener the LaunchAgent owns.
                self.assertIsNone(server_origin_for_url("http://127.0.0.1:8000"))
        with patch("app.server_agent.describe_server_origin", return_value=None):
            self.assertIsNone(server_origin_for_url("http://127.0.0.1:8000"))


class StatusBuildTests(SimpleTestCase):
    """``status_agent`` reports the running server's build, not the CLI's."""

    def _status(
        self,
        *,
        healthy: bool,
        server: HealthStatus | None,
        local: tuple[str, str] = ("1.4.0", "newnewnewnew"),
        checkout: bool = False,
        owns_listener: bool = True,
    ) -> tuple[int, str]:
        from app.server_agent import AGENT_LABEL, format_agent_plist, status_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            if checkout:
                root = home / "src" / "bunnify"
                (root / "app").mkdir(parents=True)
                (root / "scripts").mkdir()
                (root / "pyproject.toml").write_text(
                    '[project]\nname = "bunnify"\n', encoding="utf-8"
                )
                program = root / "scripts" / "bunnify-server"
            else:
                program = home / "elsewhere" / "bunnify-server"
                program.parent.mkdir()
            _write_executable(program)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program), "--port", "8123"],
                ),
                encoding="utf-8",
            )
            stdout = StringIO()
            with (
                patch(
                    "app.server_agent._port_served_by_pid_dir",
                    return_value=owns_listener,
                ),
                patch(
                    "app.server_agent.fetch_health",
                    return_value=server if healthy else HealthStatus(ok=False),
                ),
                patch(
                    "app.server_agent.build_version",
                    return_value=f"{local[0]} ({local[1]})",
                ),
                patch("app.coherence.get_build_info", return_value=local),
                patch("app.coherence.get_commit_timestamp", return_value=""),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                )
            return code, stdout.getvalue().replace(str(program), "<program>")

    def test_an_older_running_server_is_a_warning_with_the_fix(self) -> None:
        code, output = self._status(
            healthy=True,
            server=HealthStatus(ok=True, version="1.3.0", commit="oldoldoldold"),
        )
        self.assertEqual(code, 0)
        self.assertIn("version: 1.3.0 (oldoldoldold)", output)
        self.assertIn("cli: 1.4.0 (newnewnewnew)", output)
        self.assertIn("runs_from: <program>", output)
        self.assertIn(
            "warning: the running server (1.3.0 (oldoldoldold)) is older", output
        )
        self.assertIn("Run: bunnify-server upgrade", output)

    def test_a_checkout_hint_needs_the_agent_to_own_the_listener(self) -> None:
        older = HealthStatus(ok=True, version="1.3.0", commit="oldoldoldold")
        _code, owned = self._status(healthy=True, server=older, checkout=True)
        self.assertIn("source checkout", owned.split("warning:")[1])
        # A manually started server answers on the agent's port: the plist's
        # checkout is still where the agent runs from, but not what to update.
        _code, other = self._status(
            healthy=True, server=older, checkout=True, owns_listener=False
        )
        self.assertIn("runs_from: source checkout", other)
        self.assertIn("Run: bunnify-server upgrade", other)
        self.assertNotIn("source checkout", other.split("warning:")[1])

    def test_one_probe_decides_health_and_the_version_line(self) -> None:
        # A server that is not healthy never reads "healthy: yes" next to
        # "version: unknown", and the exit code agrees with the first line.
        code, output = self._status(healthy=False, server=HealthStatus(ok=False))
        self.assertIn("healthy: no", output)
        self.assertIn("version: unknown", output)
        self.assertEqual(code, 1)

    def test_the_same_version_with_another_commit_is_a_mismatch_not_older(self) -> None:
        other = HealthStatus(ok=True, version="1.4.0", commit="otherotherot")
        _code, output = self._status(healthy=True, server=other)
        warning = output.split("warning:")[1]
        self.assertIn("different build", warning)
        self.assertIn("unknown", warning)
        self.assertNotIn("older", warning)

    def test_an_unknown_revision_on_either_side_is_not_a_mismatch(self) -> None:
        for server_commit, local in (
            ("unknown", ("1.4.0", "newnewnewnew")),
            ("otherotherot", ("1.4.0", "unknown")),
        ):
            with self.subTest(server=server_commit, local=local):
                _code, output = self._status(
                    healthy=True,
                    server=HealthStatus(ok=True, version="1.4.0", commit=server_commit),
                    local=local,
                )
                self.assertNotIn("warning:", output)

    def test_a_matching_server_has_no_warning(self) -> None:
        _code, output = self._status(
            healthy=True,
            server=HealthStatus(ok=True, version="1.4.0", commit="newnewnewnew"),
        )
        self.assertIn("version: 1.4.0 (newnewnewnew)", output)
        self.assertNotIn("warning:", output)

    def test_a_newer_running_server_is_noted(self) -> None:
        _code, output = self._status(
            healthy=True,
            server=HealthStatus(ok=True, version="1.5.0", commit="srvsrvsrvsrv"),
        )
        self.assertIn("is newer than this CLI", output)

    def test_an_unreachable_server_says_unknown_not_the_cli_build(self) -> None:
        code, output = self._status(healthy=False, server=None)
        self.assertEqual(code, 1)
        self.assertIn("version: unknown (the server is not reachable)", output)
        self.assertIn("cli: 1.4.0 (newnewnewnew)", output)
        self.assertNotIn("warning:", output)
