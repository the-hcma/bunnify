from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unittest import skipIf
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from django.test import SimpleTestCase

from app.coherence import ServerSkew
from app.server_agent import ServerOrigin
from app.spotty_bunny_about_info import AboutRuntimeInfo
from app.spotty_bunny_agent import TCC_PERMISSIONS, TccStatus
from app.spotty_bunny_cli import (
    LOG_ENV_VAR,
    SpottyBunnyEventTapError,
    main,
    run_spotty_bunny,
)
from app.spotty_bunny_history import (
    HistoryNavigator,
    append_history_line,
    apply_history_selector,
    load_history_lines,
)
from app.spotty_bunny_hotkey import (
    COMMAND_LEFT_KEYCODE,
    COMMAND_RIGHT_KEYCODE,
    CONTROL_LEFT_KEYCODE,
    CONTROL_RIGHT_KEYCODE,
    DEVICE_LEFT_COMMAND_MASK,
    DEVICE_LEFT_CONTROL_MASK,
    DEVICE_LEFT_OPTION_MASK,
    DEVICE_RIGHT_COMMAND_MASK,
    DEVICE_RIGHT_CONTROL_MASK,
    DEVICE_RIGHT_OPTION_MASK,
    ESCAPE_KEYCODE,
    OPTION_LEFT_KEYCODE,
    OPTION_RIGHT_KEYCODE,
    PAGE_DOWN_KEYCODE,
    PAGE_UP_KEYCODE,
    TAB_KEYCODE,
    ChordTracker,
    apply_control_event,
    apply_hid_snapshot,
    describe_key,
    page_selector_for_keycode,
    resolve_chord_keys,
    resolve_control_snapshot,
)
from app.spotty_bunny_quit import (
    WAKE_EVENT_SELECTOR,
    post_application_wake_event,
    quit_ns_app,
)
from app.spotty_bunny_tap_health import SpottyBunnyHealth
from bookmarks.macos_test_support import macos_only, pyobjc_available


class SpottyBunnyCliTests(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        log_dir = TemporaryDirectory()
        self.addCleanup(log_dir.cleanup)
        self.log_root = Path(log_dir.name)
        self.log_file = self.log_root / "spotty-bunny.log"
        env_patch = patch.dict(os.environ, {LOG_ENV_VAR: ""}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        data_patch = patch("app.spotty_bunny_cli.data_dir", return_value=self.log_root)
        data_patch.start()
        self.addCleanup(data_patch.stop)

    def tearDown(self) -> None:
        for name in (
            "app.spotty_bunny_app",
            "app.spotty_bunny_cli",
            "app.spotty_bunny_win32_app",
        ):
            logger = logging.getLogger(name)
            for handler in logger.handlers:
                handler.close()
            logger.handlers.clear()
        super().tearDown()

    def test_default_log_file_is_created(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main([]), 1)
        self.assertTrue(self.log_file.is_file())
        self.assertIn(str(self.log_file), stderr.getvalue())

    def test_default_log_level_is_info(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main([]), 1)
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_app").level,
            logging.INFO,
        )
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_cli").level,
            logging.INFO,
        )

    def test_env_log_file(self) -> None:
        custom = self.log_root / "from-env.log"
        stderr = StringIO()
        with (
            patch.dict(os.environ, {LOG_ENV_VAR: str(custom)}),
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--verbose"]), 1)
        self.assertIn("spotty-bunny starting", custom.read_text(encoding="utf-8"))

    def test_explicit_log_file_receives_debug(self) -> None:
        custom = self.log_root / "custom.log"
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--verbose", "--log-file", str(custom)]), 1)
        self.assertIn("spotty-bunny starting", custom.read_text(encoding="utf-8"))
        self.assertIn("log_level=DEBUG", custom.read_text(encoding="utf-8"))

    def test_help_exits_zero(self) -> None:
        stdout = StringIO()
        with (
            # The help text is platform-specific; this one asserts the macOS
            # wording (the Windows wording has its own test).
            patch("app.spotty_bunny_cli.sys.platform", "darwin"),
            patch("sys.stdout", stdout),
            self.assertRaises(SystemExit) as raised,
        ):
            main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        # argparse wraps to the terminal width; compare on collapsed whitespace.
        help_text = " ".join(stdout.getvalue().split())
        self.assertIn("search box", help_text)
        self.assertIn("spotty-bunny", help_text)
        self.assertIn("--log-file", help_text)
        self.assertIn("--log-level", help_text)
        self.assertIn("--verbose", help_text)
        self.assertIn("install", help_text)
        self.assertIn("uninstall", help_text)
        self.assertIn("LaunchAgent", help_text)

    def test_log_level_sets_logger(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--log-level", "INFO"]), 1)
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_app").level,
            logging.INFO,
        )
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_cli").level,
            logging.INFO,
        )

    def test_missing_pyobjc_prints_extra_hint(self) -> None:
        def boom() -> int:
            raise ImportError("No module named 'Cocoa'")

        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_cli._load_run_spotty_bunny_app", side_effect=boom),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(run_spotty_bunny(), 1)
        self.assertIn("bunnify[macos]", stderr.getvalue())
        self.assertIn("--force", stderr.getvalue())
        self.assertIn("bunnify onboard", stderr.getvalue())

    def test_help_describes_the_scheduled_task_on_windows(self) -> None:
        from app.spotty_bunny_cli import build_parser

        with patch("app.spotty_bunny_cli.sys.platform", "win32"):
            text = " ".join(build_parser().format_help().split())
        self.assertIn("Scheduled Task that starts at logon", text)
        self.assertIn("Hold one Control key and press the other", text)
        self.assertNotIn("macOS", text)
        self.assertNotIn("LaunchAgent", text)

    def test_help_describes_the_launch_agent_on_macos(self) -> None:
        from app.spotty_bunny_cli import build_parser

        with patch("app.spotty_bunny_cli.sys.platform", "darwin"):
            text = " ".join(build_parser().format_help().split())
        self.assertIn("macOS Spotlight-style search box", text)
        self.assertIn("login LaunchAgent", text)
        self.assertNotIn("Scheduled Task", text)

    def test_description_can_be_asked_for_a_platform(self) -> None:
        from app.spotty_bunny_cli import _description

        self.assertIn("Scheduled Task", _description("win32"))
        self.assertIn("LaunchAgent", _description("darwin"))

    def test_not_macos_prints_hint(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main([]), 1)
        self.assertIn("only available on macOS", stderr.getvalue())

    def test_windows_dispatches_to_win32_app(self) -> None:
        with (
            patch("app.spotty_bunny_cli.sys.platform", "win32"),
            patch(
                "app.spotty_bunny_cli._load_run_spotty_bunny_win32_app",
                return_value=lambda: 0,
            ),
        ):
            self.assertEqual(run_spotty_bunny(), 0)

    def test_windows_missing_pywin32_prints_extra_hint(self) -> None:
        def boom() -> int:
            raise ImportError("No module named 'win32api'")

        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "win32"),
            patch(
                "app.spotty_bunny_cli._load_run_spotty_bunny_win32_app",
                side_effect=boom,
            ),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(run_spotty_bunny(), 1)
        text = stderr.getvalue()
        self.assertIn("bunnify[windows]", text)
        self.assertIn("--force", text)

    def test_windows_hook_error_prints_hook_failed_message(self) -> None:
        from app.spotty_bunny_cli import SpottyBunnyHookError

        def boom() -> int:
            raise SpottyBunnyHookError("nope")

        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "win32"),
            patch(
                "app.spotty_bunny_cli._load_run_spotty_bunny_win32_app",
                return_value=boom,
            ),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(run_spotty_bunny(), 1)
        self.assertIn("could not listen for the hotkey chord", stderr.getvalue())

    def test_pid_tracking_runs_on_darwin_and_win32_not_elsewhere(self) -> None:
        # write_spotty_bunny_pid is mocked throughout -- a real call would
        # write to the developer's actual data dir (see issue #433).
        for platform, should_track in (
            ("darwin", True),
            ("win32", True),
            ("linux", False),
        ):
            with (
                self.subTest(platform=platform),
                patch("app.spotty_bunny_cli.sys.platform", platform),
                patch("app.spotty_bunny_cli.run_spotty_bunny", return_value=0),
                patch("app.spotty_bunny_cli.write_spotty_bunny_pid") as write_pid,
                patch("app.spotty_bunny_cli.atexit.register"),
            ):
                self.assertEqual(main([]), 0)
            self.assertEqual(write_pid.called, should_track)

    def test_spotty_bunny_shortcut_dispatches_extra_args(self) -> None:
        from app.cli import main as cli_main

        with patch("app.spotty_bunny_cli.main", return_value=1) as spotty:
            result = CliRunner().invoke(cli_main, ["spotty-bunny", "foo"])

        self.assertEqual(result.exit_code, 1, result.output)
        spotty.assert_called_once_with(["foo"])

    def test_spotty_bunny_shortcut_dispatches_to_cli(self) -> None:
        from app.cli import main as cli_main

        with patch("app.spotty_bunny_cli.main", return_value=1) as spotty:
            result = CliRunner().invoke(cli_main, ["spotty-bunny"])

        self.assertEqual(result.exit_code, 1, result.output)
        spotty.assert_called_once_with([])

    def test_install_subcommand_does_not_start_overlay(self) -> None:
        # sys.platform is pinned so this exercises the non-Windows dispatch
        # branch regardless of which OS actually runs the test suite (the
        # Windows counterpart below covers the win32 branch).
        with (
            patch("app.spotty_bunny_cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.install_agent", return_value=0) as inst,
        ):
            self.assertEqual(main(["install"]), 0)
        inst.assert_called_once_with()

    def test_install_subcommand_dispatches_to_win32_agent_on_windows(self) -> None:
        with (
            patch("app.spotty_bunny_cli.sys.platform", "win32"),
            patch("app.spotty_bunny_agent_win32.install_agent", return_value=0) as inst,
        ):
            self.assertEqual(main(["install"]), 0)
        inst.assert_called_once_with()

    def test_bunnify_spotty_bunny_install_forwards(self) -> None:
        from app.cli import main as cli_main

        with patch("app.spotty_bunny_cli.main", return_value=0) as spotty:
            result = CliRunner().invoke(cli_main, ["spotty-bunny", "install"])

        self.assertEqual(result.exit_code, 0, result.output)
        spotty.assert_called_once_with(["install"])

    def test_unknown_subcommand_prints_usage(self) -> None:
        stderr = StringIO()
        with patch("app.spotty_bunny_cli.sys.stderr", stderr):
            self.assertEqual(main(["not-a-command"]), 2)
        self.assertIn("unknown command", stderr.getvalue())
        self.assertIn("install", stderr.getvalue())

    def test_tap_failure_prints_permission_hint(self) -> None:
        def fail_tap() -> int:
            raise SpottyBunnyEventTapError("event tap was not created")

        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "darwin"),
            patch(
                "app.spotty_bunny_cli._load_run_spotty_bunny_app",
                return_value=fail_tap,
            ),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(run_spotty_bunny(), 1)
        self.assertIn("Accessibility", stderr.getvalue())
        self.assertIn("Input Monitoring", stderr.getvalue())

    def test_unwritable_log_file_falls_back_to_stderr(self) -> None:
        blocker = self.log_root / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        custom = blocker / "spotty-bunny.log"
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--log-file", str(custom)]), 1)
        text = stderr.getvalue()
        self.assertIn("cannot write log file", text)
        self.assertIn("logging to stderr only", text)
        self.assertIn("only available on macOS", text)

    def test_verbose_overrides_log_level(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--verbose", "--log-level", "ERROR"]), 1)
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_app").level,
            logging.DEBUG,
        )
        self.assertEqual(
            logging.getLogger("app.spotty_bunny_cli").level,
            logging.DEBUG,
        )

    def test_verbose_writes_debug_to_default_log_file(self) -> None:
        stderr = StringIO()
        with (
            patch("app.spotty_bunny_cli.sys.platform", "linux"),
            patch("app.spotty_bunny_cli.sys.stderr", stderr),
        ):
            self.assertEqual(main(["--verbose"]), 1)
        logged = self.log_file.read_text(encoding="utf-8")
        self.assertIn("spotty-bunny starting", logged)
        self.assertIn("log_level=DEBUG", logged)


class SpottyBunnyAboutInfoTests(SimpleTestCase):
    def test_about_link_spans_search_left_to_right(self) -> None:
        from app.spotty_bunny_about_info import about_link_spans

        text = "Repository: github.com/the-hcma/bunnify\nLicense: MIT License"
        spans = about_link_spans(
            text,
            (
                ("github.com/the-hcma/bunnify", "https://github.com/the-hcma/bunnify"),
                ("MIT License", "https://example.com/license"),
            ),
        )
        self.assertEqual(
            spans,
            (
                (
                    text.index("github.com/the-hcma/bunnify"),
                    len("github.com/the-hcma/bunnify"),
                    "https://github.com/the-hcma/bunnify",
                ),
                (
                    text.index("MIT License"),
                    len("MIT License"),
                    "https://example.com/license",
                ),
            ),
        )
        nested = about_link_spans(
            "github.com/the-hcma/bunnify",
            (
                ("github.com/the-hcma/bunnify", "https://repo"),
                ("bunnify", "https://skipped-if-before-cursor"),
            ),
        )
        self.assertEqual(
            nested,
            ((0, len("github.com/the-hcma/bunnify"), "https://repo"),),
        )

    def test_display_user_path_uses_tilde_for_home(self) -> None:
        from app.spotty_bunny_about_info import display_user_path

        home = Path.home()
        nested = home / ".config" / "bunnify" / "bookmarks.json"
        self.assertEqual(
            display_user_path(nested),
            "~/.config/bunnify/bookmarks.json",
        )

    def test_github_https_url_normalizes_remotes(self) -> None:
        from app.spotty_bunny_about_info import github_https_url

        expected = "https://github.com/acme/dots"
        self.assertEqual(github_https_url("git@github.com:acme/dots.git"), expected)
        self.assertEqual(
            github_https_url("https://github.com/acme/dots.git"),
            expected,
        )
        self.assertEqual(
            github_https_url("ssh://git@github.com/acme/dots.git"),
            expected,
        )
        self.assertEqual(
            github_https_url("git://github.com/acme/dots"),
            expected,
        )
        self.assertIsNone(github_https_url("https://gitlab.com/acme/dots.git"))

    def test_github_repo_url_for_path_reads_origin(self) -> None:
        from app.spotty_bunny_about_info import github_repo_url_for_path

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            (root / ".git").mkdir()
            self.assertEqual(
                github_repo_url_for_path(
                    bookmarks,
                    origin_url_for=lambda _workdir: "git@github.com:acme/dots.git",
                ),
                "https://github.com/acme/dots",
            )

    def test_github_repo_url_for_path_skips_non_git_dirs(self) -> None:
        from app.spotty_bunny_about_info import github_repo_url_for_path

        with TemporaryDirectory() as tmp:
            bookmarks = Path(tmp) / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            self.assertIsNone(github_repo_url_for_path(bookmarks))

    def test_handle_about_link_click_leaves_https_to_appkit(self) -> None:
        from app.spotty_bunny_about_info import handle_about_link_click

        def run(
            _argv: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            self.fail("https links must not call open -t")
            return subprocess.CompletedProcess([], 1, "", "")

        self.assertFalse(
            handle_about_link_click("https://github.com/the-hcma/bunnify", run=run)
        )

    def test_handle_about_link_click_opens_file_uri(self) -> None:
        from app.spotty_bunny_about_info import handle_about_link_click

        calls: list[list[str]] = []

        def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        # sys.platform is pinned so this exercises the ``open -t`` branch
        # regardless of which OS actually runs the test suite (the win32
        # start_file branch has its own tests, pinned the other way).
        with patch("app.spotty_bunny_about_info.sys.platform", "darwin"):
            self.assertTrue(
                handle_about_link_click("file:///tmp/bookmarks.json", run=run)
            )
        self.assertEqual(calls, [["open", "-t", "/tmp/bookmarks.json"]])

    def test_load_about_runtime_info_local_server_and_file_link(self) -> None:
        from app.spotty_bunny_about_info import load_about_runtime_info

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            env = {
                "BUNNIFY_BASE_URL": "http://127.0.0.1:9000",
                "BUNNIFY_BOOKMARKS": str(bookmarks),
                "BUNNIFY_MODE": "local",
                "XDG_CONFIG_HOME": str(root / "cfg"),
            }
            info = load_about_runtime_info(
                environ=env,
                origin_url_for=lambda _workdir: None,
            )
            self.assertTrue(info.bookmarks_uri.startswith("file:"))
            self.assertIn("bookmarks.json", info.bookmarks_display)
            self.assertIsNone(info.github_url)
            self.assertEqual(
                info.server_display,
                "Local server · http://127.0.0.1:9000",
            )
            self.assertEqual(info.server_url, "http://127.0.0.1:9000")

    def test_server_origin_must_match_the_checked_servers_port(self) -> None:
        from unittest.mock import patch

        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import _server_origin

        origin = ServerOrigin(
            "checkout", "/s/b/scripts/bunnify-server", "/p", "/s/b", 8000
        )
        for url, expected in (
            ("http://127.0.0.1:8000", origin),
            ("http://127.0.0.1:8765", None),
            ("http://localhost", None),
            ("http://127.0.0.1:99999", None),
        ):
            with (
                self.subTest(url=url),
                patch(
                    "app.spotty_bunny_about_info._server_agent_installed",
                    return_value=True,
                ),
                patch("app.server_agent.describe_server_origin", return_value=origin),
                patch("app.server_agent._port_served_by_pid_dir", return_value=True),
            ):
                self.assertEqual(_server_origin(url), expected)
        with patch(
            "app.spotty_bunny_about_info._server_agent_installed", return_value=False
        ):
            self.assertIsNone(_server_origin("http://127.0.0.1:8000"))

    def test_server_origin_is_collected_only_for_a_local_server(self) -> None:
        from unittest.mock import patch

        from app.client import HealthStatus
        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import load_about_runtime_info

        origin = ServerOrigin("pipx", "/p/bunnify-server", "/p")
        for mode, base_url, expected in (
            ("local", "http://127.0.0.1:8000", origin),
            ("remote", "https://bunnify.example.com", None),
        ):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp)
                bookmarks = root / "bookmarks.json"
                bookmarks.write_text("{}", encoding="utf-8")
                env = {
                    "BUNNIFY_BASE_URL": base_url,
                    "BUNNIFY_BOOKMARKS": str(bookmarks),
                    "BUNNIFY_MODE": mode,
                    "XDG_CONFIG_HOME": str(root / "cfg"),
                }
                with (
                    patch(
                        "app.spotty_bunny_about_info.fetch_health",
                        return_value=HealthStatus(ok=False),
                    ),
                    patch(
                        "app.spotty_bunny_about_info._server_origin",
                        return_value=origin,
                    ),
                    patch(
                        "app.spotty_bunny_about_info.spotty_self_stale",
                        return_value=False,
                    ),
                ):
                    info = load_about_runtime_info(
                        environ=env, origin_url_for=lambda _workdir: None
                    )
                self.assertEqual(info.server_origin, expected)

    def test_load_about_runtime_info_marks_server_skew(self) -> None:
        from unittest.mock import patch

        from app.client import HealthStatus
        from app.spotty_bunny_about_info import load_about_runtime_info

        health = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            env = {
                "BUNNIFY_BASE_URL": "http://127.0.0.1:8000",
                "BUNNIFY_BOOKMARKS": str(bookmarks),
                "BUNNIFY_MODE": "local",
                "XDG_CONFIG_HOME": str(root / "cfg"),
            }
            with (
                patch("app.spotty_bunny_about_info.fetch_health", return_value=health),
                patch(
                    "app.spotty_bunny_about_info._server_agent_installed",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_about_info.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
                patch("app.coherence.get_commit_timestamp", return_value=""),
                patch(
                    "app.spotty_bunny_about_info.get_commit_timestamp", return_value=""
                ),
                patch(
                    "app.spotty_bunny_about_info.spotty_self_stale",
                    return_value=False,
                ),
            ):
                info = load_about_runtime_info(
                    environ=env,
                    origin_url_for=lambda _workdir: None,
                )
            self.assertEqual(info.server_skew, "server_behind")
            self.assertFalse(info.self_stale)
            self.assertEqual(info.local_build_label, "0.10.0 (newnewnewnew)")
            self.assertEqual(info.server_mode, "local")
            self.assertTrue(info.server_agent_installed)
            self.assertEqual(info.server_build_label, "0.9.0 (oldoldoldold)")

    def test_load_about_runtime_info_no_skew_when_builds_match(self) -> None:
        from unittest.mock import patch

        from app.client import HealthStatus
        from app.spotty_bunny_about_info import load_about_runtime_info

        health = HealthStatus(ok=True, version="0.10.0", commit="newnewnewnew")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            env = {
                "BUNNIFY_BASE_URL": "http://127.0.0.1:8000",
                "BUNNIFY_BOOKMARKS": str(bookmarks),
                "BUNNIFY_MODE": "local",
                "XDG_CONFIG_HOME": str(root / "cfg"),
            }
            with (
                patch("app.spotty_bunny_about_info.fetch_health", return_value=health),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
                patch("app.coherence.get_commit_timestamp", return_value=""),
                patch(
                    "app.spotty_bunny_about_info.get_commit_timestamp", return_value=""
                ),
                patch(
                    "app.spotty_bunny_about_info.spotty_self_stale",
                    return_value=True,
                ),
            ):
                info = load_about_runtime_info(
                    environ=env,
                    origin_url_for=lambda _workdir: None,
                )
            self.assertEqual(info.server_skew, "match")
            self.assertTrue(info.self_stale)

    def test_load_about_runtime_info_remote_server_and_github(self) -> None:
        from app.spotty_bunny_about_info import load_about_runtime_info

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            env = {
                "BUNNIFY_BASE_URL": "https://bun.example.com",
                "BUNNIFY_BOOKMARKS": str(bookmarks),
                "BUNNIFY_MODE": "remote",
                "XDG_CONFIG_HOME": str(root / "cfg"),
            }
            info = load_about_runtime_info(
                environ=env,
                origin_url_for=lambda _workdir: "https://github.com/acme/dots.git",
            )
            self.assertEqual(info.github_url, "https://github.com/acme/dots")
            self.assertEqual(info.github_display, "github.com/acme/dots")
            self.assertEqual(
                info.server_display,
                "Remote server · https://bun.example.com",
            )
            self.assertEqual(info.server_mode, "remote")
            self.assertEqual(info.server_url, "https://bun.example.com")

    def test_load_about_runtime_info_survives_corrupt_config_toml(self) -> None:
        # A hand-edited/truncated config.toml must not kill the About panel
        # (reached from the AppKit main thread on a left-click of the
        # menu-bar bunny) -- load_preferences/resolve_base_url now raise
        # ConfigParseError instead of silently treating it as absent, so
        # load_about_runtime_info must catch that and degrade gracefully.
        from app.client import DEFAULT_BASE_URL
        from app.spotty_bunny_about_info import load_about_runtime_info

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bookmarks = root / "bookmarks.json"
            bookmarks.write_text("{}", encoding="utf-8")
            config_home = root / "cfg"
            config_toml = config_home / "bunnify" / "config.toml"
            config_toml.parent.mkdir(parents=True, exist_ok=True)
            config_toml.write_text("mode = local\n", encoding="utf-8")  # invalid
            env = {
                "BUNNIFY_BOOKMARKS": str(bookmarks),
                "XDG_CONFIG_HOME": str(config_home),
            }

            info = load_about_runtime_info(
                environ=env,
                origin_url_for=lambda _workdir: None,
            )

            self.assertEqual(info.server_url, DEFAULT_BASE_URL)

    def test_about_details_text_and_links(self) -> None:
        from app.spotty_bunny_about_info import (
            AboutRuntimeInfo,
            about_details_text_and_links,
        )

        runtime = AboutRuntimeInfo(
            bookmarks_display="~/.config/bunnify/bookmarks.json",
            bookmarks_uri="file:///Users/me/.config/bunnify/bookmarks.json",
            github_display="github.com/acme/repo",
            github_url="https://github.com/acme/repo",
            local_build_label="0.10.0 (abc123456789)",
            self_stale=False,
            server_agent_installed=False,
            server_build_label="0.10.0 (abc123456789)",
            server_display="Local server · http://127.0.0.1:8000",
            server_mode="local",
            server_skew="match",
            server_url="http://127.0.0.1:8000",
        )
        text, links = about_details_text_and_links(runtime)
        self.assertEqual(
            text,
            "Repository: github.com/the-hcma/bunnify\n"
            "License: MIT License\n"
            "Bookmarks: ~/.config/bunnify/bookmarks.json\n"
            "GitHub: github.com/acme/repo\n"
            "Local server · http://127.0.0.1:8000\n"
            "Server build: 0.10.0 (abc123456789)",
        )
        self.assertEqual(
            links,
            (
                (
                    "github.com/the-hcma/bunnify",
                    "https://github.com/the-hcma/bunnify",
                ),
                (
                    "MIT License",
                    "https://github.com/the-hcma/bunnify/blob/main/LICENSE",
                ),
                (
                    "~/.config/bunnify/bookmarks.json",
                    "file:///Users/me/.config/bunnify/bookmarks.json",
                ),
                ("github.com/acme/repo", "https://github.com/acme/repo"),
                ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
                ("0.10.0 (abc123456789)", "http://127.0.0.1:8000"),
            ),
        )

    def test_about_version_text_and_links(self) -> None:
        from app.spotty_bunny_about_info import about_version_text_and_links

        text, links = about_version_text_and_links("0.7.1", "3222872ccd01")
        self.assertEqual(text, "Version 0.7.1 · commit 3222872ccd01")
        self.assertEqual(
            links,
            (
                ("0.7.1", "https://pypi.org/project/bunnify/0.7.1/"),
                (
                    "3222872ccd01",
                    "https://github.com/the-hcma/bunnify/commit/3222872ccd01",
                ),
            ),
        )
        unknown_text, unknown_links = about_version_text_and_links("0.7.1", "unknown")
        self.assertEqual(unknown_text, "Version 0.7.1 · commit unknown")
        self.assertEqual(
            unknown_links,
            (("0.7.1", "https://pypi.org/project/bunnify/0.7.1/"),),
        )

    def test_open_path_in_text_editor_uses_open_t(self) -> None:
        from app.spotty_bunny_about_info import open_path_in_text_editor

        calls: list[list[str]] = []

        def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        path = Path("/tmp/bookmarks.json")
        with patch("app.spotty_bunny_about_info.sys.platform", "darwin"):
            self.assertTrue(open_path_in_text_editor(path, run=run))
        self.assertEqual(calls, [["open", "-t", path.as_posix()]])

    def test_open_path_in_text_editor_windows_uses_start_file(self) -> None:
        from app.spotty_bunny_about_info import open_path_in_text_editor

        calls: list[Path] = []

        def start_file(path: Path) -> None:
            calls.append(path)

        path = Path("C:\\Users\\a\\bookmarks.json")
        with patch("app.spotty_bunny_about_info.sys.platform", "win32"):
            self.assertTrue(open_path_in_text_editor(path, start_file=start_file))
        self.assertEqual(calls, [path])

    def test_open_path_in_text_editor_windows_start_file_oserror_returns_false(
        self,
    ) -> None:
        from app.spotty_bunny_about_info import open_path_in_text_editor

        def start_file(_path: Path) -> None:
            raise OSError("no handler")

        with patch("app.spotty_bunny_about_info.sys.platform", "win32"):
            self.assertFalse(
                open_path_in_text_editor(
                    Path("C:\\Users\\a\\bookmarks.json"), start_file=start_file
                )
            )

    def test_handle_about_link_click_threads_start_file_on_windows(self) -> None:
        from app.spotty_bunny_about_info import handle_about_link_click

        calls: list[Path] = []

        def start_file(path: Path) -> None:
            calls.append(path)

        with patch("app.spotty_bunny_about_info.sys.platform", "win32"):
            self.assertTrue(
                handle_about_link_click(
                    "file:///C:/Users/a/bookmarks.json", start_file=start_file
                )
            )
        self.assertEqual(calls, [Path("C:/Users/a/bookmarks.json")])

    def test_path_from_file_uri_decodes_path(self) -> None:
        from app.spotty_bunny_about_info import path_from_file_uri

        self.assertEqual(
            path_from_file_uri("file:///tmp/bookmarks.json"),
            Path("/tmp/bookmarks.json"),
        )
        self.assertIsNone(path_from_file_uri("https://example.com/x"))

    def test_path_from_file_uri_strips_leading_slash_before_a_drive_letter(
        self,
    ) -> None:
        from app.spotty_bunny_about_info import path_from_file_uri

        self.assertEqual(
            path_from_file_uri("file:///C:/Users/a/bookmarks.json"),
            Path("C:/Users/a/bookmarks.json"),
        )
        # A regular path segment that merely starts with a drive-letter-like
        # pattern deeper in the tree (not right after the leading slash)
        # keeps its slash.
        self.assertEqual(
            path_from_file_uri("file:///home/c/bookmarks.json"),
            Path("/home/c/bookmarks.json"),
        )

    def test_server_skew_message_local_names_restart_without_agent(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(server_mode="local", server_skew="server_behind")
        )
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("Server build 0.9.0 (oldoldoldold) (local)", message)
        self.assertIn("this install's 0.10.0 (newnewnewnew)", message)
        self.assertIn("bunnify-server --stop", message)

    def test_server_skew_message_local_names_upgrade_with_agent(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(
                server_agent_installed=True,
                server_mode="local",
                server_skew="server_behind",
            )
        )
        self.assertEqual(
            message,
            "Server build 0.9.0 (oldoldoldold) (local) differs from this install's "
            "0.10.0 (newnewnewnew). Run: bunnify-server upgrade",
        )

    def test_server_skew_message_for_a_checkout_does_not_suggest_a_futile_upgrade(
        self,
    ) -> None:
        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import server_skew_message

        origin = ServerOrigin(
            "checkout", "/src/bunnify/scripts/bunnify-server", "/p", "/src/bunnify"
        )
        message = server_skew_message(
            _about_runtime(
                server_agent_installed=True,
                server_mode="local",
                server_skew="server_behind",
                server_origin=origin,
            )
        )
        assert message is not None
        self.assertIn("source checkout (/src/bunnify)", message)
        self.assertIn("update that checkout", message)
        self.assertNotIn("Run: bunnify-server upgrade", message)

    def test_server_skew_message_for_a_pipx_server_keeps_the_upgrade_hint(
        self,
    ) -> None:
        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(
                server_agent_installed=True,
                server_mode="local",
                server_skew="server_behind",
                server_origin=ServerOrigin("pipx", "/p/bunnify-server", "/p"),
            )
        )
        assert message is not None
        self.assertIn("Run: bunnify-server upgrade", message)

    def test_about_details_say_where_the_server_runs_from(self) -> None:
        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import about_details_text_and_links

        origin = ServerOrigin(
            "checkout", "/src/b/scripts/bunnify-server", "/p", "/src/b"
        )
        text, _links = about_details_text_and_links(
            _about_runtime(server_mode="local", server_origin=origin)
        )
        self.assertIn("Server runs from: source checkout /src/b", text)
        plain, _ = about_details_text_and_links(_about_runtime(server_mode="local"))
        self.assertNotIn("Server runs from", plain)

    def test_diagnostics_text_reports_the_facts_and_the_warning(self) -> None:
        from app.server_agent import ServerOrigin
        from app.spotty_bunny_about_info import diagnostics_text

        origin = ServerOrigin(
            "checkout", "/src/b/scripts/bunnify-server", "/Lib/x.plist", "/src/b"
        )
        text = diagnostics_text(
            _about_runtime(
                server_agent_installed=True,
                server_mode="local",
                server_skew="server_behind",
                server_origin=origin,
            ),
            package_version="1.4.0",
            commit="abc123",
        )
        for expected in (
            "This CLI: 1.4.0 (abc123)",
            "Running overlay build: not reported here",
            "Server build: 0.9.0 (oldoldoldold)",
            "Server vs this install: server_behind",
            "Server origin kind: checkout",
            "Server program: /src/b/scripts/bunnify-server",
            "Server LaunchAgent plist: /Lib/x.plist",
            "Server LaunchAgent port: 8000",
            "Server program pinned: no",
            "Warning: ",
        ):
            self.assertIn(expected, text)
        self.assertTrue(text.endswith("\n"))

    def test_unknown_command_message_lists_diagnostics(self) -> None:
        from app.spotty_bunny_agent import UNKNOWN_COMMAND_MESSAGE

        self.assertIn("diagnostics", UNKNOWN_COMMAND_MESSAGE)

    def test_diagnostics_subcommand_rejects_arguments_before_collecting(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch

        from app.spotty_bunny_cli import main

        for argv in (["diagnostics", "--invalid"], ["diagnostics", "--help"]):
            with (
                self.subTest(argv=argv),
                patch("app.spotty_bunny_about_info.load_about_runtime_info") as load,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                main(argv)
            load.assert_not_called()
            self.assertEqual(caught.exception.code, 0 if "--help" in argv else 2)

    def test_diagnostics_subcommand_prints_the_report(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from app.spotty_bunny_cli import main

        buffer = io.StringIO()
        with (
            patch(
                "app.spotty_bunny_about_info.load_about_runtime_info",
                return_value=_about_runtime(server_mode="local"),
            ),
            redirect_stdout(buffer),
        ):
            code = main(["diagnostics"])
        self.assertEqual(code, 0)
        self.assertIn("Spotty Bunny diagnostics", buffer.getvalue())

    def test_server_skew_message_none_when_aligned(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        self.assertIsNone(server_skew_message(_about_runtime(server_mode="local")))
        self.assertIsNone(server_skew_message(_about_runtime(server_mode="remote")))

    def test_server_skew_message_server_ahead_is_warning_only(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        for mode in ("local", "remote"):
            message = server_skew_message(
                _about_runtime(server_mode=mode, server_skew="server_ahead")
            )
            self.assertIsNotNone(message)
            assert message is not None
            self.assertIn("is newer than", message)
            self.assertIn("No upgrade is available", message)
            self.assertNotIn("bunnify-server", message)
            self.assertNotIn("Run:", message)

    def test_server_skew_message_unknown_order_is_advisory_without_upgrade(
        self,
    ) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(server_mode="local", server_skew="unknown")
        )
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("can't be determined", message)
        self.assertIn("No upgrade is suggested", message)
        self.assertNotIn("Run:", message)

    def test_server_skew_message_none_when_server_unreachable(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        runtime = _about_runtime(server_mode="local", server_skew="unknown")
        unreachable = replace(runtime, server_build_label=None)
        self.assertIsNone(server_skew_message(unreachable))

    def test_server_skew_message_remote_is_advisory(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(server_mode="remote", server_skew="server_behind")
        )
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("Server build 0.9.0 (oldoldoldold) (remote)", message)
        self.assertIn("this install's 0.10.0 (newnewnewnew)", message)
        self.assertIn("redeploy", message)
        self.assertNotIn("bunnify-server", message)

    def test_server_skew_message_self_stale_takes_priority(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(
                self_stale=True,
                server_mode="remote",
                server_skew="server_behind",
            )
        )
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("older build", message)
        self.assertIn("bunnify spotty-bunny upgrade", message)
        self.assertNotIn("redeploy", message)
        self.assertNotIn("Server build", message)

    def test_server_skew_message_self_stale_without_server_skew(self) -> None:
        from app.spotty_bunny_about_info import server_skew_message

        message = server_skew_message(
            _about_runtime(self_stale=True, server_mode="local", server_skew="match")
        )
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("older build", message)

    def test_running_is_stale_compares_pep440(self) -> None:
        from app.coherence import running_is_stale

        self.assertTrue(
            running_is_stale(running_version="0.12.0", installed_version="0.13.0")
        )
        self.assertFalse(
            running_is_stale(running_version="0.13.0", installed_version="0.13.0")
        )
        self.assertFalse(
            running_is_stale(running_version="0.13.0", installed_version="0.12.0")
        )

    def test_running_is_stale_never_claims_stale_when_unparseable(self) -> None:
        from app.coherence import running_is_stale

        # An unparseable version says nothing about direction (matches
        # cli_is_newer_than's InvalidVersion handling) — never "stale".
        self.assertFalse(
            running_is_stale(running_version="unknown", installed_version="0.13.0")
        )
        self.assertFalse(
            running_is_stale(running_version="unknown", installed_version="unknown")
        )
        self.assertFalse(
            running_is_stale(running_version="0.13.0", installed_version="unknown")
        )

    def test_spotty_self_stale_detects_in_place_version_upgrade(self) -> None:
        from unittest.mock import patch

        from app.coherence import spotty_self_stale

        with (
            patch("app.coherence.get_build_info", return_value=("0.12.0", "oldold")),
            patch("app.coherence.installed_package_version", return_value="0.13.0"),
        ):
            self.assertTrue(spotty_self_stale())

    def test_spotty_self_stale_detects_commit_only_drift(self) -> None:
        from unittest.mock import patch

        from app.coherence import spotty_self_stale

        with (
            patch(
                "app.coherence.get_build_info", return_value=("0.13.0", "oldcommit1")
            ),
            patch("app.coherence.installed_package_version", return_value="0.13.0"),
            patch(
                "app.coherence.installed_package_commit",
                return_value="newcommit2",
            ),
        ):
            self.assertTrue(spotty_self_stale())

    def test_spotty_self_stale_ignores_unknown_commits(self) -> None:
        from unittest.mock import patch

        from app.coherence import spotty_self_stale

        with (
            patch("app.coherence.get_build_info", return_value=("0.13.0", "unknown")),
            patch("app.coherence.installed_package_version", return_value="0.13.0"),
            patch("app.coherence.installed_package_commit", return_value="somecommit"),
        ):
            self.assertFalse(spotty_self_stale())

    def test_installed_package_version_ignores_embedded_version(self) -> None:
        from unittest.mock import patch

        from app.version import installed_package_version, package_version

        with patch("app.version._build_metadata.EMBEDDED_VERSION", "0.12.0+stale"):
            self.assertEqual(package_version(), "0.12.0+stale")
            # A real distribution is installed in this dev/test environment
            # (via uv), so the fresh, uncached read differs from the frozen
            # embedded stamp above.
            self.assertNotEqual(installed_package_version(), "0.12.0+stale")

    def test_installed_package_commit_rereads_file_ignoring_imported_module(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app import _build_metadata
        from app.version import installed_package_commit

        with tempfile.TemporaryDirectory() as tmp:
            fake_module = Path(tmp) / "_build_metadata.py"
            fake_module.write_text(
                'EMBEDDED_COMMIT = "freshfromdi"\nEMBEDDED_VERSION = ""\n',
                encoding="utf-8",
            )
            # _build_metadata is already imported with EMBEDDED_COMMIT="" (this
            # dev checkout); only its __file__ attribute is redirected, so the
            # function must re-read the file rather than trust the module
            # object already in memory.
            with patch.object(_build_metadata, "__file__", str(fake_module)):
                self.assertEqual(installed_package_commit(environ={}), "freshfromdi")

    def test_spotty_self_stale_false_when_matching(self) -> None:
        from unittest.mock import patch

        from app.coherence import spotty_self_stale

        with (
            patch("app.coherence.get_build_info", return_value=("0.13.0", "newnew")),
            patch("app.coherence.installed_package_version", return_value="0.13.0"),
            patch("app.coherence.installed_package_commit", return_value="newnew"),
        ):
            self.assertFalse(spotty_self_stale())


class SpottyBunnyAgentTests(SimpleTestCase):
    def test_bootout_loaded_agent_issues_bootout_when_loaded(self) -> None:
        from app.spotty_bunny_agent import bootout_loaded_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        self.assertTrue(bootout_loaded_agent(launchctl=ctl))
        self.assertTrue(any(call[1] == "bootout" for call in ctl.calls))
        self.assertFalse(ctl.loaded)

    def test_bootout_loaded_agent_skips_when_not_loaded(self) -> None:
        from app.spotty_bunny_agent import bootout_loaded_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = False
        self.assertFalse(bootout_loaded_agent(launchctl=ctl))
        self.assertFalse(any(call[1] == "bootout" for call in ctl.calls))

    def test_hotkey_command_prints_current_choice(self) -> None:
        from app.spotty_bunny_agent import hotkey_command

        with (
            patch("app.config.load_spotty_bunny_hotkey", return_value="auto") as load,
            patch("app.spotty_bunny_agent.print") as printed,
        ):
            self.assertEqual(hotkey_command(()), 0)
            load.assert_called_once_with()
        printed.assert_called_once_with("auto")

    def test_hotkey_command_saves_valid_choice(self) -> None:
        from app.spotty_bunny_agent import hotkey_command

        with patch("app.config.save_spotty_bunny_hotkey") as save:
            self.assertEqual(hotkey_command(("Option",)), 0)
        save.assert_called_once_with("option")

    def test_hotkey_command_rejects_unknown_choice(self) -> None:
        from app.spotty_bunny_agent import hotkey_command

        with patch("app.config.save_spotty_bunny_hotkey", side_effect=ValueError):
            self.assertEqual(hotkey_command(("bogus",)), 2)

    def test_hotkey_command_show_reports_corrupt_config_cleanly(self) -> None:
        # ConfigParseError (raised when config.toml exists but fails to
        # parse) is a ValueError subclass, so the existing `except
        # ValueError:` guard around the show path must catch it too and
        # print a clean message + exit 2, instead of an uncaught traceback.
        from app.config import ConfigParseError
        from app.spotty_bunny_agent import hotkey_command

        with (
            patch(
                "app.config.load_spotty_bunny_hotkey",
                side_effect=ConfigParseError("config.toml is not valid TOML"),
            ),
            patch("builtins.print") as printed,
        ):
            self.assertEqual(hotkey_command(()), 2)
        printed.assert_called_once()
        self.assertIn("config.toml is not valid TOML", printed.call_args.args[0])

    def test_hotkey_command_set_reports_corrupt_config_distinctly(self) -> None:
        # save_spotty_bunny_hotkey can also raise ConfigParseError (a
        # ValueError subclass) for a corrupt config.toml. That must be
        # reported as a parse failure, not folded into the generic "is not
        # one of: auto, control, option, command" invalid-choice message,
        # or a user with a perfectly valid choice gets told their choice is
        # wrong and never learns the file itself is unparsable.
        from app.config import ConfigParseError
        from app.spotty_bunny_agent import hotkey_command

        with (
            patch(
                "app.config.save_spotty_bunny_hotkey",
                side_effect=ConfigParseError("config.toml is not valid TOML"),
            ),
            patch("builtins.print") as printed,
        ):
            self.assertEqual(hotkey_command(("option",)), 2)
        printed.assert_called_once()
        message = printed.call_args.args[0]
        self.assertIn("config.toml is not valid TOML", message)
        self.assertNotIn("is not one of", message)

    def test_hotkey_command_rejects_extra_arguments(self) -> None:
        from app.spotty_bunny_agent import hotkey_command

        self.assertEqual(hotkey_command(("option", "extra")), 2)

    def test_run_agent_command_dispatches_hotkey(self) -> None:
        from app.spotty_bunny_agent import run_agent_command

        with patch("app.spotty_bunny_agent.hotkey_command", return_value=0) as cmd:
            self.assertEqual(run_agent_command("hotkey", ("option",)), 0)
        cmd.assert_called_once_with(("option",))

    def test_format_agent_plist_matches_example_placeholders(self) -> None:
        from app.spotty_bunny_agent import (
            AGENT_LABEL,
            format_agent_plist,
            launchd_path_for_home,
        )

        root = Path(__file__).resolve().parents[1]
        example = (
            root / "etc" / "launchd" / "com.thehcma.bunnify.spotty-bunny.plist.example"
        ).read_text(encoding="utf-8")
        home = Path("/Users/test")
        expected = (
            example.replace(
                "    <string>__SPOTTY_BUNNY__</string>",
                "    <string>/opt/spotty-bunny</string>",
            )
            .replace("__HOME__", "/Users/test")
            .replace("__LAUNCHD_PATH__", launchd_path_for_home(home))
        )
        self.assertEqual(
            format_agent_plist(
                home=home,
                program_arguments=["/opt/spotty-bunny"],
            ),
            expected,
        )
        self.assertIn(AGENT_LABEL, expected)
        self.assertIn("<key>KeepAlive</key>", expected)
        self.assertIn("<key>RunAtLoad</key>", expected)
        self.assertIn("<key>EnvironmentVariables</key>", expected)
        self.assertIn("/opt/homebrew/bin", expected)

    def test_format_agent_plist_supports_module_argv(self) -> None:
        from app.spotty_bunny_agent import format_agent_plist

        text = format_agent_plist(
            home=Path("/Users/test"),
            program_arguments=[
                "/usr/bin/python3",
                "-m",
                "app.spotty_bunny_cli",
            ],
        )
        self.assertIn("<string>/usr/bin/python3</string>", text)
        self.assertIn("<string>-m</string>", text)
        self.assertIn("<string>app.spotty_bunny_cli</string>", text)

    def test_status_hints_when_tap_keeps_getting_disabled(self) -> None:
        from app.spotty_bunny_agent import status_agent
        from app.spotty_bunny_tap_health import SpottyBunnyHealth

        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            program = Path(tmp) / "spotty-bunny"
            _write_executable(program)
            with (
                patch(
                    "app.spotty_bunny_agent.spotty_bunny_is_running",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_agent.read_spotty_bunny_health",
                    return_value=SpottyBunnyHealth(None, None, 2, "ok", 1.0),
                ),
            ):
                code = status_agent(
                    home=Path(tmp),
                    launchctl=_FakeLaunchctl(),
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(False, False),
                    program=program,
                )
        text = stdout.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("reinstall_failures: 2", text)
        self.assertIn("hint: event tap keeps getting disabled", text)
        self.assertIn("bunnify doctor", text)

    def test_status_handles_missing_macos_extra(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent

        def _raise_import(_program: Path) -> TccStatus:
            raise ImportError("PyObjC")

        ctl = _FakeLaunchctl()
        stderr = StringIO()
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "spotty-bunny"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program)],
                ),
                encoding="utf-8",
            )
            with patch(
                "app.spotty_bunny_agent.spotty_bunny_is_running",
                return_value=False,
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=stderr.write,
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=_raise_import,
                    program=program,
                )
            self.assertEqual(code, 1)
            self.assertIn("macos", stderr.getvalue().lower())
            self.assertIn("accessibility: no", stdout.getvalue())

    def test_status_reports_unknown_grants_when_probe_fails(self) -> None:
        from app.spotty_bunny_agent import status_agent

        def _no_gui(_program: Path) -> TccStatus:
            raise OSError("no GUI session")

        stderr = StringIO()
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            program = Path(tmp) / "spotty-bunny"
            _write_executable(program)
            with patch(
                "app.spotty_bunny_agent.spotty_bunny_is_running",
                return_value=False,
            ):
                status_agent(
                    home=Path(tmp),
                    launchctl=_FakeLaunchctl(),
                    platform="darwin",
                    print_err=stderr.write,
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=_no_gui,
                    program=program,
                )
        self.assertIn("accessibility: unknown", stdout.getvalue())
        self.assertIn("input_monitoring: unknown", stdout.getvalue())
        self.assertIn("no GUI session", stderr.getvalue())

    def test_install_bootstraps_when_tcc_is_current(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(True, True))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "bin" / "spotty-bunny"
            _write_executable(program, content="#!/usr/bin/env python3\n")
            stderr = StringIO()
            code = install_agent(
                home=home,
                launchctl=ctl,
                platform="darwin",
                print_err=stderr.write,
                probe_tcc=tcc.probe,
                program=program,
                request_tcc=tcc.request,
                skip_chord_confirm=True,
            )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            self.assertEqual(code, 0)
            self.assertTrue(plist.is_file())
            text = plist.read_text(encoding="utf-8")
            # install_agent resolves the program path (e.g. Windows'
            # 8.3-style TEMP dir names get expanded to their long form), so
            # compare against that same resolved form.
            self.assertIn(str(program.resolve()), text)
            self.assertIn("<key>KeepAlive</key>", text)
            self.assertEqual(tcc.probes, 1)
            self.assertEqual(tcc.requests, 0)
            self.assertTrue(any(call[1] == "bootstrap" for call in ctl.calls))

    def test_install_skips_chord_prompt_when_not_tty(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(True, True))
        prompts: list[str] = []

        def ask(message: str) -> str:
            prompts.append(message)
            return "y"

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
            ):
                stdin.isatty.return_value = False
                stdout.isatty.return_value = False
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    prompt_fn=ask,
                    request_tcc=tcc.request,
                    skip_chord_confirm=False,
                )
            self.assertEqual(code, 0)
            self.assertEqual(prompts, [])
            self.assertEqual(sum(1 for call in ctl.calls if call[1] == "bootstrap"), 1)

    def test_install_does_not_bootstrap_when_tcc_missing(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(False, False), TccStatus(False, False))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            stderr = StringIO()
            code = install_agent(
                home=home,
                launchctl=ctl,
                platform="darwin",
                print_err=stderr.write,
                probe_tcc=tcc.probe,
                program=program,
                request_tcc=tcc.request,
            )
            self.assertEqual(code, 1)
            self.assertFalse(
                (home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").exists()
            )
            self.assertGreaterEqual(tcc.probes, 2)
            self.assertEqual(tcc.requests, 1)
            self.assertFalse(any(call[1] == "bootstrap" for call in ctl.calls))
            self.assertIn("Privacy & Security", stderr.getvalue())

    def test_install_interactive_tcc_recheck_ctrl_c_cancels(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(False, False), TccStatus(False, False))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=KeyboardInterrupt),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                settings = _FakeSettings()
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    open_settings=settings,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                )
            self.assertEqual(code, 1)
            self.assertEqual(tcc.probes, 2)
            self.assertEqual(settings.opened, [])
            self.assertFalse(
                (home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").exists()
            )

    def test_install_interactive_tcc_recheck_still_missing_after_enter(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(
            TccStatus(False, False),
            TccStatus(False, False),
            TccStatus(False, False),
        )
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            stderr = StringIO()
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["", "", KeyboardInterrupt]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    open_settings=_FakeSettings(),
                    platform="darwin",
                    print_err=stderr.write,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                )
            self.assertEqual(code, 1)
            self.assertGreaterEqual(tcc.probes, 3)
            self.assertIn("is still off for Python", stderr.getvalue())
            self.assertFalse(
                (home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").exists()
            )

    def test_install_interactive_tcc_recheck_succeeds_after_enter(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(
            TccStatus(False, False),
            TccStatus(False, False),
            TccStatus(True, True),
        )
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["", "", "y"]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                settings = _FakeSettings()
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    open_settings=settings,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                )
            self.assertEqual(code, 0)
            self.assertEqual(tcc.probes, 3)
            self.assertEqual(tcc.requests, 1)
            self.assertEqual(settings.opened, [TCC_PERMISSIONS[0][2]])

    def test_install_interactive_tcc_recheck_with_prompt_fn(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import (
            TCC_GUIDE_DONE_PROMPT,
            TCC_GUIDE_OPEN_PROMPT,
            install_agent,
        )
        from app.spotty_bunny_grant import ACCESSIBILITY_PANE

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(
            TccStatus(False, False),
            TccStatus(False, False),
            TccStatus(True, True),
        )
        prompts: list[str] = []

        def ask(message: str) -> str:
            prompts.append(message)
            return ""

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    open_settings=_FakeSettings(),
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    prompt_fn=ask,
                    request_tcc=tcc.request,
                    skip_chord_confirm=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                prompts,
                [
                    TCC_GUIDE_OPEN_PROMPT.format(pane=ACCESSIBILITY_PANE),
                    TCC_GUIDE_DONE_PROMPT.format(pane=ACCESSIBILITY_PANE),
                ],
            )

    def test_install_chord_no_rechecks_and_guides_missing_grants(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(
            TccStatus(True, True), TccStatus(False, False), TccStatus(True, True)
        )
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["n", "", "", "y"]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                settings = _FakeSettings()
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    open_settings=settings,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                )
            self.assertEqual(code, 0)
            self.assertEqual(settings.opened, [TCC_PERMISSIONS[0][2]])
            self.assertEqual(sum(1 for call in ctl.calls if call[1] == "bootstrap"), 2)

    def test_install_guide_skips_opening_when_declined(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import install_agent

        tcc = _FakeTcc(
            TccStatus(False, False), TccStatus(False, False), TccStatus(True, True)
        )
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["n", ""]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                settings = _FakeSettings()
                code = install_agent(
                    home=home,
                    launchctl=_FakeLaunchctl(),
                    open_settings=settings,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                    skip_chord_confirm=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(settings.opened, [])

    def test_install_guide_walks_panes_in_order_and_reports_open_failure(
        self,
    ) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import install_agent

        tcc = _FakeTcc(
            TccStatus(False, False),
            TccStatus(False, False),
            TccStatus(True, False),
            TccStatus(True, True),
        )
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            stderr = StringIO()
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["", "", "", ""]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                settings = _FakeSettings(ok=False)
                code = install_agent(
                    home=home,
                    launchctl=_FakeLaunchctl(),
                    open_settings=settings,
                    platform="darwin",
                    print_err=stderr.write,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                    skip_chord_confirm=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                settings.opened, [TCC_PERMISSIONS[0][2], TCC_PERMISSIONS[1][2]]
            )
            text = stderr.getvalue()
            self.assertLess(text.index("step 1/2"), text.index("step 2/2"))
            self.assertIn("could not open System Settings", text)
            self.assertIn("✓ Input Monitoring is on", text)

    def test_install_interactive_chord_retry_bounces_until_confirmed(self) -> None:
        from unittest.mock import patch

        from app.spotty_bunny_agent import AGENT_LABEL, install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(True, True), TccStatus(True, True))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with (
                patch("app.spotty_bunny_agent.sys.stdin") as stdin,
                patch("app.spotty_bunny_agent.sys.stdout") as stdout,
                patch("builtins.input", side_effect=["n", "y"]),
            ):
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=lambda _m: None,
                    probe_tcc=tcc.probe,
                    program=program,
                    request_tcc=tcc.request,
                )
            self.assertEqual(code, 0)
            bootouts = sum(1 for call in ctl.calls if call[1] == "bootout")
            bootstraps = sum(1 for call in ctl.calls if call[1] == "bootstrap")
            self.assertGreaterEqual(bootouts, 2)
            self.assertGreaterEqual(bootstraps, 2)
            self.assertTrue(
                (home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist").is_file()
            )

    def test_install_rechecks_tcc_after_prompt(self) -> None:
        from app.spotty_bunny_agent import install_agent

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(False, False), TccStatus(True, True))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            code = install_agent(
                home=home,
                launchctl=ctl,
                platform="darwin",
                print_err=lambda _m: None,
                probe_tcc=tcc.probe,
                program=program,
                request_tcc=tcc.request,
                skip_chord_confirm=True,
            )
            self.assertEqual(code, 0)
            self.assertEqual(tcc.requests, 1)
            self.assertEqual(tcc.probes, 2)

    def test_tcc_probe_runs_as_launchd_job_and_boots_out(self) -> None:
        from app.spotty_bunny_agent import TCC_PROBE_LABEL, _run_tcc_probe

        ctl = _ProbeLaunchctl('{"accessibility": true, "input_monitoring": false}')
        status = _run_tcc_probe(Path("/opt/py/python"), launchctl=ctl, prompt=True)
        self.assertEqual(status, TccStatus(True, False))
        verbs = [call[1] for call in ctl.calls]
        self.assertEqual(verbs, ["bootstrap", "bootout"])
        self.assertIn(f"/{TCC_PROBE_LABEL}.", ctl.calls[-1][2])
        assert ctl.program is not None
        self.assertEqual(ctl.program[0], str(Path("/opt/py/python")))
        self.assertEqual(ctl.program[3], "1")

    def test_tcc_probe_fails_fast_when_job_exits_without_reporting(self) -> None:
        from app.spotty_bunny_agent import _run_tcc_probe

        ctl = _ProbeLaunchctl(None, exit_code=1)
        with self.assertRaisesRegex(OSError, "exited with code 1 without reporting"):
            _run_tcc_probe(
                Path("/opt/py/python"),
                launchctl=ctl,
                prompt=False,
                sleep=lambda _s: self.fail("should not wait for the timeout"),
            )
        self.assertEqual([call[1] for call in ctl.calls][-1], "bootout")

    def test_tcc_probe_labels_are_unique_per_call(self) -> None:
        from app.spotty_bunny_agent import _run_tcc_probe

        payload = '{"accessibility": true, "input_monitoring": true}'
        targets = []
        for _ in range(2):
            ctl = _ProbeLaunchctl(payload)
            _run_tcc_probe(Path("/opt/py/python"), launchctl=ctl, prompt=False)
            targets.append(ctl.calls[-1][2])
        self.assertNotEqual(targets[0], targets[1])

    def test_tcc_probe_raises_import_error_without_pyobjc(self) -> None:
        from app.spotty_bunny_agent import _run_tcc_probe

        ctl = _ProbeLaunchctl('{"error": "pyobjc"}')
        with self.assertRaises(ImportError):
            _run_tcc_probe(Path("/opt/py/python"), launchctl=ctl, prompt=False)

    def test_browser_profiles_probe_reports_each_state_via_launchd(self) -> None:
        from app.spotty_bunny_agent import _probe_browser_profiles

        for payload, expected in (
            ('{"browser_profiles": true}', True),
            ('{"browser_profiles": false}', False),
            ('{"browser_profiles": null}', None),
            ("{}", None),
        ):
            with self.subTest(payload=payload):
                ctl = _ProbeLaunchctl(payload)
                state = _probe_browser_profiles(Path("/opt/py/python"), launchctl=ctl)
                self.assertIs(state, expected)
                self.assertEqual([call[1] for call in ctl.calls][0], "bootstrap")
                self.assertEqual([call[1] for call in ctl.calls][-1], "bootout")
                assert ctl.program is not None
                self.assertEqual(ctl.program[0], str(Path("/opt/py/python")))

    @skipIf(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "needs POSIX modes that deny reads: chmod 000 does not stop Windows or root",
    )
    def test_browser_profiles_probe_script_tells_denied_from_absent(self) -> None:
        from app.spotty_bunny_agent import _PROFILES_PROBE

        edge = Path("Library/Application Support/Microsoft Edge")
        chrome = Path("Library/Application Support/Google/Chrome")

        def run(home: Path) -> object:
            out = home / "out.json"
            subprocess.run(
                [sys.executable, "-I", "-c", _PROFILES_PROBE, "0", str(out)],
                check=True,
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
                timeout=30,
            )
            return json.loads(out.read_text(encoding="utf-8"))["browser_profiles"]

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(run(home))
            (home / edge).mkdir(parents=True)
            state = home / edge / "Local State"
            state.write_text("{}", encoding="utf-8")
            self.assertIs(run(home), True)
            (home / chrome).mkdir(parents=True)
            denied = home / chrome / "Local State"
            denied.write_text("{}", encoding="utf-8")
            denied.chmod(0o000)
            try:
                # chmod 000 is EACCES, an ordinary file-mode problem that Full
                # Disk Access would not fix, so it must not be reported as a
                # privacy denial (only EPERM is). Edge's file is still readable,
                # so the probe reports readable, not blocked.
                self.assertIs(run(home), True)
            finally:
                denied.chmod(0o600)
            # A non-denial failure (Local State is a directory) says nothing.
            denied.chmod(0o600)
            denied.unlink()
            denied.mkdir()
            (home / edge / "Local State").unlink()
            (home / edge / "Local State").mkdir()
            self.assertIsNone(run(home))

    def test_browser_profiles_probe_script_reports_only_eperm_as_blocked(self) -> None:
        import errno

        from app.spotty_bunny_agent import _PROFILES_PROBE

        def run(error: OSError) -> object:
            real_open = open

            def fake_open(path: object, *args: object, **kwargs: object) -> object:
                if "Local State" in str(path):
                    raise error
                return real_open(path, *args, **kwargs)  # type: ignore[call-overload]

            with TemporaryDirectory() as tmp:
                home = Path(tmp)
                out = home / "out.json"
                with (
                    patch.dict(os.environ, {"HOME": str(home)}),
                    patch.object(sys, "argv", ["probe", "0", str(out)]),
                    patch("builtins.open", fake_open),
                ):
                    exec(  # noqa: S102
                        compile(_PROFILES_PROBE, "probe", "exec"),
                        {"__name__": "probe"},
                    )
                return json.loads(out.read_text(encoding="utf-8"))["browser_profiles"]

        self.assertIs(
            run(PermissionError(errno.EPERM, "Operation not permitted")), False
        )
        self.assertIsNone(run(PermissionError(errno.EACCES, "Permission denied")))

    def test_browser_profiles_probe_can_check_just_one_browser(self) -> None:
        import errno

        from app.spotty_bunny_agent import _PROFILES_PROBE

        def run(argument: str) -> object:
            real_open = open

            def fake_open(path: object, *args: object, **kwargs: object) -> object:
                text = str(path)
                if "Google/Chrome" in text and "Local State" in text:
                    raise PermissionError(errno.EPERM, "Operation not permitted")
                if "Microsoft Edge" in text and "Local State" in text:
                    return io.BytesIO(b"{}")
                return real_open(path, *args, **kwargs)  # type: ignore[call-overload]

            with TemporaryDirectory() as tmp:
                home = Path(tmp)
                out = home / "out.json"
                with (
                    patch.dict(os.environ, {"HOME": str(home)}),
                    patch.object(sys, "argv", ["probe", argument, str(out)]),
                    patch("builtins.open", fake_open),
                ):
                    exec(  # noqa: S102
                        compile(_PROFILES_PROBE, "probe", "exec"),
                        {"__name__": "probe"},
                    )
                return json.loads(out.read_text(encoding="utf-8"))["browser_profiles"]

        # Edge is readable, Chrome is denied: only the browser asked about counts.
        self.assertIs(run("edge"), True)
        self.assertIs(run("chrome"), False)
        self.assertIs(run("all"), False)
        self.assertIs(run("0"), False)

    def test_browser_profiles_probe_passes_the_browser_to_the_job(self) -> None:
        from app.spotty_bunny_agent import _probe_browser_profiles

        for browser, expected in (
            ("edge", "edge"),
            ("chrome", "chrome"),
            (None, "all"),
        ):
            with self.subTest(browser=browser):
                ctl = _ProbeLaunchctl('{"browser_profiles": true}')
                _probe_browser_profiles(
                    Path("/opt/py/python"), browser=browser, launchctl=ctl
                )
                assert ctl.program is not None
                self.assertEqual(ctl.program[3], expected)

    def test_the_real_check_asks_about_the_configured_defaults_browser(self) -> None:
        from app.spotty_bunny_agent import _check_browser_profiles

        with (
            patch(
                "app.spotty_bunny_agent._default_profile_browser", return_value="edge"
            ),
            patch(
                "app.spotty_bunny_agent._probe_browser_profiles", return_value=True
            ) as probe,
        ):
            state = _check_browser_profiles(
                Path("/opt/py/python"), probe=None, probe_tcc=None
            )
        self.assertEqual(state, "yes")
        self.assertEqual(probe.call_args.kwargs["browser"], "edge")

    def test_the_configured_default_browser_comes_from_config_then_the_system(
        self,
    ) -> None:
        from app.browser_spec import BrowserSpec
        from app.spotty_bunny_agent import _default_profile_browser

        with patch(
            "app.browser_default.load_default_browser",
            return_value=BrowserSpec("chrome", "W"),
        ):
            self.assertEqual(_default_profile_browser(), "chrome")
        with (
            patch(
                "app.browser_default.load_default_browser",
                return_value=BrowserSpec(profile="W"),
            ),
            patch(
                "app.browser_launch.detect_default_browser_id",
                return_value="com.microsoft.edgemac",
            ),
        ):
            self.assertEqual(_default_profile_browser(), "edge")
        with (
            patch(
                "app.browser_default.load_default_browser",
                return_value=BrowserSpec(profile="W"),
            ),
            patch(
                "app.browser_launch.detect_default_browser_id",
                return_value="com.apple.Safari",
            ),
        ):
            self.assertIsNone(_default_profile_browser())
        with patch("app.browser_default.load_default_browser", return_value=None):
            self.assertIsNone(_default_profile_browser())

    def test_install_warns_but_still_installs_when_default_profile_is_blocked(
        self,
    ) -> None:
        from app.spotty_bunny_agent import install_agent

        ctl = _FakeLaunchctl()
        lines: list[str] = []
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with patch(
                "app.spotty_bunny_agent._default_profile_configured",
                return_value=True,
            ):
                code = install_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=lines.append,
                    probe_browser_profiles=lambda _p: False,
                    probe_tcc=_FakeTcc(TccStatus(True, True)).probe,
                    program=program,
                    skip_chord_confirm=True,
                )
        self.assertEqual(code, 0)
        text = "\n".join(lines)
        self.assertIn("Full Disk Access", text)
        self.assertIn("installed LaunchAgent", text)

    def test_install_is_silent_about_profiles_without_a_default_profile(self) -> None:
        from app.spotty_bunny_agent import install_agent

        lines: list[str] = []
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            program = home / "spotty-bunny"
            _write_executable(program, content="#!/opt/venv/bin/python\n")
            with patch(
                "app.spotty_bunny_agent._default_profile_configured",
                return_value=False,
            ):
                code = install_agent(
                    home=home,
                    launchctl=_FakeLaunchctl(),
                    platform="darwin",
                    print_err=lines.append,
                    probe_browser_profiles=lambda _p: self.fail("must not probe"),
                    probe_tcc=_FakeTcc(TccStatus(True, True)).probe,
                    program=program,
                    skip_chord_confirm=True,
                )
        self.assertEqual(code, 0)
        self.assertNotIn("Full Disk Access", "\n".join(lines))

    def test_tcc_probe_raises_when_launchctl_cannot_start_it(self) -> None:
        from app.spotty_bunny_agent import _run_tcc_probe

        ctl = _ProbeLaunchctl(None, bootstrap_code=5)
        with self.assertRaisesRegex(OSError, "logged-in macOS desktop session"):
            _run_tcc_probe(Path("/opt/py/python"), launchctl=ctl, prompt=False)

    def test_tcc_probe_times_out_and_still_boots_out(self) -> None:
        from app.spotty_bunny_agent import _run_tcc_probe

        ctl = _ProbeLaunchctl(None)
        clock = iter([0.0, 0.0, 99.0])
        with self.assertRaisesRegex(OSError, "did not report within 1s"):
            _run_tcc_probe(
                Path("/opt/py/python"),
                launchctl=ctl,
                monotonic=lambda: next(clock),
                prompt=False,
                sleep=lambda _s: None,
                timeout_s=1,
            )
        self.assertEqual([call[1] for call in ctl.calls][-1], "bootout")

    def test_install_not_macos(self) -> None:
        from app.spotty_bunny_agent import install_agent

        stderr = StringIO()
        self.assertEqual(
            install_agent(platform="linux", print_err=stderr.write),
            1,
        )
        self.assertIn("only available on macOS", stderr.getvalue())

    def test_interpreter_for_program_reads_shebang(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/opt/pipx/venvs/bunnify/bin/python\n", encoding="utf-8"
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/opt/pipx/venvs/bunnify/bin/python"),
            )

    def test_interpreter_for_program_reads_bash_exec_wrapper(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                'exec "/opt/venvs/bunnify/bin/python" -m app.spotty_bunny_cli "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/opt/venvs/bunnify/bin/python"),
            )

    def test_interpreter_for_program_reads_pipx_sh_wrapper(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/bin/sh\n"
                "'''exec' '/opt/pipx/venvs/bunnify/bin/python' \"$0\" \"$@\"\n"
                "' '''\n",
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/opt/pipx/venvs/bunnify/bin/python"),
            )

    def test_interpreter_for_program_expands_home_in_exec_line(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                'exec "$HOME/.local/share/uv/python/cpython-3.14/bin/python" '
                '-m app.spotty_bunny_cli "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path.home() / ".local/share/uv/python/cpython-3.14/bin/python",
            )

    def test_interpreter_for_program_expands_longest_assignment_name_first(
        self,
    ) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                "a=/x\n"
                "ab=/y\n"
                'exec "$ab/.venv/bin/python" -m app.spotty_bunny_cli "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/y/.venv/bin/python"),
            )

    def test_interpreter_for_program_expands_nested_home_assignment(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                'UV_DIR="$HOME/.local/share/uv"\n'
                'exec "$UV_DIR/python/cpython-3.14/bin/python" '
                '-m app.spotty_bunny_cli "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path.home()
                / ".local"
                / "share"
                / "uv"
                / "python"
                / "cpython-3.14"
                / "bin"
                / "python",
            )

    def test_interpreter_for_program_expands_shell_var_assignment(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                "wt=/opt/bunnify-wt\n"
                'exec "$wt/.venv/bin/python" "$wt/.venv/bin/spotty-bunny" "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/opt/bunnify-wt/.venv/bin/python"),
            )

    def test_interpreter_for_program_ignores_commented_exec_line(self) -> None:
        from app.spotty_bunny_agent import interpreter_for_program

        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "spotty-bunny"
            script.write_text(
                "#!/usr/bin/env bash\n"
                "# old: exec /usr/local/bin/python2.7\n"
                'exec "/opt/venvs/bunnify/bin/python" -m app.spotty_bunny_cli "$@"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                interpreter_for_program(script),
                Path("/opt/venvs/bunnify/bin/python"),
            )

    def test_install_rejects_missing_binary(self) -> None:
        from app.spotty_bunny_agent import install_agent

        stderr = StringIO()
        code = install_agent(
            platform="darwin",
            print_err=stderr.write,
            program=Path("/no/such/spotty-bunny"),
            probe_tcc=lambda _p: TccStatus(True, True),
        )
        self.assertEqual(code, 1)
        self.assertIn("missing or not executable", stderr.getvalue())

    def test_is_agent_installed_checks_plist(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, is_agent_installed

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertFalse(is_agent_installed(home=home))
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text("plist", encoding="utf-8")
            self.assertTrue(is_agent_installed(home=home))

    def test_status_reports_log_version_and_tcc(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent
        from app.spotty_bunny_tap_health import (
            TAP_STATE_OK,
            format_activity_timestamp,
            write_spotty_bunny_health,
        )
        from app.version import build_version

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            health_dir = home / "data"
            health_dir.mkdir()
            chord_at = 1_700_000_000.0
            write_spotty_bunny_health(
                health_dir=health_dir,
                last_chord_at=chord_at,
                tap=TAP_STATE_OK,
            )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "spotty-bunny"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program)],
                ),
                encoding="utf-8",
            )
            pid_dir = home / "run"
            pid_dir.mkdir()
            (pid_dir / ".spotty-bunny.pid").write_text("99\n", encoding="utf-8")
            with (
                patch(
                    "app.spotty_bunny_agent.spotty_bunny_is_running",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_tap_health.data_dir",
                    return_value=health_dir,
                ),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(True, False),
                    program=program,
                )
            text = stdout.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("running: yes", text)
            self.assertIn("pid: 99", text)
            self.assertIn("launchd: loaded", text)
            self.assertIn("binary: ", text)
            # This test writes the plist directly with format_agent_plist
            # (no install_agent path resolution in between), so the status
            # output should still contain the exact, unresolved path.
            self.assertIn(str(program), text)
            self.assertIn("interpreter:", text)
            self.assertIn("application_log:", text)
            self.assertIn("follow_logs: tail --follow=name --retry", text)
            self.assertIn("launchd_stdout:", text)
            self.assertIn("version: " + build_version(), text)
            self.assertIn("accessibility: yes", text)
            self.assertIn("input_monitoring: no", text)
            self.assertIn("tap: ok", text)
            self.assertIn(f"last_chord: {format_activity_timestamp(chord_at)}", text)

    def test_status_fails_when_running_without_health_snapshot(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            health_dir = home / "data"
            health_dir.mkdir()
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "spotty-bunny"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program)],
                ),
                encoding="utf-8",
            )
            pid_dir = home / "run"
            pid_dir.mkdir()
            (pid_dir / ".spotty-bunny.pid").write_text("99\n", encoding="utf-8")
            with (
                patch(
                    "app.spotty_bunny_agent.spotty_bunny_is_running",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_tap_health.data_dir",
                    return_value=health_dir,
                ),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(True, True),
                    program=program,
                )
            text = stdout.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("tap: unknown", text)

    def test_status_fails_when_tap_disabled(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent
        from app.spotty_bunny_tap_health import (
            TAP_STATE_DISABLED,
            write_spotty_bunny_health,
        )

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            health_dir = home / "data"
            health_dir.mkdir()
            write_spotty_bunny_health(
                health_dir=health_dir,
                tap=TAP_STATE_DISABLED,
            )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "spotty-bunny"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program)],
                ),
                encoding="utf-8",
            )
            pid_dir = home / "run"
            pid_dir.mkdir()
            (pid_dir / ".spotty-bunny.pid").write_text("99\n", encoding="utf-8")
            with (
                patch(
                    "app.spotty_bunny_agent.spotty_bunny_is_running",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_tap_health.data_dir",
                    return_value=health_dir,
                ),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(True, True),
                    program=program,
                )
            text = stdout.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("tap: disabled", text)
            self.assertIn("last_chord: never", text)

    def test_status_fails_when_tap_reinstalling(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent
        from app.spotty_bunny_tap_health import (
            TAP_STATE_REINSTALLING,
            write_spotty_bunny_health,
        )

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            health_dir = home / "data"
            health_dir.mkdir()
            write_spotty_bunny_health(
                health_dir=health_dir,
                tap=TAP_STATE_REINSTALLING,
            )
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            program = home / "spotty-bunny"
            _write_executable(program)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(program)],
                ),
                encoding="utf-8",
            )
            pid_dir = home / "run"
            pid_dir.mkdir()
            (pid_dir / ".spotty-bunny.pid").write_text("99\n", encoding="utf-8")
            with (
                patch(
                    "app.spotty_bunny_agent.spotty_bunny_is_running",
                    return_value=True,
                ),
                patch(
                    "app.spotty_bunny_tap_health.data_dir",
                    return_value=health_dir,
                ),
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(True, True),
                    program=program,
                )
            text = stdout.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("tap: reinstalling", text)

    def test_status_fails_when_plist_binary_missing(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, format_agent_plist, status_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        stdout = StringIO()
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            stale = home / "removed-spotty-bunny"
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=[str(stale)],
                ),
                encoding="utf-8",
            )
            with patch(
                "app.spotty_bunny_agent.spotty_bunny_is_running",
                return_value=True,
            ):
                code = status_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_fn=lambda line: stdout.write(line + "\n"),
                    probe_tcc=lambda _p: TccStatus(True, True),
                )
            text = stdout.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("missing or not executable", text)
            self.assertIn(str(stale), text)

    def test_uninstall_bootout_removes_plist_and_pid(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, uninstall_agent

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text("plist", encoding="utf-8")
            pid_dir = home / "run"
            pid_dir.mkdir()
            pid_path = pid_dir / ".spotty-bunny.pid"
            pid_path.write_text("7\n", encoding="utf-8")
            with patch("app.spotty_bunny_agent.stop_spotty_bunny") as stop:
                code = uninstall_agent(
                    home=home,
                    launchctl=ctl,
                    pid_dir=pid_dir,
                    platform="darwin",
                    print_err=lambda _m: None,
                )
            self.assertEqual(code, 0)
            self.assertFalse(plist.exists())
            self.assertFalse(pid_path.exists())
            stop.assert_called_once()
            self.assertTrue(any(call[1] == "bootout" for call in ctl.calls))

    def test_uninstall_succeeds_when_never_installed(self) -> None:
        from app.spotty_bunny_agent import uninstall_agent

        ctl = _FakeLaunchctl()
        with TemporaryDirectory() as tmp:
            code = uninstall_agent(
                home=Path(tmp),
                launchctl=ctl,
                platform="darwin",
                print_err=lambda _m: None,
            )
        self.assertEqual(code, 0)

    def test_upgrade_rewrites_plist_when_binary_changes(self) -> None:
        from app.spotty_bunny_agent import (
            AGENT_LABEL,
            format_agent_plist,
            upgrade_agent,
        )

        ctl = _FakeLaunchctl()
        ctl.loaded = True
        tcc = _FakeTcc(TccStatus(True, True))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=["/old/spotty-bunny"],
                ),
                encoding="utf-8",
            )
            _write_executable(home / "old-spotty-bunny")
            new_program = _write_executable(home / "new-spotty-bunny")
            code = upgrade_agent(
                home=home,
                launchctl=ctl,
                platform="darwin",
                print_err=lambda _m: None,
                probe_tcc=tcc.probe,
                program=new_program,
                request_tcc=tcc.request,
                skip_chord_confirm=True,
            )
            self.assertEqual(code, 0)
            # upgrade_agent resolves the program path (e.g. Windows'
            # 8.3-style TEMP dir names get expanded to their long form), so
            # compare against that same resolved form.
            self.assertIn(str(new_program.resolve()), plist.read_text(encoding="utf-8"))
            self.assertNotIn("/old/spotty-bunny", plist.read_text(encoding="utf-8"))
            self.assertTrue(any(call[1] == "bootout" for call in ctl.calls))
            self.assertTrue(any(call[1] == "bootstrap" for call in ctl.calls))
            self.assertFalse(any(call[1] == "kickstart" for call in ctl.calls))

    def test_upgrade_rechecks_tcc(self) -> None:
        from app.spotty_bunny_agent import (
            AGENT_LABEL,
            format_agent_plist,
            upgrade_agent,
        )

        ctl = _FakeLaunchctl()
        tcc = _FakeTcc(TccStatus(False, True), TccStatus(False, True))
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=["/opt/spotty-bunny"],
                ),
                encoding="utf-8",
            )
            program = _write_executable(home / "spotty-bunny")
            code = upgrade_agent(
                home=home,
                launchctl=ctl,
                platform="darwin",
                print_err=lambda _m: None,
                probe_tcc=tcc.probe,
                program=program,
                request_tcc=tcc.request,
            )
            self.assertEqual(code, 1)
            self.assertEqual(tcc.requests, 1)
            self.assertGreaterEqual(tcc.probes, 2)
            self.assertFalse(any(call[1] == "kickstart" for call in ctl.calls))

    def test_refresh_agent_plist_rewrites_without_bootout(self) -> None:
        from app.spotty_bunny_agent import (
            AGENT_LABEL,
            format_agent_plist,
            refresh_agent_plist,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text(
                format_agent_plist(
                    home=home,
                    program_arguments=["/old/spotty-bunny"],
                ),
                encoding="utf-8",
            )
            new_program = Path("/new/spotty-bunny")
            code = refresh_agent_plist(
                home=home,
                platform="darwin",
                print_err=lambda _m: None,
                program=new_program,
            )
            self.assertEqual(code, 0)
            # upgrade_agent resolves the program path (e.g. Windows'
            # 8.3-style TEMP dir names get expanded to their long form), so
            # compare against that same resolved form.
            self.assertIn(str(new_program.resolve()), plist.read_text(encoding="utf-8"))
            self.assertNotIn("/old/spotty-bunny", plist.read_text(encoding="utf-8"))

    def test_uninstall_removes_plist_before_bootout(self) -> None:
        from app.spotty_bunny_agent import AGENT_LABEL, uninstall_agent

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist = home / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text("plist", encoding="utf-8")

            class _OrderLaunchctl(_FakeLaunchctl):
                def __call__(
                    self, argv: list[str], **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if len(argv) >= 2 and argv[1] == "bootout":
                        self.plist_existed_at_bootout = plist.exists()
                    return super().__call__(argv, **kwargs)

            ctl = _OrderLaunchctl()
            ctl.loaded = True
            ctl.plist_existed_at_bootout = True
            with patch("app.spotty_bunny_agent.stop_spotty_bunny"):
                code = uninstall_agent(
                    home=home,
                    launchctl=ctl,
                    platform="darwin",
                    print_err=lambda _m: None,
                )
            self.assertEqual(code, 0)
            self.assertFalse(plist.exists())
            self.assertIs(ctl.plist_existed_at_bootout, False)


def _write_executable(path: Path, *, content: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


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


class _FakeSettings:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.opened: list[str] = []

    def __call__(self, url: str) -> bool:
        self.opened.append(url)
        return self.ok


class _FakeTcc:
    def __init__(self, *results: TccStatus) -> None:
        self._results = list(results)
        self.probes = 0
        self.requests = 0

    def probe(self, _interpreter: Path) -> TccStatus:
        self.probes += 1
        if not self._results:
            raise AssertionError("unexpected TCC probe")
        return self._results.pop(0)

    def request(self, _interpreter: Path) -> TccStatus:
        self.requests += 1
        return TccStatus(False, False)


class _ProbeLaunchctl:
    """Plays the probe job: on bootstrap, writes *payload* to its output path."""

    def __init__(
        self,
        payload: str | None,
        *,
        bootstrap_code: int = 0,
        exit_code: int | None = None,
    ) -> None:
        self.bootstrap_code = bootstrap_code
        self.calls: list[list[str]] = []
        self.exit_code = exit_code
        self.payload = payload
        self.program: list[str] | None = None

    def __call__(
        self, argv: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        import plistlib

        self.calls.append(list(argv))
        if argv[1] == "print":
            state = "(never exited)" if self.exit_code is None else self.exit_code
            return subprocess.CompletedProcess(
                argv, 0, f"\tlast exit code = {state}\n", ""
            )
        if argv[1] != "bootstrap":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.bootstrap_code != 0:
            return subprocess.CompletedProcess(argv, self.bootstrap_code, "", "")
        with Path(argv[3]).open("rb") as handle:
            self.program = list(plistlib.load(handle)["ProgramArguments"])
        if self.payload is not None:
            Path(self.program[-1]).write_text(self.payload, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")


class SpottyBunnyCompleteTests(SimpleTestCase):
    def test_apply_completion_appends_when_start_position_is_zero(self) -> None:
        from app.spotty_bunny_complete import CompletionRow, apply_completion

        row = CompletionRow(insert="the-hcma/bunnify", meta="", start_position=0)
        self.assertEqual(apply_completion("pr ", row), "pr the-hcma/bunnify")

    def test_apply_completion_replaces_prefix(self) -> None:
        from app.spotty_bunny_complete import CompletionRow, apply_completion

        row = CompletionRow(insert="gh", meta="GitHub", start_position=-1)
        self.assertEqual(apply_completion("g", row), "gh")

    def test_github_param_completion_blocked_message_when_unauthenticated(
        self,
    ) -> None:
        import logging
        import subprocess
        from unittest.mock import patch

        from app.client import KeyEntry
        from app.completion_spec import ParamCompleteSpec
        from app.github_complete import (
            GITHUB_AUTH_NEEDED_MESSAGE,
            clear_github_completion_cache,
        )
        from app.spotty_bunny_complete import github_param_completion_blocked_message

        clear_github_completion_cache()
        entries = [
            KeyEntry(
                key="prh",
                description="pulls",
                url="https://github.com/the-hcma/#{repo}/pulls",
                params=("repo",),
                complete={
                    "repo": ParamCompleteSpec(kind="github_repo", org="the-hcma"),
                },
            )
        ]

        def gh_runner(*, args, **_kwargs):
            return subprocess.CompletedProcess(
                args=list(args), returncode=1, stdout="", stderr=""
            )

        with (
            patch("app.github_complete.gh_is_available", return_value=True),
            self.assertLogs("app.github_complete", level=logging.WARNING),
        ):
            message = github_param_completion_blocked_message(
                "prh dom",
                entries,
                environ={"PATH": "/usr/bin"},
                runner=gh_runner,
            )
        self.assertEqual(message, GITHUB_AUTH_NEEDED_MESSAGE)
        clear_github_completion_cache()

    def test_github_param_completion_blocked_message_none_when_authed(
        self,
    ) -> None:
        import subprocess

        from app.client import KeyEntry
        from app.completion_spec import ParamCompleteSpec
        from app.github_complete import clear_github_completion_cache
        from app.spotty_bunny_complete import github_param_completion_blocked_message

        clear_github_completion_cache()
        entries = [
            KeyEntry(
                key="prh",
                description="pulls",
                url="https://github.com/the-hcma/#{repo}/pulls",
                params=("repo",),
                complete={
                    "repo": ParamCompleteSpec(kind="github_repo", org="the-hcma"),
                },
            )
        ]

        def gh_runner(*, args, **_kwargs):
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="tok\n", stderr=""
            )

        message = github_param_completion_blocked_message(
            "prh dom",
            entries,
            environ={"PATH": "/usr/bin"},
            runner=gh_runner,
        )
        self.assertIsNone(message)
        clear_github_completion_cache()

    def test_show_completions_captures_prefix_before_hide(self) -> None:
        """Regression: hide clears _completion_prefix; blocked message needs a copy."""
        from pathlib import Path

        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        marker = "def _show_completions("
        start = source.index(marker)
        chunk = source[start : start + 1100]
        prefix_idx = chunk.index("prefix = self._completion_prefix")
        hide_idx = chunk.index("self._hide_completions()")
        self.assertLess(prefix_idx, hide_idx)
        self.assertIn("surface_blocked_github_completion(", chunk)
        self.assertIn(
            "github_param_completion_blocked_message(text, entries)",
            source,
        )

    def test_surface_blocked_github_completion_sets_status_and_warns(self) -> None:
        import logging

        from app.github_complete import (
            GITHUB_AUTH_NEEDED_MESSAGE,
            clear_github_completion_cache,
        )
        from app.spotty_bunny_complete import surface_blocked_github_completion

        clear_github_completion_cache()
        statuses: list[str] = []
        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            surfaced = surface_blocked_github_completion(
                "prh dom",
                GITHUB_AUTH_NEEDED_MESSAGE,
                set_status=statuses.append,
            )
        self.assertTrue(surfaced)
        self.assertEqual(statuses, [GITHUB_AUTH_NEEDED_MESSAGE])
        self.assertTrue(any("blocked" in line.lower() for line in logged.output))
        # Second call within throttle window should not add another WARNING.
        with self.assertRaises(AssertionError):
            with self.assertLogs("app.github_complete", level=logging.WARNING):
                surface_blocked_github_completion(
                    "prh bun",
                    GITHUB_AUTH_NEEDED_MESSAGE,
                    set_status=statuses.append,
                )
        self.assertEqual(
            statuses,
            [GITHUB_AUTH_NEEDED_MESSAGE, GITHUB_AUTH_NEEDED_MESSAGE],
        )
        clear_github_completion_cache()

    def test_surface_blocked_github_completion_noop_without_message(self) -> None:
        from app.spotty_bunny_complete import surface_blocked_github_completion

        statuses: list[str] = []
        self.assertFalse(
            surface_blocked_github_completion(
                "prh dom",
                None,
                set_status=statuses.append,
            )
        )
        self.assertEqual(statuses, [])

    def test_completion_still_current_requires_matching_seq_and_field(self) -> None:
        from app.spotty_bunny_complete import completion_still_current

        self.assertTrue(
            completion_still_current(expected_seq=2, field="gh", prefix="gh", seq=2)
        )
        self.assertFalse(
            completion_still_current(expected_seq=2, field="gho", prefix="gh", seq=2)
        )
        self.assertFalse(
            completion_still_current(expected_seq=2, field="gh", prefix="gh", seq=3)
        )

    def test_completion_row_after_selector_supports_page_keys(self) -> None:
        from app.spotty_bunny_complete import (
            completion_row_after_selector,
            is_completion_navigation_selector,
        )

        self.assertEqual(
            completion_row_after_selector(7, row_count=20, selector="pageUp:"),
            2,
        )
        self.assertEqual(
            completion_row_after_selector(7, row_count=20, selector="pageDown:"),
            12,
        )
        self.assertEqual(
            completion_row_after_selector(7, row_count=20, selector="scrollPageUp:"),
            2,
        )
        self.assertEqual(
            completion_row_after_selector(7, row_count=20, selector="scrollPageDown:"),
            12,
        )
        self.assertEqual(
            completion_row_after_selector(0, row_count=3, selector="moveDown:"),
            1,
        )
        self.assertTrue(is_completion_navigation_selector("scrollPageUp:"))
        self.assertTrue(is_completion_navigation_selector("pageDown:"))

    def test_completion_navigation_disposition_scopes_page_visibility(self) -> None:
        from app.spotty_bunny_complete import completion_navigation_disposition

        self.assertEqual(
            completion_navigation_disposition(
                "moveDown:", has_rows=True, table_visible=False
            ),
            "consume",
        )
        self.assertEqual(
            completion_navigation_disposition(
                "moveUp:", has_rows=True, table_visible=True
            ),
            "move",
        )
        self.assertEqual(
            completion_navigation_disposition(
                "scrollPageDown:", has_rows=True, table_visible=False
            ),
            "ignore",
        )
        self.assertEqual(
            completion_navigation_disposition(
                "pageUp:", has_rows=True, table_visible=True
            ),
            "move",
        )
        self.assertIsNone(
            completion_navigation_disposition(
                "moveDown:", has_rows=False, table_visible=False
            )
        )

    def test_edit_action_for_key_maps_command_chords(self) -> None:
        from app.spotty_bunny_edit import (
            edit_action_for_key,
            edit_command_modifiers_ok,
            is_line_end_selector,
            is_line_navigation_selector,
            is_line_start_selector,
            line_navigation_modifies_selection,
            line_navigation_selected_range,
        )

        self.assertEqual(
            edit_action_for_key("v", command=True, shift=False),
            "paste:",
        )
        self.assertEqual(
            edit_action_for_key("c", command=True, shift=False),
            "copy:",
        )
        self.assertEqual(
            edit_action_for_key("x", command=True, shift=False),
            "cut:",
        )
        self.assertEqual(
            edit_action_for_key("a", command=True, shift=False),
            "selectAll:",
        )
        self.assertEqual(
            edit_action_for_key("z", command=True, shift=False),
            "undo:",
        )
        self.assertEqual(
            edit_action_for_key("z", command=True, shift=True),
            "redo:",
        )
        self.assertIsNone(edit_action_for_key("v", command=False, shift=False))
        self.assertIsNone(edit_action_for_key("b", command=True, shift=False))
        self.assertTrue(
            edit_command_modifiers_ok(command=True, control=False, option=False)
        )
        self.assertFalse(
            edit_command_modifiers_ok(command=True, control=True, option=False)
        )
        self.assertFalse(
            edit_command_modifiers_ok(command=True, control=False, option=True)
        )
        self.assertFalse(
            edit_command_modifiers_ok(command=False, control=False, option=False)
        )
        self.assertTrue(is_line_start_selector("scrollToBeginningOfDocument:"))
        self.assertTrue(is_line_start_selector("moveToBeginningOfLine:"))
        self.assertTrue(is_line_end_selector("scrollToEndOfDocument:"))
        self.assertTrue(is_line_end_selector("moveToEndOfLine:"))
        self.assertTrue(is_line_navigation_selector("moveToBeginningOfLine:"))
        self.assertFalse(is_line_navigation_selector("moveUp:"))
        self.assertTrue(
            line_navigation_modifies_selection(
                "moveToBeginningOfLineAndModifySelection:"
            )
        )
        self.assertFalse(line_navigation_modifies_selection("moveToBeginningOfLine:"))
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=6,
                selected_length=2,
                to_start=True,
                modify=True,
                affinity_upstream=True,
            ),
            (0, 8),
        )
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=6,
                selected_length=2,
                to_start=False,
                modify=True,
                affinity_upstream=True,
            ),
            (8, 0),
        )
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=0,
                selected_length=2,
                to_start=True,
                modify=True,
                affinity_upstream=False,
            ),
            (0, 0),
        )
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=0,
                selected_length=2,
                to_start=False,
                modify=True,
                affinity_upstream=False,
            ),
            (0, 8),
        )
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=5,
                selected_length=0,
                to_start=True,
                modify=False,
                affinity_upstream=False,
            ),
            (0, 0),
        )
        self.assertEqual(
            line_navigation_selected_range(
                text_length=8,
                selected_location=5,
                selected_length=0,
                to_start=False,
                modify=False,
                affinity_upstream=False,
            ),
            (8, 0),
        )

    def test_empty_prefix_tab_lists_without_auto_insert(self) -> None:
        from app.spotty_bunny_complete import (
            CompletionRow,
            completion_browse_all,
            completion_table_should_show,
            should_auto_insert_completion,
        )

        rows = [
            CompletionRow(insert="gh", meta="GitHub", start_position=0),
            CompletionRow(insert="gm", meta="Gmail", start_position=0),
        ]
        self.assertTrue(completion_browse_all(""))
        self.assertFalse(completion_browse_all("   "))
        self.assertFalse(completion_browse_all("g"))
        self.assertFalse(should_auto_insert_completion("", rows))
        self.assertTrue(should_auto_insert_completion("g", rows))
        self.assertTrue(completion_table_should_show("", rows))
        self.assertTrue(completion_table_should_show("", rows[:1]))
        self.assertFalse(completion_table_should_show("g", rows[:1]))
        self.assertTrue(completion_table_should_show("g", rows))

    def test_field_editor_selector_name_normalizes_forms(self) -> None:
        from app.spotty_bunny_complete import field_editor_selector_name

        self.assertEqual(field_editor_selector_name("insertTab:"), "insertTab:")
        self.assertEqual(field_editor_selector_name(b"insertTab:"), "insertTab:")
        self.assertEqual(
            field_editor_selector_name("<unbound selector insertTab: at 0x10ccfd840>"),
            "insertTab:",
        )

        class _Sel:
            selector = b"selectNextKeyView:"

        self.assertEqual(field_editor_selector_name(_Sel()), "selectNextKeyView:")

    def test_first_token_fuzzy_matches_description(self) -> None:
        from app.client import KeyEntry
        from app.spotty_bunny_complete import completions_for, make_spotty_completer

        completer = make_spotty_completer(
            entries=[
                KeyEntry(key="gh", description="GitHub"),
                KeyEntry(key="g", description="Google"),
            ]
        )
        rows = completions_for("hub", completer)
        self.assertEqual([row.insert for row in rows], ["gh"])

    def test_is_tab_completion_selector_accepts_key_view_loop(self) -> None:
        from app.spotty_bunny_complete import is_tab_completion_selector

        self.assertTrue(is_tab_completion_selector("insertTab:"))
        self.assertTrue(is_tab_completion_selector(b"selectNextKeyView:"))
        self.assertTrue(is_tab_completion_selector("insertBacktab:"))
        self.assertFalse(is_tab_completion_selector("insertNewline:"))

    def test_meta_commands_are_excluded(self) -> None:
        from app.spotty_bunny_complete import completions_for, make_spotty_completer

        rows = completions_for("q", make_spotty_completer(entries=[]))
        self.assertEqual(rows, [])

    def test_open_search_uses_suggestions_fn(self) -> None:
        from app.client import KeyEntry
        from app.spotty_bunny_complete import completions_for, make_spotty_completer

        def suggestions(query: str) -> list[str]:
            if query.startswith("g "):
                return [f"{query} news"]
            return []

        completer = make_spotty_completer(
            entries=[KeyEntry(key="g", description="Google")],
            suggestions_fn=suggestions,
        )
        rows = completions_for("g hello", completer)
        self.assertEqual([row.insert for row in rows], ["g hello news"])

    def test_param_suggest_fn_is_used(self) -> None:
        from app.client import KeyEntry
        from app.spotty_bunny_complete import (
            apply_completion,
            completions_for,
            make_spotty_completer,
        )

        completer = make_spotty_completer(
            entries=[
                KeyEntry(key="pr", description="PR", params=("org/repo", "n")),
            ],
            param_suggest_fn=lambda **_kwargs: ["the-hcma/bunnify"],
        )
        rows = completions_for("pr ", completer)
        self.assertEqual([row.insert for row in rows], ["the-hcma/bunnify"])
        self.assertEqual(rows[0].start_position, 0)
        self.assertEqual(apply_completion("pr ", rows[0]), "pr the-hcma/bunnify")

    def test_wrapper_asks_first_token_fuzzy_completer(self) -> None:
        from prompt_toolkit.completion import Completion

        from app.spotty_bunny_complete import completions_for

        completer = MagicMock()
        completer.get_completions.return_value = [
            Completion("gh", start_position=-1, display_meta="GitHub"),
        ]
        rows = completions_for("g", completer)
        completer.get_completions.assert_called_once()
        document = completer.get_completions.call_args[0][0]
        self.assertEqual(document.text, "g")
        self.assertEqual([row.insert for row in rows], ["gh"])
        self.assertEqual(rows[0].meta, "GitHub")


class SpottyBunnyHistoryTests(SimpleTestCase):
    def test_append_round_trips_prompt_toolkit_file_history(self) -> None:
        from prompt_toolkit.history import FileHistory

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "repl_history"
            append_history_line("g hello", path=path)
            append_history_line("  gh  ", path=path)
            append_history_line("", path=path)
            self.assertEqual(load_history_lines(path=path), ["g hello", "gh"])
            self.assertEqual(
                list(FileHistory(str(path)).load_history_strings()),
                ["gh", "g hello"],
            )

    def test_append_unwritable_parent_is_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            parent = Path(tmp) / "blocked"
            parent.write_text("not-a-dir")
            append_history_line("gh", path=parent / "repl_history")

    def test_apply_history_selector_ignores_return(self) -> None:
        navigator = HistoryNavigator(["gh"])
        self.assertIsNone(apply_history_selector(navigator, "", "insertNewline:"))

    def test_down_at_live_line_keeps_current(self) -> None:
        navigator = HistoryNavigator(["gh"])
        self.assertEqual(navigator.down("typed"), "typed")

    def test_down_restores_draft_after_up(self) -> None:
        navigator = HistoryNavigator(["gh", "g hello"])
        self.assertEqual(navigator.up("draft"), "g hello")
        self.assertEqual(navigator.up("g hello"), "gh")
        self.assertEqual(navigator.down("gh"), "g hello")
        self.assertEqual(navigator.down("g hello"), "draft")

    def test_edit_recalled_line_becomes_draft(self) -> None:
        navigator = HistoryNavigator(["gh", "g hello"])
        self.assertEqual(navigator.up("abc"), "g hello")
        self.assertEqual(navigator.up("g hello!"), "gh")
        self.assertEqual(navigator.down("gh"), "g hello")
        self.assertEqual(navigator.down("g hello"), "g hello!")

    def test_load_invalid_utf8_returns_empty(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "repl_history"
            path.write_bytes(b"\xff\xfe")
            self.assertEqual(load_history_lines(path=path), [])

    def test_load_missing_file_returns_empty(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing" / "repl_history"
            self.assertEqual(load_history_lines(path=path), [])

    def test_up_at_oldest_stays_at_oldest(self) -> None:
        navigator = HistoryNavigator(["gh", "g hello"])
        self.assertEqual(navigator.up("draft"), "g hello")
        self.assertEqual(navigator.up("g hello"), "gh")
        self.assertEqual(navigator.up("gh"), "gh")

    def test_up_on_empty_history_keeps_current(self) -> None:
        navigator = HistoryNavigator()
        self.assertEqual(navigator.up("typed"), "typed")
        self.assertEqual(
            apply_history_selector(navigator, "typed", "moveUp:"),
            "typed",
        )
        self.assertEqual(
            apply_history_selector(navigator, "typed", "moveDown:"),
            "typed",
        )


class SpottyBunnyHotkeyTests(SimpleTestCase):
    def test_batched_hid_both_down_fires_on_completing_keycode(self) -> None:
        tracker = ChordTracker()
        self.assertTrue(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                left_down=True,
                right_down=True,
            )
        )
        tracker = ChordTracker()
        self.assertTrue(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                left_down=True,
                right_down=True,
            )
        )

    def test_both_from_idle_does_not_fire(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(tracker.sync(left_down=True, right_down=True))

    def test_describe_key_ctrl_a(self) -> None:
        self.assertEqual(describe_key(0, control=True), "CTRL-A")

    def test_describe_key_ctrl_shift_a(self) -> None:
        self.assertEqual(
            describe_key(0, control=True, shift=True),
            "CTRL-SHIFT-A",
        )

    def test_describe_key_escape(self) -> None:
        self.assertEqual(ESCAPE_KEYCODE, 53)
        self.assertEqual(describe_key(ESCAPE_KEYCODE), "Escape")

    def test_describe_key_tab(self) -> None:
        self.assertEqual(TAB_KEYCODE, 48)
        self.assertEqual(describe_key(TAB_KEYCODE), "Tab")

    def test_describe_key_letter_a(self) -> None:
        self.assertEqual(describe_key(0), "A")

    def test_describe_key_letter_d(self) -> None:
        self.assertEqual(describe_key(2), "D")

    def test_describe_key_left_control_not_prefixed(self) -> None:
        self.assertEqual(
            describe_key(CONTROL_LEFT_KEYCODE, control=True),
            "leftControl",
        )

    def test_describe_key_unknown_with_modifiers(self) -> None:
        self.assertEqual(
            describe_key(200, control=True, shift=True),
            "CTRL-SHIFT-keycode:200",
        )

    def test_page_selector_for_keycode(self) -> None:
        self.assertEqual(page_selector_for_keycode(PAGE_UP_KEYCODE), "pageUp:")
        self.assertEqual(page_selector_for_keycode(PAGE_DOWN_KEYCODE), "pageDown:")
        self.assertIsNone(page_selector_for_keycode(TAB_KEYCODE))

    def test_device_flag_sees_right_control_without_hid(self) -> None:
        left, right = resolve_control_snapshot(
            keycode=CONTROL_RIGHT_KEYCODE,
            hid_left=True,
            hid_right=False,
            flag_left=True,
            flag_right=True,
            held_left=True,
            held_right=False,
        )
        self.assertEqual((left, right), (True, True))

    def test_hid_misses_right_control_keycode_edge_fires(self) -> None:
        tracker = ChordTracker()
        left, right = resolve_control_snapshot(
            keycode=CONTROL_LEFT_KEYCODE,
            hid_left=True,
            hid_right=False,
            flag_left=True,
            flag_right=False,
            held_left=False,
            held_right=False,
        )
        self.assertFalse(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                left_down=left,
                right_down=right,
            )
        )
        left, right = resolve_control_snapshot(
            keycode=CONTROL_RIGHT_KEYCODE,
            hid_left=True,
            hid_right=False,
            flag_left=True,
            flag_right=False,
            held_left=tracker.held_left,
            held_right=tracker.held_right,
        )
        self.assertEqual((left, right), (True, True))
        self.assertTrue(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                left_down=left,
                right_down=right,
            )
        )

    def test_hid_miss_key_down_flags_key_up_fires_once(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                hid_left=True,
                hid_right=False,
                flag_left=True,
                flag_right=False,
                control_flag=True,
                flags_changed=True,
            )
        )
        right_kwargs = {
            "keycode": CONTROL_RIGHT_KEYCODE,
            "hid_left": True,
            "hid_right": False,
            "flag_left": True,
            "flag_right": False,
            "control_flag": True,
        }
        self.assertFalse(
            apply_control_event(tracker, flags_changed=False, **right_kwargs)
        )
        self.assertTrue(
            apply_control_event(tracker, flags_changed=True, **right_kwargs)
        )
        self.assertFalse(
            apply_control_event(tracker, flags_changed=True, **right_kwargs)
        )
        self.assertFalse(
            apply_control_event(tracker, flags_changed=False, **right_kwargs)
        )
        self.assertTrue(tracker.held_left)
        self.assertTrue(tracker.held_right)

    def test_hid_miss_right_release_then_repress_fires(self) -> None:
        clock = _FakeClock()
        tracker = ChordTracker(monotonic=clock)
        held_left = {
            "hid_left": True,
            "hid_right": False,
            "flag_left": True,
            "flag_right": False,
            "control_flag": True,
        }
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                flags_changed=True,
                **held_left,
            )
        )
        self.assertTrue(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                flags_changed=True,
                **held_left,
            )
        )
        clock.advance(0.001)
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                flags_changed=True,
                **held_left,
            )
        )
        self.assertTrue(tracker.held_right)
        clock.advance(0.029)
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                flags_changed=True,
                **held_left,
            )
        )
        self.assertTrue(tracker.held_left)
        self.assertFalse(tracker.held_right)
        clock.advance(0.07)
        self.assertTrue(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                flags_changed=True,
                **held_left,
            )
        )

    def test_hid_misses_both_controls_press_release_repress(self) -> None:
        tracker = ChordTracker()
        miss = {
            "hid_left": False,
            "hid_right": False,
            "flag_left": False,
            "flag_right": False,
        }
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                control_flag=True,
                flags_changed=True,
                **miss,
            )
        )
        self.assertTrue(tracker.held_left)
        self.assertFalse(tracker.held_right)
        self.assertTrue(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                control_flag=True,
                flags_changed=True,
                **miss,
            )
        )
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                control_flag=False,
                flags_changed=True,
                **miss,
            )
        )
        self.assertFalse(tracker.held_left)
        self.assertFalse(tracker.held_right)
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                control_flag=True,
                flags_changed=True,
                **miss,
            )
        )
        self.assertTrue(
            apply_control_event(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                control_flag=True,
                flags_changed=True,
                **miss,
            )
        )

    def test_hid_misses_left_control_keycode_edge_fires(self) -> None:
        tracker = ChordTracker()
        left, right = resolve_control_snapshot(
            keycode=CONTROL_RIGHT_KEYCODE,
            hid_left=False,
            hid_right=True,
            flag_left=False,
            flag_right=True,
            held_left=False,
            held_right=False,
            control_flag=True,
        )
        self.assertFalse(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_RIGHT_KEYCODE,
                left_down=left,
                right_down=right,
            )
        )
        left, right = resolve_control_snapshot(
            keycode=CONTROL_LEFT_KEYCODE,
            hid_left=False,
            hid_right=True,
            flag_left=False,
            flag_right=True,
            held_left=tracker.held_left,
            held_right=tracker.held_right,
            control_flag=True,
        )
        self.assertEqual((left, right), (True, True))
        self.assertTrue(
            apply_hid_snapshot(
                tracker,
                keycode=CONTROL_LEFT_KEYCODE,
                left_down=left,
                right_down=right,
            )
        )

    def test_hold_left_then_right_fires_once(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(tracker.sync(left_down=True, right_down=False))
        self.assertTrue(tracker.sync(left_down=True, right_down=True))
        self.assertFalse(tracker.sync(left_down=True, right_down=True))

    def test_hold_right_then_left_fires_once(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(tracker.sync(left_down=False, right_down=True))
        self.assertTrue(tracker.sync(left_down=True, right_down=True))

    def test_release_one_then_press_again_fires(self) -> None:
        tracker = ChordTracker()
        tracker.sync(left_down=True, right_down=False)
        tracker.sync(left_down=True, right_down=True)
        self.assertFalse(tracker.sync(left_down=True, right_down=False))
        self.assertTrue(tracker.sync(left_down=True, right_down=True))

    def test_sequential_singles_do_not_fire(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(tracker.sync(left_down=True, right_down=False))
        self.assertFalse(tracker.sync(left_down=False, right_down=False))
        self.assertFalse(tracker.sync(left_down=False, right_down=True))

    def test_keycode_edge_skipped_when_not_flags_changed(self) -> None:
        left, right = resolve_control_snapshot(
            keycode=CONTROL_RIGHT_KEYCODE,
            hid_left=True,
            hid_right=False,
            flag_left=True,
            flag_right=False,
            held_left=True,
            held_right=False,
            control_flag=True,
            flags_changed=False,
        )
        self.assertEqual((left, right), (True, False))

    def test_shift_flags_changed_does_not_drop_held_right(self) -> None:
        left, right = resolve_control_snapshot(
            keycode=56,
            hid_left=True,
            hid_right=False,
            flag_left=True,
            flag_right=False,
            held_left=True,
            held_right=True,
            control_flag=True,
            flags_changed=True,
        )
        self.assertEqual((left, right), (True, True))


class SpottyBunnyConfigurableChordTests(SimpleTestCase):
    """Option/Command chord support (bunnify#414)."""

    def test_resolve_chord_keys_control(self) -> None:
        keys = resolve_chord_keys("control")
        self.assertEqual(keys.name, "control")
        self.assertEqual(keys.left_keycode, CONTROL_LEFT_KEYCODE)
        self.assertEqual(keys.right_keycode, CONTROL_RIGHT_KEYCODE)
        self.assertEqual(keys.left_device_mask, DEVICE_LEFT_CONTROL_MASK)
        self.assertEqual(keys.right_device_mask, DEVICE_RIGHT_CONTROL_MASK)

    def test_resolve_chord_keys_option(self) -> None:
        keys = resolve_chord_keys("option")
        self.assertEqual(keys.name, "option")
        self.assertEqual(keys.left_keycode, OPTION_LEFT_KEYCODE)
        self.assertEqual(keys.right_keycode, OPTION_RIGHT_KEYCODE)
        self.assertEqual(keys.left_device_mask, DEVICE_LEFT_OPTION_MASK)
        self.assertEqual(keys.right_device_mask, DEVICE_RIGHT_OPTION_MASK)

    def test_resolve_chord_keys_command(self) -> None:
        keys = resolve_chord_keys("command")
        self.assertEqual(keys.name, "command")
        self.assertEqual(keys.left_keycode, COMMAND_LEFT_KEYCODE)
        self.assertEqual(keys.right_keycode, COMMAND_RIGHT_KEYCODE)
        self.assertEqual(keys.left_device_mask, DEVICE_LEFT_COMMAND_MASK)
        self.assertEqual(keys.right_device_mask, DEVICE_RIGHT_COMMAND_MASK)

    def test_resolve_chord_keys_is_case_insensitive(self) -> None:
        self.assertEqual(resolve_chord_keys("OPTION").name, "option")

    def test_resolve_chord_keys_unknown_choice_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_chord_keys("shift")

    def test_resolve_chord_keys_auto_without_external_keyboard_is_option(
        self,
    ) -> None:
        self.assertEqual(
            resolve_chord_keys("auto", has_external_keyboard=False).name, "option"
        )

    def test_resolve_chord_keys_auto_with_external_keyboard_is_control(
        self,
    ) -> None:
        self.assertEqual(
            resolve_chord_keys("auto", has_external_keyboard=True).name, "control"
        )

    def test_option_chord_fires_like_control_chord(self) -> None:
        tracker = ChordTracker()
        self.assertFalse(
            apply_control_event(
                tracker,
                keycode=OPTION_LEFT_KEYCODE,
                hid_left=True,
                hid_right=False,
                flag_left=True,
                flag_right=False,
                control_flag=True,
                flags_changed=True,
                left_keycode=OPTION_LEFT_KEYCODE,
                right_keycode=OPTION_RIGHT_KEYCODE,
            )
        )
        self.assertTrue(
            apply_control_event(
                tracker,
                keycode=OPTION_RIGHT_KEYCODE,
                hid_left=True,
                hid_right=True,
                flag_left=True,
                flag_right=True,
                control_flag=True,
                flags_changed=True,
                left_keycode=OPTION_LEFT_KEYCODE,
                right_keycode=OPTION_RIGHT_KEYCODE,
            )
        )

    def test_option_chord_ignores_control_keycodes(self) -> None:
        """A configured Option chord must not fire on Control key events."""
        tracker = ChordTracker()
        apply_control_event(
            tracker,
            keycode=CONTROL_LEFT_KEYCODE,
            hid_left=False,
            hid_right=False,
            flag_left=False,
            flag_right=False,
            control_flag=False,
            flags_changed=True,
            left_keycode=OPTION_LEFT_KEYCODE,
            right_keycode=OPTION_RIGHT_KEYCODE,
        )
        self.assertFalse(tracker.held_left)
        self.assertFalse(tracker.held_right)

    def test_command_chord_snapshot_resolution(self) -> None:
        left, right = resolve_control_snapshot(
            keycode=COMMAND_RIGHT_KEYCODE,
            hid_left=True,
            hid_right=True,
            flag_left=True,
            flag_right=True,
            held_left=True,
            held_right=False,
            control_flag=True,
            flags_changed=True,
            left_keycode=COMMAND_LEFT_KEYCODE,
            right_keycode=COMMAND_RIGHT_KEYCODE,
        )
        self.assertEqual((left, right), (True, True))


class SpottyBunnyQuitTests(SimpleTestCase):
    def test_post_application_wake_event_posts_at_start(self) -> None:
        ns_app = MagicMock()
        other_event = MagicMock(return_value="wake")
        post_application_wake_event(
            event_type=15,
            ns_app=ns_app,
            other_event=other_event,
        )
        other_event.assert_called_once_with(
            15,
            (0.0, 0.0),
            0,
            0.0,
            0,
            None,
            0,
            0,
            0,
        )
        ns_app.postEvent_atStart_.assert_called_once_with("wake", True)

    def test_quit_ns_app_stops_then_wakes(self) -> None:
        order: list[str] = []
        ns_app = MagicMock()
        ns_app.stop_.side_effect = lambda _sender: order.append("stop")

        def post_wake() -> None:
            order.append("wake")

        quit_ns_app(ns_app=ns_app, post_wake=post_wake)
        self.assertEqual(order, ["stop", "wake"])

    def test_wake_event_selector_is_wired_in_app_module(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("WAKE_EVENT_SELECTOR", source)
        self.assertEqual(
            WAKE_EVENT_SELECTOR,
            "otherEventWithType_location_modifierFlags_timestamp_windowNumber"
            "_context_subtype_data1_data2_",
        )


class SpottyBunnyLaunchTests(SimpleTestCase):
    def test_ensure_spotty_bunny_running_skips_when_already_running(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            (pid_dir / SPOTTY_BUNNY_PID_FILE).write_text(f"{os.getpid()}\n")
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )

    def test_ensure_spotty_bunny_running_spawns_on_darwin(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="abc1234",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        spawn=lambda _cmd: 4242,
                    )
                )
            self.assertEqual(
                (pid_dir / SPOTTY_BUNNY_PID_FILE).read_text(encoding="utf-8"),
                "4242\nabc1234\n",
            )

    def test_ensure_spotty_bunny_running_honors_cli_commit_override(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="stalecommit",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        cli_commit="newcommit9",
                        pid_dir=pid_dir,
                        spawn=lambda _cmd: 4242,
                    )
                )
            self.assertEqual(
                (pid_dir / SPOTTY_BUNNY_PID_FILE).read_text(encoding="utf-8"),
                "4242\nnewcommit9\n",
            )

    def test_ensure_spotty_bunny_running_force_restart_matching_commit(
        self,
    ) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        spawned: list[int] = []

        def spawn(_cmd: object) -> int:
            spawned.append(5151)
            return 5151

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            (pid_dir / SPOTTY_BUNNY_PID_FILE).write_text(
                "4242\nsamecommit\n",
                encoding="utf-8",
            )
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="samecommit",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
                patch("app.spotty_bunny_launch.stop_spotty_bunny") as stop,
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        force_restart=True,
                        pid_dir=pid_dir,
                        spawn=spawn,
                    )
                )
            stop.assert_called_once_with(pid_dir=pid_dir)
            self.assertEqual(spawned, [5151])
            self.assertEqual(
                (pid_dir / SPOTTY_BUNNY_PID_FILE).read_text(encoding="utf-8"),
                "5151\nsamecommit\n",
            )

    def test_ensure_spotty_bunny_running_keeps_mismatch_when_declined(
        self,
    ) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            (pid_dir / SPOTTY_BUNNY_PID_FILE).write_text(
                "4242\noldcommit\n",
                encoding="utf-8",
            )
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="newcommit",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        restart=lambda _recorded, _current: False,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )

    def test_ensure_spotty_bunny_running_restarts_on_commit_mismatch(
        self,
    ) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        spawned: list[int] = []

        def spawn(_cmd: object) -> int:
            spawned.append(99)
            return 99

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            (pid_dir / SPOTTY_BUNNY_PID_FILE).write_text(
                "4242\noldcommit\n",
                encoding="utf-8",
            )
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="newcommit",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
                patch("app.spotty_bunny_launch._terminate_pid"),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        restart=lambda recorded, current: (
                            recorded == "oldcommit" and current == "newcommit"
                        ),
                        spawn=spawn,
                    )
                )
            self.assertEqual(spawned, [99])
            self.assertEqual(
                (pid_dir / SPOTTY_BUNNY_PID_FILE).read_text(encoding="utf-8"),
                "99\nnewcommit\n",
            )

    def test_ensure_spotty_bunny_running_bootout_then_installs(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            (pid_dir / SPOTTY_BUNNY_PID_FILE).write_text(
                "4242\noldcommit\n",
                encoding="utf-8",
            )
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="newcommit",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
                patch("app.spotty_bunny_launch._terminate_pid"),
                patch("app.spotty_bunny_agent.bootout_loaded_agent") as bootout,
                patch("app.spotty_bunny_agent.install_agent", return_value=0),
                patch(
                    "app.spotty_bunny_launch.spotty_bunny_is_running",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        installed=True,
                        loaded=True,
                        restart=lambda _recorded, _current: True,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )
            bootout.assert_called_once()

    def test_ensure_spotty_bunny_running_does_not_spawn_after_install_timeout(
        self,
    ) -> None:
        from app.spotty_bunny_launch import ensure_spotty_bunny_running

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch("app.spotty_bunny_agent.install_agent", return_value=0),
                patch(
                    "app.spotty_bunny_launch.SPOTTY_BUNNY_LAUNCHD_WAIT_S",
                    0,
                ),
                patch(
                    "app.spotty_bunny_launch.spotty_bunny_is_running",
                    return_value=False,
                ),
            ):
                self.assertFalse(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        installed=True,
                        loaded=False,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )

    def test_ensure_spotty_bunny_running_installs_when_agent_present(self) -> None:
        from app.spotty_bunny_launch import ensure_spotty_bunny_running

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_agent.install_agent",
                    return_value=0,
                ) as install,
                patch(
                    "app.spotty_bunny_launch.spotty_bunny_is_running",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        installed=True,
                        loaded=False,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )
            install.assert_called_once_with(skip_chord_confirm=True)

    def test_ensure_spotty_bunny_running_polls_until_launchd_overlay_is_live(
        self,
    ) -> None:
        from app.spotty_bunny_launch import ensure_spotty_bunny_running

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch("app.spotty_bunny_agent.install_agent", return_value=0),
                patch(
                    "app.spotty_bunny_launch.SPOTTY_BUNNY_LAUNCHD_WAIT_S",
                    1.0,
                ),
                patch(
                    "app.spotty_bunny_launch.SPOTTY_BUNNY_STARTUP_WAIT_S",
                    0,
                ),
                patch(
                    "app.spotty_bunny_launch.spotty_bunny_is_running",
                    side_effect=[False, False, True],
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        installed=True,
                        loaded=False,
                        spawn=lambda _cmd: self.fail("should not spawn"),
                    )
                )

    def test_ensure_spotty_bunny_running_spawns_when_install_fails(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        spawned: list[int] = []

        def spawn(_cmd: object) -> int:
            spawned.append(99)
            return 99

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="abc1234",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
                patch("app.spotty_bunny_agent.install_agent", return_value=1),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        installed=True,
                        loaded=False,
                        spawn=spawn,
                    )
                )
            self.assertEqual(spawned, [99])
            self.assertEqual(
                (pid_dir / SPOTTY_BUNNY_PID_FILE).read_text(encoding="utf-8"),
                "99\nabc1234\n",
            )

    def test_ensure_spotty_bunny_running_fails_when_child_exits(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=False,
                ),
            ):
                self.assertFalse(
                    ensure_spotty_bunny_running(
                        pid_dir=pid_dir,
                        spawn=lambda _cmd: 4242,
                    )
                )
            self.assertFalse((pid_dir / SPOTTY_BUNNY_PID_FILE).exists())

    def test_spotty_bunny_local_bin_name_matches_platform(self) -> None:
        from app.spotty_bunny_launch import SPOTTY_BUNNY_LOCAL_BIN_NAME

        # Pinned independently of the fixtures below, which build their
        # local-bin filename from this same constant: without this, a
        # regression in the constant itself couldn't be caught by those
        # tests (they'd still agree with whatever the constant says).
        expected = "spotty-bunny.exe" if sys.platform == "win32" else "spotty-bunny"
        self.assertEqual(SPOTTY_BUNNY_LOCAL_BIN_NAME, expected)

    def test_spotty_bunny_command_prefers_executable_local_bin(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_LOCAL_BIN_NAME,
            spotty_bunny_command,
        )

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            preferred = local_bin / SPOTTY_BUNNY_LOCAL_BIN_NAME
            _write_executable(preferred)
            path_bin = home / "path-bin"
            path_bin.mkdir()
            other = path_bin / "spotty-bunny"
            _write_executable(other)
            with (
                patch("app.spotty_bunny_launch.Path.home", return_value=home),
                patch(
                    "app.spotty_bunny_launch.shutil.which",
                    return_value=str(other),
                ),
            ):
                self.assertEqual(spotty_bunny_command(), [str(preferred)])

    def test_spotty_bunny_command_skips_non_executable_local_bin(self) -> None:
        from app.spotty_bunny_launch import spotty_bunny_command

        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            # os.access(path, os.X_OK) on Windows is existence-based (it
            # doesn't consult permission bits), so a same-named stale file
            # at the canonical launcher path would be indistinguishable
            # from a real one there -- chmod alone (as the fixtures below
            # rely on) can't simulate "present but not launchable" on
            # Windows. Using a name distinct from SPOTTY_BUNNY_LOCAL_BIN_NAME
            # keeps this meaningful on every platform: local.is_file() at
            # the canonical path is simply False, so the code falls
            # through to PATH -- the behavior this test guards.
            stale_name = (
                "spotty-bunny.stale" if sys.platform == "win32" else "spotty-bunny"
            )
            stale = local_bin / stale_name
            stale.write_text("stale wrapper\n", encoding="utf-8")
            path_bin = home / "path-bin"
            path_bin.mkdir()
            other = path_bin / "spotty-bunny"
            _write_executable(other)
            with (
                patch("app.spotty_bunny_launch.Path.home", return_value=home),
                patch(
                    "app.spotty_bunny_launch.shutil.which",
                    return_value=str(other),
                ),
            ):
                self.assertEqual(spotty_bunny_command(), [str(other)])

    def test_spotty_bunny_is_running_clears_stale_pid(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            ensure_spotty_bunny_running,
            spotty_bunny_is_running,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            pid_path = pid_dir / SPOTTY_BUNNY_PID_FILE
            pid_path.write_text("999999999\n", encoding="utf-8")
            self.assertFalse(spotty_bunny_is_running(pid_dir=pid_dir))
            self.assertFalse(pid_path.exists())

            spawned: list[object] = []

            def spawn(_cmd: object) -> int:
                spawned.append(_cmd)
                return 4242

            with (
                patch("app.spotty_bunny_launch.sys.platform", "darwin"),
                patch(
                    "app.spotty_bunny_launch.git_commit",
                    return_value="abc1234",
                ),
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
            ):
                self.assertTrue(
                    ensure_spotty_bunny_running(pid_dir=pid_dir, spawn=spawn)
                )
            self.assertEqual(len(spawned), 1)
            self.assertEqual(pid_path.read_text(encoding="utf-8"), "4242\nabc1234\n")

    def test_clear_spotty_bunny_pid_leaves_successor(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            clear_spotty_bunny_pid,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            pid_path = pid_dir / SPOTTY_BUNNY_PID_FILE
            pid_path.write_text("99\nnewcommit\n", encoding="utf-8")
            clear_spotty_bunny_pid(only_pid=1, pid_dir=pid_dir)
            self.assertTrue(pid_path.exists())
            clear_spotty_bunny_pid(only_pid=99, pid_dir=pid_dir)
            self.assertFalse(pid_path.exists())

    def test_stop_spotty_bunny_clears_pid_file(self) -> None:
        from app.spotty_bunny_launch import (
            SPOTTY_BUNNY_PID_FILE,
            stop_spotty_bunny,
        )

        with TemporaryDirectory() as tmp:
            pid_dir = Path(tmp)
            pid_path = pid_dir / SPOTTY_BUNNY_PID_FILE
            pid_path.write_text("4242\n", encoding="utf-8")
            with (
                patch(
                    "app.spotty_bunny_launch._spotty_bunny_process_alive",
                    return_value=True,
                ),
                patch("app.spotty_bunny_launch._terminate_pid") as terminate,
            ):
                self.assertTrue(stop_spotty_bunny(pid_dir=pid_dir))
            terminate.assert_called_once_with(4242)
            self.assertFalse(pid_path.exists())

    def test_perform_install_skips_chord_confirm(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def _perform_install(self) -> None:", source)
        self.assertIn("install_agent(skip_chord_confirm=True)", source)

    def test_placeholder_documents_examples(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("gh, c, yt, docs", source)
        self.assertIn("Tab is your friend :)", source)

    def test_primary_screen_uses_menu_bar_display(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("screens[0]", source)
        self.assertNotIn("mainScreen()", source)

    def test_about_panel_constants(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_about.py"
        ).read_text(encoding="utf-8")
        self.assertIn("Copyright © 2026 Henrique Andrade (GitHub's thehcma)", source)
        self.assertIn("https://github.com/thehcma", source)
        self.assertIn("Search and open your Bunnify shortcuts", source)
        self.assertNotIn("Quick shortcut overlay for Bunnify", source)
        self.assertIn("about_version_text_and_links", source)
        self.assertIn("ABOUT_PANEL_MAX_WIDTH", source)
        self.assertIn("ABOUT_FILL_RGB", source)
        self.assertIn("ABOUT_FRAME_RGB", source)
        self.assertIn("ABOUT_LABEL_RGB", source)
        self.assertIn("ABOUT_LINK_RGB", source)
        self.assertIn("ABOUT_WARN_RGB", source)
        self.assertIn("Update available:", source)
        self.assertIn("SpottyBunnyAboutPanel", source)
        self.assertIn("cancelOperation_", source)
        self.assertIn("performKeyEquivalent_", source)
        self.assertIn("releaseEscape_", source)
        self.assertIn("dismissWithEscape_", source)
        self.assertIn("control_textView_doCommandBySelector_", source)
        self.assertIn("setDelegate_(field)", source)
        self.assertIn("apply_spotty_chrome", source)
        self.assertIn("setUsesSingleLineMode_(False)", source)
        self.assertIn("NSLineBreakByWordWrapping", source)
        self.assertIn("pointingHandCursor", source)
        self.assertIn("NSTrackingActiveAlways", source)
        self.assertIn("_AboutLinkField", source)
        self.assertIn("load_about_runtime_info", source)
        self.assertIn("about_details_text_and_links", source)
        self.assertIn("about_version_text_and_links", source)
        self.assertIn("_multi_link_field", source)
        self.assertIn("textView_clickedOnLink_atIndex_", source)
        self.assertIn("handle_about_link_click", source)
        info_source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_about_info.py"
        ).read_text(encoding="utf-8")
        self.assertIn("Local server", info_source)
        self.assertIn("Remote server", info_source)
        license_url = "https://github.com/the-hcma/bunnify/blob/main/LICENSE"
        self.assertIn(license_url, info_source)
        self.assertIn("Bookmarks:", info_source)
        self.assertIn("GitHub:", info_source)
        self.assertIn("License:", info_source)
        self.assertIn("Repository:", info_source)
        self.assertIn("SPOTTY_BUNNY_REPO_URL", info_source)
        self.assertIn("PYPI_PROJECT_URL", info_source)
        self.assertIn('["open", "-t", path.as_posix()]', info_source)
        self.assertIn("def about_details_text_and_links", info_source)
        self.assertIn("def about_link_spans", info_source)
        self.assertIn("def about_version_text_and_links", info_source)
        self.assertIn("def handle_about_link_click", info_source)

    def test_search_field_is_centered_with_logo_on_right(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("NSTextAlignmentLeft", source)
        self.assertIn("_CenteredFieldCell", source)
        self.assertIn("FIELD_TEXT_INSET", source)
        self.assertIn("editWithFrame_inView_editor_delegate_event_", source)
        self.assertIn("selectWithFrame_inView_editor_delegate_start_length_", source)
        self.assertIn("NSColor.blackColor()", source)
        self.assertIn("setBezeled_(False)", source)
        self.assertIn("NSFocusRingTypeNone", source)
        self.assertIn("PANEL_INSET", source)
        self.assertIn("LOGO_LEFT = PANEL_WIDTH - FIELD_LEFT - LOGO_SIZE", source)

    def test_search_panel_can_become_key_for_typing(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("class SpottyBunnyPanel", source)
        self.assertIn("canBecomeKeyWindow", source)
        self.assertIn("SpottyBunnyPanel.alloc()", source)
        self.assertIn("class SpottyBunnySearchField", source)
        self.assertIn("SpottyBunnySearchField.alloc()", source)
        self.assertIn("_install_edit_menu", source)
        self.assertIn("_dispatch_edit_key_equivalent", source)
        self.assertIn("edit_action_for_key", source)
        self.assertIn("completion_navigation_disposition", source)
        self.assertIn("PAGE_UP_KEYCODE", source)
        self.assertIn("PAGE_DOWN_KEYCODE", source)
        complete_source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_complete.py"
        ).read_text(encoding="utf-8")
        self.assertIn("scrollPageUp:", complete_source)
        self.assertIn("scrollPageDown:", complete_source)
        self.assertIn("edit_command_modifiers_ok", source)
        self.assertIn("_completion_table_visible", source)
        self.assertIn("completion_navigation_disposition", source)
        self.assertIn("page_selector_for_keycode", source)
        self.assertIn("dismissWithEscape_", source)
        self.assertIn("releaseEscape_", source)
        self.assertIn("ESCAPE_KEYCODE", source)
        self.assertIn("TAB_KEYCODE", source)
        self.assertIn("completeWithTab_", source)
        self.assertIn("is_tab_completion_selector", source)
        self.assertNotIn("tap Tab → complete", source)
        self.assertIn("_maybe_offer_gh_install", source)
        self.assertIn("_confirm_install_gh", source)
        self.assertIn("setRefusesFirstResponder_(True)", source)
        self.assertIn("_escape_held", source)
        self.assertNotIn("ESCAPE_DISMISS_WINDOW_S", source)
        self.assertIn('{"cancel:", "cancelOperation:"}', source)
        self.assertIn("tap Escape → dismiss", source)

    def test_menu_uninstall_releases_the_default_first_and_tells_the_person(
        self,
    ) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        # Handing the default browser back can wait on macOS's own prompt, so it
        # is submitted to the IO thread, and it runs before the agent is torn
        # down so its guidance can still be shown.
        action = source.split("def uninstallSpottyBunny_")[1].split("def _release")[0]
        self.assertIn(
            "self._io.submit(self._release_default_for_uninstall, "
            "self._default_released)",
            action,
        )
        self.assertNotIn("uninstall_agent(", action)
        released = source.split("def _default_released")[1].split("def _perform")[0]
        # Anything but the plain success is shown in an alert, then stage two.
        self.assertLess(
            released.index("_show_notice("), released.index("_perform_uninstall")
        )
        self.assertIn("DEFAULT_RESTORED_MESSAGE", released)
        # Stage two must not wait for the prompt a second time.
        perform = source.split("def _perform_uninstall")[1].split(
            "def _uninstall_ready"
        )[0]
        self.assertIn("link_release=lambda: None", perform)

    def test_menu_uninstall_stays_open_and_says_why_when_it_fails(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        perform = source.split("def _perform_uninstall")[1]
        perform = perform.split("def _uninstall_ready")[0]
        # A non-zero exit becomes an error, so the callback can see it.
        self.assertIn("raise RuntimeError", perform)
        ready = source.split("def _uninstall_ready")[1].split("def _upgrade_ready")[0]
        failed, ok = ready.split("quit_ns_app")[0], "quit_ns_app"
        # The failure branch reports and returns before the app can quit, so a
        # still-loaded KeepAlive agent does not restart it behind the error.
        self.assertIn("format_spotty_bunny_status(result)", failed)
        self.assertIn("return", failed)
        self.assertIn(ok, ready)

    def test_search_panel_has_no_title_bar_label(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn('setTitle_("spotty-bunny")', source)
        self.assertIn("showAbout:", source)
        self.assertIn("SpottyBunnyLogoButton", source)
        self.assertIn("def checkForUpdates_", source)
        self.assertIn("def installSpottyBunny_", source)
        self.assertIn("def quitSpottyBunny_", source)
        self.assertIn("def uninstallSpottyBunny_", source)
        self.assertIn("def upgradeSpottyBunny_", source)
        self.assertIn("menuNeedsUpdate_", source)
        self.assertIn("installed=is_agent_installed()", source)
        self.assertIn("outdated=self._outdated_badge()", source)
        self.assertIn("def _outdated_badge(self) -> bool:", source)
        self.assertIn("badge_should_show(", source)
        self.assertIn("server_skewed=self._server_skewed,", source)
        self.assertIn("def _check_update_and_skew(*, force: bool)", source)
        menu_source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_menu.py"
        ).read_text(encoding="utf-8")
        self.assertIn('CHECK_FOR_UPDATES_MENU_TITLE = "Check for Updates"', menu_source)
        self.assertIn('INSTALL_MENU_TITLE = "Install"', menu_source)
        self.assertIn('QUIT_MENU_TITLE = "Quit"', menu_source)
        self.assertIn('UNINSTALL_MENU_TITLE = "Uninstall"', menu_source)
        self.assertIn('UPGRADE_MENU_TITLE = "Upgrade"', menu_source)
        self.assertNotIn("Install Spotty Bunny", menu_source)
        self.assertNotIn("Quit Spotty Bunny", menu_source)
        self.assertNotIn("Uninstall Spotty Bunny", menu_source)
        self.assertNotIn("Upgrade Spotty Bunny", menu_source)
        self.assertIn("checkForUpdates:", menu_source)
        self.assertIn("installSpottyBunny:", menu_source)
        self.assertIn("quitSpottyBunny:", menu_source)
        self.assertIn("uninstallSpottyBunny:", menu_source)
        self.assertIn("upgradeSpottyBunny:", menu_source)
        self.assertIn("setMenu_(menu)", source)
        self.assertIn("rightMouseDown_", source)
        self.assertIn('refresh_launch_agents="server"', source)
        self.assertIn("refresh_agent_plist", source)
        self.assertIn("if refresh_agent_plist() != 0", source)
        self.assertIn("bootout_loaded_agent", source)
        self.assertIn("self._about_panel.close()", source)

    def test_about_panel_build_info_prewarmed(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("self._io.submit(get_build_info", source)

    def test_about_panel_resign_does_not_dismiss_main_while_visible(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("if self._about_open:", source)
        self.assertIn("def hideAbout_", source)
        self.assertIn("self._about_panel.setDelegate_(self)", source)
        self.assertIn("self._about_open", source)

    def test_license_names_copyright_holder(self) -> None:
        root = Path(__file__).resolve().parents[1]
        license_text = (root / "LICENSE").read_text(encoding="utf-8")
        self.assertIn(
            "Copyright (c) 2026 Henrique Andrade (GitHub's thehcma)",
            license_text,
        )
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "Henrique Andrade"', pyproject)

    def test_resolve_configured_chord_skips_ioreg_for_pinned_choices(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        # Pinned control/option/command choices must resolve synchronously,
        # with no ioreg subprocess call — only "auto" probes hardware, and it
        # does so off the AppKit main thread via controller._io.submit.
        self.assertIn(
            'if choice != "auto":\n'
            "        _apply_resolved_chord"
            "(controller, choice, has_external_keyboard=False)\n"
            "        if on_resolved is not None:\n"
            "            on_resolved()\n"
            "        return",
            source,
        )
        self.assertIn("controller._io.submit(has_external_keyboard, apply)", source)

    def test_startup_banner_waits_for_resolved_chord(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        # The startup banner must not read controller.chord_keys immediately
        # after _resolve_configured_chord — for "auto" that call only
        # kicks off an async probe, so the chord is still the stale default
        # until on_resolved fires. Printing early would tell a laptop user
        # to hold Control when auto is about to resolve to Option.
        self.assertIn(
            "_resolve_configured_chord(\n"
            "        controller, "
            "on_resolved=partial(_print_hotkey_banner, controller)\n"
            "    )",
            source,
        )
        start = source.index("def run_spotty_bunny_app(")
        end = source.index("\ndef ", start + 1)
        run_spotty_bunny_app_body = source[start:end]
        self.assertNotIn(
            'print(\n        f"spotty-bunny: hold one '
            '{controller.chord_keys.name.capitalize()}, "',
            run_spotty_bunny_app_body,
        )
        self.assertIn(
            "_publish_startup_tap_health(",
            run_spotty_bunny_app_body,
        )

    def test_live_tap_callback_uses_resolved_chord_and_flag_masks(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        # The live event-tap callback must key off controller.chord_keys
        # (the resolved chord) rather than any hardcoded Control constant,
        # and _chord_modifier_flag_mask must map each chord name to its own
        # Quartz modifier flag — otherwise a non-Control chord would be
        # wired up but never actually fire at runtime.
        self.assertIn("chord_keys = controller.chord_keys", source)
        self.assertIn("hid_left = _control_key_down(chord_keys.left_keycode)", source)
        self.assertIn("hid_right = _control_key_down(chord_keys.right_keycode)", source)
        self.assertIn("flag_left = bool(flags & chord_keys.left_device_mask)", source)
        self.assertIn("flag_right = bool(flags & chord_keys.right_device_mask)", source)
        self.assertIn(
            "_CHORD_MODIFIER_FLAG_MASK: dict[str, int] = {\n"
            '    "control": kCGEventFlagMaskControl,\n'
            '    "option": kCGEventFlagMaskAlternate,\n'
            '    "command": kCGEventFlagMaskCommand,\n'
            "}",
            source,
        )
        self.assertIn(
            "control_flag=bool(flags & _chord_modifier_flag_mask(chord_keys))",
            source,
        )

    def test_check_event_tap_health_re_resolves_configured_chord(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        # Plugging/unplugging an external keyboard while spotty-bunny is
        # running (in "auto" mode) must be picked up without a restart --
        # _check_event_tap_health (the periodic tap-health timer) is the
        # only place that re-probes and re-applies the configured chord.
        start = source.index("def _check_event_tap_health(")
        end = source.index("\ndef ", start + 1)
        check_event_tap_health_body = source[start:end]
        self.assertIn(
            "_resolve_configured_chord(controller)", check_event_tap_health_body
        )


@macos_only(pyobjc_available(), "needs macOS with PyObjC")
class SpottyBunnyTapHealthCheckTests(SimpleTestCase):
    """_check_event_tap_health counts taps macOS keeps disabling (issue #553).

    CoreGraphics is patched out: the "rebuilt" tap always comes back enabled,
    and macOS disables it again before the next check.
    """

    def setUp(self) -> None:
        from app import spotty_bunny_app, spotty_bunny_tap_health

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.health_dir = Path(tmp.name)
        self.enabled = False
        self.exits: list[int] = []
        self.controller = MagicMock(tap=object())
        self.controller._awaiting_tap_event = False
        self.controller._last_chord_at = None
        self.controller._last_chord_persisted_at = 0.0
        self.controller._last_hid_active_at = None
        self.controller._last_secure_input_at = None
        self.controller._last_tap_event_at = None
        self.controller._last_tap_event_persisted_at = 0.0
        self.controller._last_tap_persist_attempt_at = 0.0
        self.controller._silent_tap_streak = 0
        self.controller._tap_started_at = time.time()
        self.real_hid_idle_seconds = spotty_bunny_app._hid_idle_seconds
        patchers = (
            patch.object(spotty_bunny_app, "CGEventTapEnable"),
            patch.object(
                spotty_bunny_app,
                "_event_tap_enabled",
                side_effect=lambda _tap: self.enabled,
            ),
            patch.object(
                spotty_bunny_app,
                "_exit_after_tap_failure",
                side_effect=self.exits.append,
            ),
            patch.object(spotty_bunny_app, "_install_event_tap", return_value=True),
            # Default: grants look fine so KeepAlive-exit tests stay
            # environment-independent (bunnify#686). Override per test when
            # exercising the grant-blocked path.
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=False
            ),
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0),
            patch.object(
                spotty_bunny_app, "secure_event_input_enabled", return_value=False
            ),
            patch.object(spotty_bunny_app, "_record_runtime_grant"),
            patch.object(spotty_bunny_app, "_resolve_configured_chord"),
            patch.object(spotty_bunny_app, "_teardown_event_tap"),
            patch.object(spotty_bunny_tap_health, "_health_cache", None),
            patch.object(spotty_bunny_tap_health, "_reinstall_failures_in_memory", 0),
            patch.object(
                spotty_bunny_tap_health, "data_dir", return_value=self.health_dir
            ),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_callback_rebuilds_do_not_spend_the_health_check_budget(self) -> None:
        from app import spotty_bunny_app

        tap_holder: dict[str, object] = {"tap": self.controller.tap}
        callback = spotty_bunny_app._create_event_tap_callback(
            self.controller, tap_holder=tap_holder
        )
        with (
            patch.object(spotty_bunny_app, "_install_event_tap", return_value=False),
            patch.object(spotty_bunny_app, "_run_on_main", side_effect=lambda f: f()),
        ):
            for _ in range(3):
                callback(
                    None, spotty_bunny_app.kCGEventTapDisabledByTimeout, None, None
                )
        self.assertEqual(self.exits, [])
        self.assertEqual(self._check(enabled=False).reinstall_failures, 1)

    def test_counts_each_failed_heal_and_exits_at_the_threshold(self) -> None:
        self.assertEqual(self._check(enabled=False).reinstall_failures, 1)
        self.assertEqual(self._check(enabled=False).reinstall_failures, 2)
        self.assertEqual(self.exits, [])
        self.assertEqual(self._check(enabled=False).reinstall_failures, 3)
        self.assertEqual(self.exits, [3])

    def test_missing_tcc_grants_do_not_exit_for_keepalive(self) -> None:
        from app import spotty_bunny_app

        reinstall_kwargs: list[dict[str, object]] = []
        with (
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=True
            ),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstall_kwargs.append(kwargs),
            ),
        ):
            self.assertEqual(self._check(enabled=False).reinstall_failures, 1)
            self.assertEqual(self._check(enabled=False).reinstall_failures, 2)
            self.assertEqual(self._check(enabled=False).reinstall_failures, 3)
        self.assertEqual(self.exits, [])
        # Still try rebuilds in case TCC took effect without a process restart.
        self.assertEqual(len(reinstall_kwargs), 3)
        self.assertTrue(
            all(not kw.get("count_failure", True) for kw in reinstall_kwargs)
        )

    def test_grant_block_on_exit_recheck_still_rebuilds(self) -> None:
        """Threshold recheck that blocks KeepAlive must not skip the rebuild."""
        from app import spotty_bunny_app

        reinstall_kwargs: list[dict[str, object]] = []
        self.assertEqual(self._check(enabled=False).reinstall_failures, 1)
        self.assertEqual(self._check(enabled=False).reinstall_failures, 2)
        with (
            patch.object(
                spotty_bunny_app, "_exit_after_tap_failure", return_value=True
            ),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstall_kwargs.append(kwargs),
            ),
        ):
            self.assertEqual(self._check(enabled=False).reinstall_failures, 3)
        self.assertEqual(reinstall_kwargs, [{"count_failure": False}])
        self.assertEqual(self.exits, [])

    def test_missing_tap_retries_reinstall_without_exit_budget(self) -> None:
        from app import spotty_bunny_app

        self.controller.tap = None
        reinstall_kwargs: list[dict[str, object]] = []
        with (
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=True
            ),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstall_kwargs.append(kwargs),
            ),
        ):
            spotty_bunny_app._check_event_tap_health(self.controller)
        self.assertEqual(reinstall_kwargs, [{"count_failure": False}])
        self.assertEqual(self.exits, [])

    def test_rebuilt_tap_reports_ok_but_keeps_the_count(self) -> None:
        health = self._check(enabled=False)
        self.assertEqual(health.tap, "ok")
        self.assertEqual(health.reinstall_failures, 1)

    def test_resets_only_after_a_tap_stays_enabled_for_a_full_check(self) -> None:
        self._check(enabled=False)
        self._check(enabled=False)
        self.assertEqual(self._check(enabled=True).reinstall_failures, 0)
        self.assertEqual(self._check(enabled=False).reinstall_failures, 1)
        self.assertEqual(self.exits, [])

    def test_a_tap_event_does_not_clear_the_disabled_heal_budget(self) -> None:
        from app import spotty_bunny_app

        self.assertEqual(self._check(enabled=False).reinstall_failures, 1)
        spotty_bunny_app._record_tap_activity(self.controller, chord=False)
        self.assertEqual(self._check(enabled=False).reinstall_failures, 2)
        spotty_bunny_app._record_tap_activity(self.controller, chord=False)
        self.assertEqual(self._check(enabled=False).reinstall_failures, 3)
        self.assertEqual(self.exits, [3])

    def test_silent_enabled_tap_is_reinstalled_while_the_keyboard_is_in_use(
        self,
    ) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            first = self._check(enabled=True)
            health = self._check(enabled=True)
        self.assertEqual(first.reinstall_failures, 0)
        self.assertEqual(first.tap, "ok")
        self.assertEqual(health.reinstall_failures, 1)
        self.assertEqual(health.tap, "silent")
        self.assertEqual(
            reinstalls, [{"count_failure": False, "success_tap": "silent"}]
        )

    def test_secure_input_does_not_heal_a_quiet_tap(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app, "secure_event_input_enabled", return_value=True
            ),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            health = self._check(enabled=True)
            health = self._check(enabled=True)
            self.controller._silent_tap_streak = 1
            health = self._check(enabled=True)
        self.assertEqual(reinstalls, [])
        self.assertEqual(self.controller._silent_tap_streak, 0)
        self.assertEqual(health.tap, "ok")
        self.assertEqual(health.reinstall_failures, 0)
        self.assertIsNotNone(health.secure_input_at)

    def test_one_silent_check_does_not_rebuild_the_tap(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            health = self._check(enabled=True)
        self.assertEqual(reinstalls, [])
        self.assertEqual(health.tap, "ok")
        self.assertEqual(health.reinstall_failures, 0)

    def test_secure_input_poll_records_the_observation(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        with patch.object(
            spotty_bunny_app, "secure_event_input_enabled", return_value=True
        ):
            spotty_bunny_app.SpottyBunnyController.pollSecureInput_(
                self.controller, None
            )
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertIsNotNone(health.secure_input_at)

    def test_secure_input_grace_does_not_heal_after_it_ends(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import write_spotty_bunny_health

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            secure_input_at=time.time() - 20,
            started_at=self.controller._tap_started_at,
            tap="ok",
        )
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            health = self._check(enabled=True)
            health = self._check(enabled=True)
        self.assertEqual(reinstalls, [])
        self.assertEqual(self.controller._silent_tap_streak, 0)
        self.assertEqual(health.tap, "ok")
        self.assertEqual(health.reinstall_failures, 0)

    def test_wake_reinstall_keeps_a_silent_tap_silent(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            reinstall_failures=1,
            tap="silent",
        )
        spotty_bunny_app.SpottyBunnyController.workspaceDidWake_(self.controller, None)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertEqual(health.tap, "silent")
        self.assertEqual(health.reinstall_failures, 1)

    def test_wake_rebuild_ignores_an_event_from_the_replaced_tap(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            awaiting_tap_event=True,
            health_dir=self.health_dir,
            records_events=True,
            reinstall_failures=1,
            tap="silent",
        )
        self.controller._awaiting_tap_event = True
        self.controller._last_tap_event_at = time.time()
        spotty_bunny_app.SpottyBunnyController.workspaceDidWake_(self.controller, None)
        self.assertIsNone(self.controller._last_tap_event_at)
        spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertEqual(health.tap, "silent")
        self.assertTrue(health.awaiting_tap_event)
        self.assertTrue(self.controller._awaiting_tap_event)

    def test_pending_chord_does_not_confirm_recovery_after_wake(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        earlier = time.time() - 120
        write_spotty_bunny_health(
            awaiting_tap_event=True,
            health_dir=self.health_dir,
            last_event_at=earlier,
            records_events=True,
            reinstall_failures=1,
            tap="silent",
        )
        self.controller._awaiting_tap_event = True
        self.controller._last_tap_event_at = time.time()
        self.controller._last_chord_at = time.time()
        self.controller._last_chord_persisted_at = 0.0
        spotty_bunny_app.SpottyBunnyController.workspaceDidWake_(self.controller, None)
        self.assertIsNone(self.controller._last_tap_event_at)
        spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertEqual(health.tap, "silent")
        self.assertTrue(health.awaiting_tap_event)
        self.assertTrue(self.controller._awaiting_tap_event)
        self.assertEqual(health.reinstall_failures, 1)
        self.assertAlmostEqual(health.last_event_at, earlier, places=3)
        self.assertIsNotNone(health.last_chord_at)

    def test_reenable_keeps_a_silent_tap_silent(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            reinstall_failures=1,
            tap="silent",
        )
        enabled_states = iter((False, True))
        with patch.object(
            spotty_bunny_app,
            "_event_tap_enabled",
            side_effect=lambda _tap: next(enabled_states),
        ):
            spotty_bunny_app._check_event_tap_health(self.controller)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertEqual(health.tap, "silent")
        self.assertEqual(health.reinstall_failures, 1)

    def test_failed_silent_rebuild_stays_silent_after_reenable(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(spotty_bunny_app, "_install_event_tap", return_value=False),
        ):
            self._check(enabled=True)
            failed = self._check(enabled=True)
        self.assertEqual(failed.tap, "disabled")
        self.assertEqual(failed.reinstall_failures, 1)
        self.assertTrue(self.controller._awaiting_tap_event)
        enabled_states = iter((False, True))
        with patch.object(
            spotty_bunny_app,
            "_event_tap_enabled",
            side_effect=lambda _tap: next(enabled_states),
        ):
            spotty_bunny_app._check_event_tap_health(self.controller)
        restored = read_spotty_bunny_health(health_dir=self.health_dir)
        assert restored is not None
        self.assertEqual(restored.tap, "silent")
        self.assertEqual(restored.reinstall_failures, 1)
        self.controller._last_hid_active_at = time.time() - 61
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0):
            idle = self._check(enabled=True)
        self.assertEqual(idle.tap, "silent")
        self.assertEqual(idle.reinstall_failures, 1)

    def test_failed_silent_rebuild_stays_silent_after_missing_tap_reinstall(
        self,
    ) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None

        def fail_install(_controller: object) -> bool:
            self.controller.tap = None
            raise SpottyBunnyEventTapError("no tap")

        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app, "_install_event_tap", side_effect=fail_install
            ),
        ):
            self._check(enabled=True)
            failed = self._check(enabled=True)
        self.assertEqual(failed.tap, "missing")
        self.assertEqual(failed.reinstall_failures, 1)
        self.assertTrue(self.controller._awaiting_tap_event)
        self.assertIsNone(self.controller.tap)

        def succeed_install(_controller: object) -> bool:
            self.controller.tap = object()
            return True

        with patch.object(
            spotty_bunny_app, "_install_event_tap", side_effect=succeed_install
        ):
            spotty_bunny_app._check_event_tap_health(self.controller)
        restored = read_spotty_bunny_health(health_dir=self.health_dir)
        assert restored is not None
        self.assertEqual(restored.tap, "silent")
        self.assertEqual(restored.reinstall_failures, 1)
        self.controller._last_hid_active_at = time.time() - 61
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0):
            idle = self._check(enabled=True)
        self.assertEqual(idle.tap, "silent")
        self.assertEqual(idle.reinstall_failures, 1)

    def test_mouse_only_activity_does_not_heal_a_quiet_tap(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        reinstalls: list[dict[str, object]] = []

        def idle_for(event_type: int) -> float:
            if event_type in {
                int(spotty_bunny_app.kCGEventFlagsChanged),
                int(spotty_bunny_app.kCGEventKeyDown),
                int(spotty_bunny_app.kCGEventKeyUp),
            }:
                return 120.0
            return 1.0

        with (
            patch.object(
                spotty_bunny_app,
                "CGEventSourceSecondsSinceLastEventType",
                side_effect=lambda _state, event_type: idle_for(int(event_type)),
            ),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            # Bypass the setUp HID patch so the real keyboard-only probe runs.
            with patch.object(
                spotty_bunny_app,
                "_hid_idle_seconds",
                side_effect=self.real_hid_idle_seconds,
            ):
                health = self._check(enabled=True)
                health = self._check(enabled=True)
        self.assertEqual(reinstalls, [])
        self.assertEqual(self.controller._silent_tap_streak, 0)
        self.assertEqual(health.tap, "ok")
        self.assertEqual(health.reinstall_failures, 0)

    def test_silent_heal_keeps_silent_until_an_event_arrives(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0):
            self._check(enabled=True)
            health = self._check(enabled=True)
        self.assertEqual(health.tap, "silent")
        self.assertEqual(health.reinstall_failures, 1)
        self.controller._last_hid_active_at = time.time() - 61
        idle = self._check(enabled=True)
        self.assertEqual(idle.tap, "silent")
        self.assertEqual(idle.reinstall_failures, 1)
        spotty_bunny_app._record_tap_activity(self.controller, chord=False)
        recovered = self._check(enabled=True)
        self.assertEqual(recovered.tap, "ok")
        self.assertEqual(recovered.reinstall_failures, 0)

    def test_repeated_silent_heals_exit_at_the_threshold(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0):
            self.assertEqual(self._check(enabled=True).reinstall_failures, 0)
            self.assertEqual(self._check(enabled=True).reinstall_failures, 1)
            self.assertEqual(self._check(enabled=True).reinstall_failures, 2)
            self.assertEqual(self.exits, [])
            self.assertEqual(self._check(enabled=True).reinstall_failures, 3)
        self.assertEqual(self.exits, [3])

    def test_record_tap_activity_throttles_health_writes(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        writes: list[float] = []
        real_write = spotty_bunny_app.try_write_spotty_bunny_health

        def counting_write(**kwargs):
            snapshot = real_write(**kwargs)
            if snapshot is not None:
                writes.append(snapshot.updated_at)
            return snapshot

        with patch.object(
            spotty_bunny_app,
            "try_write_spotty_bunny_health",
            side_effect=counting_write,
        ):
            spotty_bunny_app._record_tap_activity(self.controller, chord=False)
            first = read_spotty_bunny_health(health_dir=self.health_dir)
            spotty_bunny_app._record_tap_activity(self.controller, chord=False)
            second = read_spotty_bunny_health(health_dir=self.health_dir)
        assert first is not None and second is not None
        self.assertEqual(len(writes), 1)
        self.assertEqual(first.updated_at, second.updated_at)
        self.assertEqual(first.tap, "ok")

    def test_failed_recovery_write_retries_on_the_next_health_check(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0):
            self._check(enabled=True)
            silent = self._check(enabled=True)
        self.assertEqual(silent.tap, "silent")
        self.assertTrue(self.controller._awaiting_tap_event)
        with patch.object(
            spotty_bunny_app, "try_write_spotty_bunny_health", return_value=None
        ):
            spotty_bunny_app._record_tap_activity(self.controller, chord=False)
        still_silent = read_spotty_bunny_health(health_dir=self.health_dir)
        assert still_silent is not None
        self.assertEqual(still_silent.tap, "silent")
        self.assertTrue(self.controller._awaiting_tap_event)
        self.assertEqual(self.controller._last_tap_event_persisted_at, 0.0)
        recovered = self._check(enabled=True)
        self.assertEqual(recovered.tap, "ok")
        self.assertEqual(recovered.reinstall_failures, 0)
        self.assertFalse(self.controller._awaiting_tap_event)

    def test_recovery_retry_survives_a_later_unrelated_snapshot_write(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0):
            self._check(enabled=True)
            silent = self._check(enabled=True)
        self.assertEqual(silent.tap, "silent")
        with patch.object(
            spotty_bunny_app, "try_write_spotty_bunny_health", return_value=None
        ):
            spotty_bunny_app._record_tap_activity(self.controller, chord=False)
        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            secure_input_at=time.time(),
            tap="silent",
        )
        recovered = self._check(enabled=True)
        self.assertEqual(recovered.tap, "ok")
        self.assertFalse(self.controller._awaiting_tap_event)
        snapshot = read_spotty_bunny_health(health_dir=self.health_dir)
        assert snapshot is not None
        self.assertEqual(snapshot.tap, "ok")

    def test_failed_health_writes_are_throttled_between_attempts(self) -> None:
        from app import spotty_bunny_app

        attempts: list[int] = []

        def fail_write(**_kwargs):
            attempts.append(1)
            return None

        spotty_bunny_app._note_tap_event(self.controller)
        with patch.object(
            spotty_bunny_app, "try_write_spotty_bunny_health", side_effect=fail_write
        ):
            spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
            spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.controller._last_tap_event_persisted_at, 0.0)

    def test_secure_input_grace_survives_a_failed_snapshot_write(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import write_spotty_bunny_health

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            started_at=self.controller._tap_started_at,
            tap="ok",
        )
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(
                spotty_bunny_app, "secure_event_input_enabled", return_value=True
            ),
            patch.object(
                spotty_bunny_app, "try_write_spotty_bunny_health", return_value=None
            ),
        ):
            spotty_bunny_app._note_secure_input(self.controller)
        self.assertIsNotNone(self.controller._last_secure_input_at)
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            health = self._check(enabled=True)
            health = self._check(enabled=True)
        self.assertEqual(reinstalls, [])
        self.assertEqual(self.controller._silent_tap_streak, 0)
        self.assertEqual(health.tap, "ok")

    def test_chord_callback_records_activity_without_writing_health(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            tap="ok",
        )
        before = read_spotty_bunny_health(health_dir=self.health_dir)
        assert before is not None
        toggles: list[int] = []
        self.controller.toggle.side_effect = lambda: toggles.append(1)
        self.controller.chord_keys = spotty_bunny_app.CONTROL_CHORD_KEYS
        tap_holder: dict[str, object] = {"tap": self.controller.tap}
        callback = spotty_bunny_app._create_event_tap_callback(
            self.controller, tap_holder=tap_holder
        )
        event = MagicMock()
        with (
            patch.object(
                spotty_bunny_app, "CGEventGetIntegerValueField", return_value=59
            ),
            patch.object(spotty_bunny_app, "CGEventGetFlags", return_value=0),
            patch.object(spotty_bunny_app, "_control_key_down", return_value=True),
            patch.object(spotty_bunny_app, "apply_control_event", return_value=True),
            patch.object(spotty_bunny_app, "_run_on_main", side_effect=lambda f: f()),
        ):
            callback(None, spotty_bunny_app.kCGEventFlagsChanged, event, None)
        after = read_spotty_bunny_health(health_dir=self.health_dir)
        assert after is not None
        self.assertEqual(toggles, [1])
        self.assertIsNotNone(self.controller._last_chord_at)
        self.assertEqual(after.updated_at, before.updated_at)
        self.assertIsNone(after.last_chord_at)
        spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        persisted = read_spotty_bunny_health(health_dir=self.health_dir)
        assert persisted is not None
        self.assertAlmostEqual(
            persisted.last_chord_at, self.controller._last_chord_at, places=3
        )

    def test_tap_activity_timer_runs_in_common_run_loop_modes(self) -> None:
        from app import spotty_bunny_app

        timer = MagicMock()
        run_loop = MagicMock()
        nstimer = MagicMock()
        nstimer.timerWithTimeInterval_target_selector_userInfo_repeats_.return_value = (
            timer
        )
        nsrunloop = MagicMock()
        nsrunloop.currentRunLoop.return_value = run_loop
        with (
            patch.object(spotty_bunny_app, "NSTimer", nstimer),
            patch.object(spotty_bunny_app, "NSRunLoop", nsrunloop),
        ):
            spotty_bunny_app._schedule_tap_activity_persists(self.controller)
        nstimer.timerWithTimeInterval_target_selector_userInfo_repeats_.assert_called_once_with(
            spotty_bunny_app.EVENT_PERSIST_INTERVAL_S,
            self.controller,
            "persistTapActivity:",
            None,
            True,
        )
        nstimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_.assert_not_called()
        run_loop.addTimer_forMode_.assert_called_once_with(
            timer, spotty_bunny_app.NSRunLoopCommonModes
        )
        self.assertIs(self.controller._tap_activity_timer, timer)

    def test_tap_callback_records_activity_without_writing_health(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            tap="ok",
        )
        before = read_spotty_bunny_health(health_dir=self.health_dir)
        assert before is not None
        spotty_bunny_app._note_tap_event(self.controller)
        after = read_spotty_bunny_health(health_dir=self.health_dir)
        assert after is not None
        self.assertIsNotNone(self.controller._last_tap_event_at)
        self.assertEqual(after.updated_at, before.updated_at)
        spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        persisted = read_spotty_bunny_health(health_dir=self.health_dir)
        assert persisted is not None
        self.assertIsNotNone(persisted.last_event_at)

    def test_persist_keeps_a_failed_tap_after_an_earlier_event(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        spotty_bunny_app._note_tap_event(self.controller)
        write_spotty_bunny_health(
            health_dir=self.health_dir,
            records_events=True,
            reinstall_failures=1,
            tap="disabled",
        )
        self.controller._awaiting_tap_event = True
        spotty_bunny_app._persist_tap_activity(self.controller, chord=False)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertEqual(health.tap, "disabled")
        self.assertEqual(health.reinstall_failures, 1)
        self.assertTrue(self.controller._awaiting_tap_event)

    def test_silent_heal_ignores_the_event_from_before_the_rebuild(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = time.time() - 120
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0):
            self._check(enabled=True)
            silent = self._check(enabled=True)
        self.assertEqual(silent.tap, "silent")
        self.assertIsNone(self.controller._last_tap_event_at)
        self.controller._last_hid_active_at = time.time() - 61
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0):
            idle = self._check(enabled=True)
        self.assertEqual(idle.tap, "silent")
        self.assertTrue(self.controller._awaiting_tap_event)

    def test_idle_check_keeps_a_silent_tap_suspicion(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            self._check(enabled=True)
        self.assertEqual(self.controller._silent_tap_streak, 1)
        self.assertEqual(reinstalls, [])
        self.controller._last_hid_active_at = time.time() - 61
        with patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0):
            self._check(enabled=True)
        self.assertEqual(self.controller._silent_tap_streak, 1)
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            health = self._check(enabled=True)
        self.assertEqual(len(reinstalls), 1)
        self.assertEqual(health.tap, "silent")

    def test_failed_snapshot_write_still_exits_at_the_threshold(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        self.enabled = True
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=1.0),
            patch.object(
                spotty_bunny_app, "try_write_spotty_bunny_health", return_value=None
            ),
        ):
            for _ in range(4):
                spotty_bunny_app._check_event_tap_health(self.controller)
        self.assertEqual(self.exits, [3])

    def test_typing_earlier_in_the_check_interval_still_detects_silence(self) -> None:
        from app import spotty_bunny_app

        self.controller._tap_started_at = time.time() - 200
        self.controller._last_tap_event_at = None
        self.controller._last_hid_active_at = time.time() - 40
        reinstalls: list[dict[str, object]] = []
        with (
            patch.object(spotty_bunny_app, "_hid_idle_seconds", return_value=999.0),
            patch.object(
                spotty_bunny_app,
                "_reinstall_event_tap",
                side_effect=lambda *_a, **kwargs: reinstalls.append(kwargs),
            ),
        ):
            self._check(enabled=True)
            health = self._check(enabled=True)
        self.assertEqual(len(reinstalls), 1)
        self.assertEqual(health.tap, "silent")

    def test_startup_keeps_a_previous_silent_tap_silent(self) -> None:
        from app.spotty_bunny_app import _startup_tap_publication
        from app.spotty_bunny_tap_health import SpottyBunnyHealth

        prior = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=2,
            tap="silent",
            updated_at=1.0,
            records_events=True,
        )
        tap_state, awaiting = _startup_tap_publication(
            prior, tap_missing=False, tap_ok=True
        )
        self.assertEqual(tap_state, "silent")
        self.assertTrue(awaiting)
        fresh_state, fresh_awaiting = _startup_tap_publication(
            None, tap_missing=False, tap_ok=True
        )
        self.assertEqual(fresh_state, "ok")
        self.assertFalse(fresh_awaiting)
        failed = SpottyBunnyHealth(
            awaiting_tap_event=True,
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=2,
            tap="disabled",
            updated_at=1.0,
            records_events=True,
        )
        failed_state, failed_awaiting = _startup_tap_publication(
            failed, tap_missing=False, tap_ok=True
        )
        self.assertEqual(failed_state, "silent")
        self.assertTrue(failed_awaiting)
        disabled_state, disabled_awaiting = _startup_tap_publication(
            prior, tap_missing=False, tap_ok=False
        )
        self.assertEqual(disabled_state, "disabled")
        self.assertTrue(disabled_awaiting)
        missing_state, missing_awaiting = _startup_tap_publication(
            prior, tap_missing=True, tap_ok=False
        )
        self.assertEqual(missing_state, "missing")
        self.assertTrue(missing_awaiting)

    def test_startup_health_write_clears_the_previous_process_event(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import (
            TAP_STATE_OK,
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        write_spotty_bunny_health(
            health_dir=self.health_dir,
            last_event_at=time.time() - 30,
            records_events=True,
            started_at=time.time() - 400,
            tap=TAP_STATE_OK,
        )
        self.controller._last_tap_event_at = time.time()
        spotty_bunny_app._publish_startup_tap_health(
            self.controller, awaiting=False, tap_state=TAP_STATE_OK
        )
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        self.assertTrue(health.records_events)
        self.assertIsNone(health.last_event_at)
        self.assertAlmostEqual(
            health.started_at, self.controller._tap_started_at, places=3
        )
        self.assertIsNone(self.controller._last_tap_event_at)
        self.assertEqual(self.controller._last_tap_event_persisted_at, 0.0)

    def _check(self, *, enabled: bool) -> SpottyBunnyHealth:
        from app import spotty_bunny_app
        from app.spotty_bunny_tap_health import read_spotty_bunny_health

        self.enabled = enabled
        spotty_bunny_app._check_event_tap_health(self.controller)
        health = read_spotty_bunny_health(health_dir=self.health_dir)
        assert health is not None
        return health


@macos_only(pyobjc_available(), "needs macOS with PyObjC")
class SpottyBunnyGrantBlockedTapTests(SimpleTestCase):
    """``_note_grant_blocked_tap`` KeepAlive guard (bunnify#686)."""

    def test_logs_doctor_steps_once_then_quiet_or_still_disabled(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import GrantDiagnosis

        diagnosis = GrantDiagnosis(
            healthy=False,
            lines=("re-authorize Python.app",),
            state="interpreter_moved",
        )
        spotty_bunny_app._grant_keepalive_blocked_logged = False
        with (
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=True),
            patch.object(
                spotty_bunny_app, "_diagnose_own_tcc_grant", return_value=diagnosis
            ),
            patch.object(spotty_bunny_app.logger, "error") as error_log,
        ):
            self.assertTrue(spotty_bunny_app._note_grant_blocked_tap(failures=2))
            first_count = error_log.call_count
            self.assertGreaterEqual(first_count, 1)
            self.assertTrue(
                spotty_bunny_app._note_grant_blocked_tap(failures=3, quiet=True)
            )
            self.assertEqual(error_log.call_count, first_count)
            self.assertTrue(
                spotty_bunny_app._note_grant_blocked_tap(failures=4, quiet=False)
            )
            self.assertEqual(error_log.call_count, first_count + 1)
        joined = " ".join(
            " ".join(str(arg) for arg in call.args) for call in error_log.call_args_list
        )
        self.assertIn("interpreter_moved", joined)
        self.assertIn("bunnify doctor", joined)
        spotty_bunny_app._grant_keepalive_blocked_logged = False

    def test_healthy_grants_do_not_block_keepalive(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import GrantDiagnosis

        diagnosis = GrantDiagnosis(healthy=True, lines=("ok",), state="ok")
        spotty_bunny_app._grant_keepalive_blocked_logged = False
        with (
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=True),
            patch.object(
                spotty_bunny_app, "_diagnose_own_tcc_grant", return_value=diagnosis
            ),
        ):
            self.assertFalse(spotty_bunny_app._note_grant_blocked_tap(failures=3))

    def test_note_grant_blocked_tap_false_when_not_launchd(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import GrantDiagnosis

        diagnosis = GrantDiagnosis(
            healthy=False,
            lines=("re-authorize Python.app",),
            state="interpreter_moved",
        )
        spotty_bunny_app._grant_keepalive_blocked_logged = False
        with (
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=False),
            patch.object(
                spotty_bunny_app, "_diagnose_own_tcc_grant", return_value=diagnosis
            ) as diagnose,
            patch.object(spotty_bunny_app.logger, "error") as error_log,
        ):
            self.assertFalse(spotty_bunny_app._note_grant_blocked_tap(failures=3))
        diagnose.assert_called_once()
        joined = " ".join(
            " ".join(str(arg) for arg in call.args) for call in error_log.call_args_list
        )
        self.assertIn("interpreter_moved", joined)
        self.assertIn("bunnify doctor", joined)
        self.assertNotIn("KeepAlive", joined)
        spotty_bunny_app._grant_keepalive_blocked_logged = False

    def test_foreground_health_check_exits_when_grants_would_block(self) -> None:
        """Foreground recovery still exits; grant stay-up is launchd-only."""
        from app import spotty_bunny_app, spotty_bunny_tap_health
        from app.spotty_bunny_grant import GrantDiagnosis

        diagnosis = GrantDiagnosis(
            healthy=False,
            lines=("re-authorize",),
            state="interpreter_moved",
        )
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        health_dir = Path(tmp.name)
        controller = MagicMock(tap=object())
        controller._awaiting_tap_event = False
        controller._last_chord_at = None
        controller._last_chord_persisted_at = 0.0
        controller._last_hid_active_at = None
        controller._last_secure_input_at = None
        controller._last_tap_event_at = None
        controller._last_tap_event_persisted_at = 0.0
        controller._last_tap_persist_attempt_at = 0.0
        controller._silent_tap_streak = 0
        controller._tap_started_at = time.time()
        exits: list[int] = []
        spotty_bunny_app._grant_keepalive_blocked_logged = False
        with (
            patch.object(spotty_bunny_app, "CGEventTapEnable"),
            patch.object(spotty_bunny_app, "_event_tap_enabled", return_value=False),
            patch.object(
                spotty_bunny_app, "_exit_after_tap_failure", side_effect=exits.append
            ),
            patch.object(spotty_bunny_app, "_install_event_tap", return_value=True),
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=False),
            patch.object(
                spotty_bunny_app, "_diagnose_own_tcc_grant", return_value=diagnosis
            ),
            patch.object(spotty_bunny_app, "_record_runtime_grant"),
            patch.object(spotty_bunny_app, "_resolve_configured_chord"),
            patch.object(spotty_bunny_app, "_teardown_event_tap"),
            patch.object(spotty_bunny_app, "_reinstall_event_tap"),
            patch.object(spotty_bunny_tap_health, "_health_cache", None),
            patch.object(spotty_bunny_tap_health, "_reinstall_failures_in_memory", 0),
            patch.object(spotty_bunny_tap_health, "data_dir", return_value=health_dir),
        ):
            for _ in range(3):
                spotty_bunny_app._check_event_tap_health(controller)
        self.assertEqual(exits, [3])
        spotty_bunny_app._grant_keepalive_blocked_logged = False

    def test_exit_after_tap_failure_returns_true_when_grants_block(self) -> None:
        from app import spotty_bunny_app

        with (
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=True
            ) as note,
            patch.object(spotty_bunny_app.os, "_exit") as exit_fn,
        ):
            self.assertTrue(spotty_bunny_app._exit_after_tap_failure(3))
        note.assert_called_once_with(failures=3)
        exit_fn.assert_not_called()

    def test_exit_after_tap_failure_exits_when_grants_allow(self) -> None:
        from app import spotty_bunny_app

        with (
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=False
            ),
            patch.object(
                spotty_bunny_app.os, "_exit", side_effect=SystemExit(1)
            ) as exit_fn,
            self.assertRaises(SystemExit),
        ):
            spotty_bunny_app._exit_after_tap_failure(3)
        exit_fn.assert_called_once_with(1)

    def test_diagnose_own_tcc_grant_uses_described_interpreter(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import InterpreterIdentity

        current = InterpreterIdentity(
            path="/opt/py/bin/python", sha256="a" * 64, version="Python 3.14"
        )
        spotty_bunny_app._described_running_interpreter.cache_clear()
        with (
            patch.object(
                spotty_bunny_app,
                "interpreter_for_running_overlay",
                return_value=Path("/opt/py/bin/python"),
            ),
            patch.object(
                spotty_bunny_app, "describe_interpreter", return_value=current
            ) as describe,
            patch.object(spotty_bunny_app, "AXIsProcessTrusted", return_value=True),
            patch.object(
                spotty_bunny_app, "CGPreflightListenEventAccess", return_value=True
            ),
            patch.object(spotty_bunny_app, "read_recorded_grant", return_value=current),
        ):
            result = spotty_bunny_app._diagnose_own_tcc_grant()
            # Second call must reuse the cached identity (no re-hash / --version).
            again = spotty_bunny_app._diagnose_own_tcc_grant()
        self.assertTrue(result.healthy)
        self.assertEqual(result.state, "ok")
        self.assertEqual(again.state, "ok")
        describe.assert_called_once()
        spotty_bunny_app._described_running_interpreter.cache_clear()

    def test_diagnose_own_tcc_grant_fallback_resolves_sys_executable(self) -> None:
        """Unresolved sys.executable must not look like interpreter_moved."""
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import InterpreterIdentity

        spotty_bunny_app._described_running_interpreter.cache_clear()
        with TemporaryDirectory() as tmp:
            real = Path(tmp) / "Cellar" / "python" / "bin" / "python"
            link_dir = Path(tmp) / "opt" / "bin"
            real.parent.mkdir(parents=True)
            link_dir.mkdir(parents=True)
            real.write_bytes(b"python-binary")
            link = link_dir / "python"
            link.symlink_to(real)
            recorded = InterpreterIdentity(
                path=str(real.resolve()), sha256=None, version=None
            )
            with (
                patch.object(
                    spotty_bunny_app,
                    "interpreter_for_running_overlay",
                    side_effect=OSError("binary gone"),
                ),
                patch.object(
                    spotty_bunny_app, "AXIsProcessTrusted", return_value=False
                ),
                patch.object(
                    spotty_bunny_app,
                    "CGPreflightListenEventAccess",
                    return_value=False,
                ),
                patch.object(
                    spotty_bunny_app, "read_recorded_grant", return_value=recorded
                ),
                patch.object(spotty_bunny_app.sys, "executable", str(link)),
            ):
                result = spotty_bunny_app._diagnose_own_tcc_grant()
        # Same resolved path as the grant record → revoked, not moved.
        self.assertEqual(result.state, "revoked")

    def test_diagnose_own_tcc_grant_fallback_on_value_error(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_grant import InterpreterIdentity

        spotty_bunny_app._described_running_interpreter.cache_clear()
        with TemporaryDirectory() as tmp:
            real = Path(tmp) / "python"
            real.write_bytes(b"x")
            recorded = InterpreterIdentity(
                path=str(real.resolve()), sha256=None, version=None
            )
            with (
                patch.object(
                    spotty_bunny_app,
                    "interpreter_for_running_overlay",
                    side_effect=ValueError("unreadable"),
                ),
                patch.object(
                    spotty_bunny_app, "AXIsProcessTrusted", return_value=False
                ),
                patch.object(
                    spotty_bunny_app,
                    "CGPreflightListenEventAccess",
                    return_value=False,
                ),
                patch.object(
                    spotty_bunny_app, "read_recorded_grant", return_value=recorded
                ),
                patch.object(spotty_bunny_app.sys, "executable", str(real)),
            ):
                result = spotty_bunny_app._diagnose_own_tcc_grant()
        self.assertEqual(result.state, "revoked")

    def test_startup_event_tap_stays_up_under_launchd_when_grants_block(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_cli import SpottyBunnyEventTapError

        controller = MagicMock(tap=object())
        with (
            patch.object(
                spotty_bunny_app,
                "_install_event_tap",
                side_effect=SpottyBunnyEventTapError("no tap"),
            ),
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=True),
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=True
            ),
        ):
            self.assertFalse(spotty_bunny_app._startup_event_tap(controller))
        self.assertIsNone(controller.tap)

    def test_startup_event_tap_reraises_in_foreground_even_when_grants_block(
        self,
    ) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_cli import SpottyBunnyEventTapError

        controller = MagicMock(tap=object())
        with (
            patch.object(
                spotty_bunny_app,
                "_install_event_tap",
                side_effect=SpottyBunnyEventTapError("no tap"),
            ),
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=False),
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=True
            ),
            self.assertRaises(SpottyBunnyEventTapError),
        ):
            spotty_bunny_app._startup_event_tap(controller)
        self.assertIsNone(controller.tap)

    def test_startup_event_tap_reraises_when_grants_look_fine(self) -> None:
        from app import spotty_bunny_app
        from app.spotty_bunny_cli import SpottyBunnyEventTapError

        controller = MagicMock(tap=object())
        with (
            patch.object(
                spotty_bunny_app,
                "_install_event_tap",
                side_effect=SpottyBunnyEventTapError("no tap"),
            ),
            patch.object(spotty_bunny_app, "_started_by_launchd", return_value=True),
            patch.object(
                spotty_bunny_app, "_note_grant_blocked_tap", return_value=False
            ),
            self.assertRaises(SpottyBunnyEventTapError),
        ):
            spotty_bunny_app._startup_event_tap(controller)
        self.assertIsNone(controller.tap)


class SpottyBunnyWin32ProcessTests(SimpleTestCase):
    """_win32_process_alive/_win32_terminate_pid/_process_exists (issue #431/#426).

    ctypes.WinDLL only exists on real Windows, so a fake stands in here --
    same recipe as test_spotty_bunny_hook_win32.py's install_chord_hook
    tests.
    """

    def _fake_kernel32(self) -> MagicMock:
        kernel32 = MagicMock()
        kernel32.CloseHandle = MagicMock(return_value=True)
        return kernel32

    def test_process_alive_false_when_open_process_fails_not_access_denied(
        self,
    ) -> None:
        from app.spotty_bunny_launch import _win32_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        with (
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch("ctypes.get_last_error", return_value=87, create=True),
        ):
            self.assertFalse(_win32_process_alive(4242))

    def test_process_alive_true_when_open_process_denied(self) -> None:
        from app.spotty_bunny_launch import _win32_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        with (
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch("ctypes.get_last_error", return_value=5, create=True),
        ):
            self.assertTrue(_win32_process_alive(4242))

    def test_process_alive_true_when_exit_code_still_active(self) -> None:
        from app.spotty_bunny_launch import _win32_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 259  # STILL_ACTIVE
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertTrue(_win32_process_alive(4242))
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_process_alive_false_when_exit_code_not_still_active(self) -> None:
        from app.spotty_bunny_launch import _win32_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 0
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertFalse(_win32_process_alive(4242))

    def test_terminate_pid_returns_false_and_does_not_call_terminate_when_denied(
        self,
    ) -> None:
        from app.spotty_bunny_launch import _win32_terminate_pid

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        kernel32.TerminateProcess = MagicMock()
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertFalse(_win32_terminate_pid(4242))
        kernel32.TerminateProcess.assert_not_called()

    def test_terminate_pid_calls_terminate_process_and_returns_true(self) -> None:
        from app.spotty_bunny_launch import _win32_terminate_pid

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        kernel32.TerminateProcess = MagicMock(return_value=True)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertTrue(_win32_terminate_pid(4242))
        kernel32.TerminateProcess.assert_called_once_with(99, 1)
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_process_exists_on_windows_never_calls_os_kill(self) -> None:
        """Pins the regression this PR fixes: os.kill(pid, 0) on Windows
        calls TerminateProcess(handle, 0), not a harmless probe."""
        from app.spotty_bunny_launch import _process_exists

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 259
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch("os.kill") as os_kill,
        ):
            self.assertTrue(_process_exists(4242))
        os_kill.assert_not_called()

    def test_terminate_pid_skips_wait_when_termination_not_issued(self) -> None:
        """A denied TerminateProcess must not stall for the full timeout."""
        from app.spotty_bunny_launch import _terminate_pid

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch("app.spotty_bunny_launch._wait_for_exit") as wait_for_exit,
        ):
            _terminate_pid(4242)
        wait_for_exit.assert_not_called()

    def test_start_time_none_when_open_process_fails(self) -> None:
        from app.spotty_bunny_launch import _win32_process_start_time

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertIsNone(_win32_process_start_time(4242))

    def test_start_time_none_when_the_times_cannot_be_read(self) -> None:
        from app.spotty_bunny_launch import _win32_process_start_time

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        kernel32.GetProcessTimes = MagicMock(return_value=False)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertIsNone(_win32_process_start_time(4242))
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_start_time_is_the_creation_time_as_unix_seconds(self) -> None:
        from app.spotty_bunny_launch import _win32_process_start_time

        # 2026-09-20 22:00:00 UTC as a FILETIME (100 ns ticks since 1601).
        unix = 1_789_941_600
        ticks = unix * 10_000_000 + 116_444_736_000_000_000
        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _times(_handle: int, created: object, *_others: object) -> bool:
            created._obj.dwLowDateTime = ticks & 0xFFFFFFFF
            created._obj.dwHighDateTime = ticks >> 32
            return True

        kernel32.GetProcessTimes = MagicMock(side_effect=_times)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertEqual(_win32_process_start_time(4242), unix)
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_a_real_process_start_time_is_recent_for_a_fresh_child(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows only")
        import time

        from app.spotty_bunny_launch import _win32_process_start_time

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            started = _win32_process_start_time(child.pid)
            self.assertIsNotNone(started)
            assert started is not None
            self.assertLess(abs(time.time() - started), 10)
            own = _win32_process_start_time(os.getpid())
            assert own is not None
            self.assertLess(own, started)
        finally:
            child.kill()
            child.wait()

    def test_image_name_none_when_open_process_fails(self) -> None:
        from app.spotty_bunny_launch import _win32_process_image_name

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertIsNone(_win32_process_image_name(4242))

    def test_image_name_none_when_query_fails(self) -> None:
        from app.spotty_bunny_launch import _win32_process_image_name

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        kernel32.QueryFullProcessImageNameW = MagicMock(return_value=False)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertIsNone(_win32_process_image_name(4242))
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_image_name_returns_path_on_success(self) -> None:
        from app.spotty_bunny_launch import _win32_process_image_name

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _query(_handle: int, _flags: int, buf: object, _size: object) -> bool:
            buf.value = "C:\\Users\\a\\.local\\bin\\spotty-bunny.exe"
            return True

        kernel32.QueryFullProcessImageNameW = MagicMock(side_effect=_query)
        with patch("ctypes.WinDLL", return_value=kernel32, create=True):
            self.assertEqual(
                _win32_process_image_name(4242),
                "C:\\Users\\a\\.local\\bin\\spotty-bunny.exe",
            )

    def test_process_alive_false_on_windows_when_image_name_unavailable(self) -> None:
        """Denied/gone can't be confirmed as *our* overlay -- default to False."""
        from app.spotty_bunny_launch import _spotty_bunny_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 259
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch(
                "app.spotty_bunny_launch._win32_process_image_name",
                return_value=None,
            ),
        ):
            self.assertFalse(_spotty_bunny_process_alive(4242))

    def test_process_alive_true_on_windows_when_image_matches(self) -> None:
        from app.spotty_bunny_launch import _spotty_bunny_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 259
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch(
                "app.spotty_bunny_launch._win32_process_image_name",
                return_value="C:\\Users\\a\\.local\\bin\\spotty-bunny.exe",
            ),
        ):
            self.assertTrue(_spotty_bunny_process_alive(4242))

    def test_process_alive_false_on_windows_for_a_foreign_process(self) -> None:
        """A reused/stale pid now pointing at an unrelated process (e.g.
        notepad.exe) must not be mistaken for our overlay."""
        from app.spotty_bunny_launch import _spotty_bunny_process_alive

        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)

        def _get_exit_code(_handle: int, out_ptr: object) -> bool:
            out_ptr._obj.value = 259
            return True

        kernel32.GetExitCodeProcess = MagicMock(side_effect=_get_exit_code)
        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("ctypes.WinDLL", return_value=kernel32, create=True),
            patch(
                "app.spotty_bunny_launch._win32_process_image_name",
                return_value="C:\\Windows\\System32\\notepad.exe",
            ),
        ):
            self.assertFalse(_spotty_bunny_process_alive(4242))

    def _alive_on_windows(self, *, command: str | None, image: str | None) -> bool:
        """_spotty_bunny_process_alive for a live pid with the given identity."""
        from app.spotty_bunny_launch import _spotty_bunny_process_alive

        with (
            patch("app.spotty_bunny_launch.sys.platform", "win32"),
            patch("app.spotty_bunny_launch._process_exists", return_value=True),
            patch(
                "app.spotty_bunny_launch._win32_process_command_line",
                return_value=command,
            ),
            patch(
                "app.spotty_bunny_launch._win32_process_image_name",
                return_value=image,
            ),
        ):
            return _spotty_bunny_process_alive(4242)

    def test_process_alive_true_for_python_child_of_the_launcher(self) -> None:
        """#494: the overlay records its own pid, whose image is python.exe;
        only the command line still names spotty-bunny.exe."""
        self.assertTrue(
            self._alive_on_windows(
                command=(
                    '"C:\\pipx\\venvs\\bunnify\\Scripts\\python.exe"  '
                    '"C:\\Users\\a\\.local\\bin\\spotty-bunny.exe" '
                ),
                image="C:\\pipx\\venvs\\bunnify\\Scripts\\python.exe",
            )
        )

    def test_process_alive_true_for_a_module_launch(self) -> None:
        self.assertTrue(
            self._alive_on_windows(
                command='"C:\\Python\\python.exe" -m app.spotty_bunny_cli',
                image="C:\\Python\\python.exe",
            )
        )

    def test_process_alive_false_for_python_running_something_else(self) -> None:
        self.assertFalse(
            self._alive_on_windows(
                command='"C:\\Python\\python.exe" C:\\scripts\\other.py',
                image="C:\\Python\\python.exe",
            )
        )

    def test_process_alive_trusts_the_command_line_over_the_image(self) -> None:
        """A command line that rules the process out is not overridden by an
        image path that happens to contain the name."""
        self.assertFalse(
            self._alive_on_windows(
                command="C:\\Windows\\notepad.exe notes.txt",
                image="C:\\spotty-bunny\\notepad.exe",
            )
        )

    def test_process_alive_falls_back_to_image_without_a_command_line(self) -> None:
        self.assertTrue(
            self._alive_on_windows(
                command=None,
                image="C:\\Users\\a\\.local\\bin\\spotty-bunny.exe",
            )
        )
        self.assertFalse(
            self._alive_on_windows(command=None, image="C:\\Windows\\notepad.exe")
        )

    def _fake_ntdll(self, text: str | None) -> MagicMock:
        """An ntdll whose NtQueryInformationProcess reports *text* as the
        command line (None: a zero-length result)."""
        import ctypes

        from app.spotty_bunny_launch import _UnicodeString

        wide = ctypes.create_unicode_buffer(text or "")
        header_size = ctypes.sizeof(_UnicodeString)
        total = header_size + ctypes.sizeof(wide)

        def _query(
            _handle: int,
            _info_class: int,
            buffer: object,
            length: int,
            needed: object,
        ) -> int:
            needed._obj.value = total if text is not None else 0
            if buffer is None:
                return -1073741820  # STATUS_INFO_LENGTH_MISMATCH
            header = _UnicodeString.from_buffer(buffer)
            header.Length = len(text or "") * 2
            header.MaximumLength = header.Length + 2
            header.Buffer = ctypes.addressof(wide)
            return 0

        ntdll = MagicMock()
        ntdll.NtQueryInformationProcess = MagicMock(side_effect=_query)
        return ntdll

    def _command_line_with(self, kernel32: MagicMock, ntdll: MagicMock) -> str | None:
        from app.spotty_bunny_launch import _win32_process_command_line

        def _windll(name: str, **_kwargs: object) -> MagicMock:
            return ntdll if name == "ntdll" else kernel32

        with patch("ctypes.WinDLL", side_effect=_windll, create=True):
            return _win32_process_command_line(4242)

    def test_command_line_none_when_open_process_fails(self) -> None:
        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=0)
        ntdll = self._fake_ntdll("x")
        self.assertIsNone(self._command_line_with(kernel32, ntdll))
        ntdll.NtQueryInformationProcess.assert_not_called()

    def test_command_line_none_when_no_size_reported(self) -> None:
        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        self.assertIsNone(self._command_line_with(kernel32, self._fake_ntdll(None)))
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_command_line_none_when_the_read_fails(self) -> None:
        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        ntdll = self._fake_ntdll("x")
        real = ntdll.NtQueryInformationProcess.side_effect

        def _fail_second(handle, info_class, buffer, length, needed):
            status = real(handle, info_class, buffer, length, needed)
            return status if buffer is None else -1073741823

        ntdll.NtQueryInformationProcess.side_effect = _fail_second
        self.assertIsNone(self._command_line_with(kernel32, ntdll))
        kernel32.CloseHandle.assert_called_once_with(99)

    def test_command_line_returns_the_text_and_closes_the_handle(self) -> None:
        kernel32 = self._fake_kernel32()
        kernel32.OpenProcess = MagicMock(return_value=99)
        command = '"C:\\py\\python.exe" "C:\\bin\\spotty-bunny.exe" '
        ntdll = self._fake_ntdll(command)
        self.assertEqual(self._command_line_with(kernel32, ntdll), command)
        kernel32.CloseHandle.assert_called_once_with(99)
        info_classes = {
            call.args[1] for call in ntdll.NtQueryInformationProcess.call_args_list
        }
        self.assertEqual(info_classes, {60})

    def test_real_command_line_of_a_live_process(self) -> None:
        """The real ntdll call, against a real child (Windows only)."""
        if sys.platform != "win32":
            self.skipTest("Windows only")
        from app.spotty_bunny_launch import (
            _spotty_bunny_process_alive,
            _win32_process_command_line,
        )

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)  # spotty-bunny"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            command = _win32_process_command_line(child.pid)
            self.assertIsNotNone(command)
            assert command is not None
            self.assertIn("time.sleep(30)", command)
            self.assertIn("spotty-bunny", command)
            # python.exe by image, spotty-bunny by command line (#494)
            self.assertTrue(_spotty_bunny_process_alive(child.pid))
        finally:
            child.kill()
            child.wait()
        self.assertIsNone(_win32_process_command_line(child.pid))
        self.assertFalse(_spotty_bunny_process_alive(child.pid))


class SpottyBunnyResolveTests(SimpleTestCase):
    def test_failure_does_not_append_history(self) -> None:
        from app.client import ClientError
        from app.spotty_bunny_resolve import resolve_query

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "repl_history"

            def append(line: str) -> None:
                append_history_line(line, path=path)

            def boom(*_args: object, **_kwargs: object) -> object:
                raise ClientError("unknown shortcut")

            with self.assertRaises(ClientError):
                resolve_query(
                    "nope",
                    base_url="http://127.0.0.1:9",
                    append_fn=append,
                    open_fn=lambda _url: None,
                    resolve_fn=boom,
                )
            self.assertEqual(load_history_lines(path=path), [])

    def test_lookup_does_not_open_or_append(self) -> None:
        from app.client import ResolvedShortcut
        from app.spotty_bunny_resolve import lookup_resolved_url

        seen: dict[str, object] = {}

        def resolve_fn(query: str, **kwargs: object) -> ResolvedShortcut:
            seen.update(kwargs)
            return ResolvedShortcut(
                url="https://github.com",
                kind="shortcut",
                key=query,
            )

        url = lookup_resolved_url(
            "  gh  ",
            base_url="http://127.0.0.1:8000",
            resolve_fn=resolve_fn,
        )
        self.assertEqual(url, "https://github.com")
        self.assertIs(seen.get("strict"), False)

    def test_lookup_google_fallback_for_unknown_shortcut(self) -> None:
        from app.client import ResolvedShortcut
        from app.spotty_bunny_resolve import lookup_resolved_url

        seen: dict[str, object] = {}

        def resolve_fn(query: str, **kwargs: object) -> ResolvedShortcut:
            seen.update(kwargs)
            return ResolvedShortcut(
                url=f"https://www.google.com/search?q={query}",
                kind="google_fallback",
                key=query.split()[0],
            )

        url = lookup_resolved_url(
            "asdfasdf",
            base_url="http://127.0.0.1:8000",
            resolve_fn=resolve_fn,
        )
        self.assertEqual(url, "https://www.google.com/search?q=asdfasdf")
        self.assertIs(seen.get("strict"), False)

    def test_open_failure_does_not_append_history(self) -> None:
        from app.client import ClientError, ResolvedShortcut
        from app.spotty_bunny_resolve import resolve_query

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "repl_history"

            def append(line: str) -> None:
                append_history_line(line, path=path)

            def boom_open(_url: str) -> None:
                raise ClientError("no browser")

            with self.assertRaises(ClientError):
                resolve_query(
                    "gh",
                    base_url="http://127.0.0.1:8000",
                    append_fn=append,
                    open_fn=boom_open,
                    resolve_fn=lambda query, **_kwargs: ResolvedShortcut(
                        url="https://github.com",
                        kind="shortcut",
                        key=query,
                    ),
                )
            self.assertEqual(load_history_lines(path=path), [])

    def test_resolve_still_current_requires_matching_seq(self) -> None:
        from app.spotty_bunny_resolve import resolve_still_current

        self.assertTrue(resolve_still_current(expected_seq=4, seq=4))
        self.assertFalse(resolve_still_current(expected_seq=4, seq=5))

    def test_success_appends_shared_history_and_opens(self) -> None:
        from app.client import ResolvedShortcut
        from app.spotty_bunny_resolve import resolve_query

        opened: list[str] = []
        seen: dict[str, object] = {}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "repl_history"

            def append(line: str) -> None:
                append_history_line(line, path=path)

            def resolve_fn(query: str, **kwargs: object) -> ResolvedShortcut:
                seen.update(kwargs)
                return ResolvedShortcut(
                    url="https://github.com",
                    kind="shortcut",
                    key=query,
                )

            url = resolve_query(
                "  gh  ",
                base_url="http://127.0.0.1:8000",
                append_fn=append,
                open_fn=opened.append,
                resolve_fn=resolve_fn,
            )
            self.assertEqual(url, "https://github.com")
            self.assertEqual(opened, ["https://github.com"])
            self.assertEqual(load_history_lines(path=path), ["gh"])
            self.assertIs(seen.get("strict"), False)


class SpottyBunnyStatusTests(SimpleTestCase):
    def test_connection_error_tells_user_to_start_server(self) -> None:
        from app.spotty_bunny_status import (
            SHORTCUTS_LOAD_FAILED,
            format_spotty_bunny_status,
        )

        line = format_spotty_bunny_status(
            "Cannot reach Bunnify server at 'http://127.0.0.1:8000/api/keys/': "
            "Connection refused. Is `./scripts/bunnify-server` running?"
        )
        self.assertEqual(line, SHORTCUTS_LOAD_FAILED)
        self.assertIn("`bunnify setup`", line)

    def test_empty_error_uses_shortcuts_load_copy(self) -> None:
        from app.spotty_bunny_status import (
            SHORTCUTS_LOAD_FAILED,
            format_spotty_bunny_status,
        )

        self.assertEqual(format_spotty_bunny_status(""), SHORTCUTS_LOAD_FAILED)

    def test_timeout_client_error_uses_timeout_copy(self) -> None:
        from app.client import ClientError
        from app.spotty_bunny_status import (
            TIMEOUT_CONTACTING_SERVER,
            format_spotty_bunny_status,
        )

        line = format_spotty_bunny_status(
            ClientError(
                "Timed out contacting Bunnify server at "
                "'http://127.0.0.1:8000/api/keys/'"
            )
        )
        self.assertEqual(line, TIMEOUT_CONTACTING_SERVER)

    def test_timeout_error_instance_uses_timeout_copy(self) -> None:
        from app.spotty_bunny_status import (
            TIMEOUT_CONTACTING_SERVER,
            format_spotty_bunny_status,
        )

        self.assertEqual(
            format_spotty_bunny_status(TimeoutError("timed out")),
            TIMEOUT_CONTACTING_SERVER,
        )

    def test_unknown_shortcut_suggests_tab(self) -> None:
        from app.spotty_bunny_status import (
            UNKNOWN_SHORTCUT_HINT,
            format_spotty_bunny_status,
        )

        self.assertEqual(
            format_spotty_bunny_status("Unknown shortcut"),
            UNKNOWN_SHORTCUT_HINT,
        )

    def test_canned_status_lines_cover_known_errors(self) -> None:
        from app.spotty_bunny_status import (
            SHORTCUTS_LOAD_FAILED,
            canned_spotty_bunny_status_lines,
        )

        lines = canned_spotty_bunny_status_lines()
        self.assertIn(SHORTCUTS_LOAD_FAILED, lines)
        self.assertGreaterEqual(len(lines), 3)

    def test_status_commands_use_courier_markup(self) -> None:
        from app.spotty_bunny_status import (
            SHORTCUTS_LOAD_FAILED,
            TIMEOUT_CONTACTING_SERVER,
            status_text_runs,
        )

        self.assertIn(
            ("bunnify setup", True),
            status_text_runs(SHORTCUTS_LOAD_FAILED),
        )
        self.assertIn(
            ("bunnify setup", True),
            status_text_runs(TIMEOUT_CONTACTING_SERVER),
        )
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn('STATUS_COMMAND_FONT = "Courier"', source)

    def test_status_wrap_prefers_punctuation(self) -> None:
        from app.spotty_bunny_status import (
            SHORTCUTS_LOAD_FAILED,
            status_punctuation_chunks,
            wrap_status_preferring_punctuation,
        )

        chunks = status_punctuation_chunks(SHORTCUTS_LOAD_FAILED)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0].endswith("—"))

        def fits(text: str) -> bool:
            return len(text) <= len(chunks[0])

        wrapped = wrap_status_preferring_punctuation(SHORTCUTS_LOAD_FAILED, fits=fits)
        self.assertTrue(wrapped.split("\n", 1)[0].endswith("—"))
        self.assertEqual(
            wrap_status_preferring_punctuation(
                SHORTCUTS_LOAD_FAILED, fits=lambda _text: True
            ),
            SHORTCUTS_LOAD_FAILED,
        )

    def test_status_layout_is_centered_and_sized_to_copy(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "app" / "spotty_bunny_app.py"
        ).read_text(encoding="utf-8")
        self.assertIn("STATUS_INSET", source)
        self.assertIn("STATUS_ERROR_RGB", source)
        self.assertNotIn("systemRedColor", source)
        self.assertIn("wrap_status_preferring_punctuation", source)
        self.assertIn("NSTextAlignmentCenter", source)
        self.assertIn("_CenteredWrappingFieldCell", source)
        self.assertIn("drawWithRect_options_", source)
        self.assertIn("hideAbout_", source)
        self.assertIn("str(self.status.stringValue())", source)
        self.assertIn("_status_text_height", source)
        self.assertIn("apply_spotty_chrome", source)
        self.assertIn("fill_rgb=PANEL_FILL_RGB", source)
        self.assertIn("frame_rgb=PANEL_FRAME_RGB", source)


class SpottyBunnyTapHealthTests(SimpleTestCase):
    def test_decide_tap_health_check(self) -> None:
        from app.spotty_bunny_tap_health import decide_tap_health_check

        self.assertEqual(
            decide_tap_health_check(tap_is_none=True, tap_enabled=False),
            "reinstall",
        )
        self.assertEqual(
            decide_tap_health_check(tap_is_none=False, tap_enabled=True),
            "ok",
        )
        self.assertEqual(
            decide_tap_health_check(tap_is_none=False, tap_enabled=False),
            "reenable",
        )

    def test_read_write_health_round_trip(self) -> None:
        from app.spotty_bunny_tap_health import (
            TAP_STATE_OK,
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        with TemporaryDirectory() as tmp:
            health_dir = Path(tmp)
            write_spotty_bunny_health(
                health_dir=health_dir,
                last_chord_at=1000.0,
                last_event_at=1000.5,
                records_events=True,
                reinstall_failures=0,
                secure_input_at=1000.8,
                started_at=999.0,
                tap=TAP_STATE_OK,
                time_fn=lambda: 1001.0,
            )
            health = read_spotty_bunny_health(health_dir=health_dir)
            assert health is not None
            self.assertEqual(health.tap, TAP_STATE_OK)
            self.assertEqual(health.last_chord_at, 1000.0)
            self.assertEqual(health.last_event_at, 1000.5)
            self.assertTrue(health.records_events)
            self.assertEqual(health.secure_input_at, 1000.8)
            self.assertEqual(health.started_at, 999.0)
            self.assertEqual(health.updated_at, 1001.0)
            self.assertEqual(health.pid, os.getpid())
            path = health_dir / ".spotty-bunny-health"
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_write_preserves_unset_fields_from_previous_snapshot(self) -> None:
        from app.spotty_bunny_tap_health import (
            TAP_STATE_DISABLED,
            TAP_STATE_OK,
            read_spotty_bunny_health,
            write_spotty_bunny_health,
        )

        with TemporaryDirectory() as tmp:
            health_dir = Path(tmp)
            write_spotty_bunny_health(
                health_dir=health_dir,
                last_chord_at=1000.0,
                last_event_at=1000.5,
                records_events=True,
                reinstall_failures=2,
                secure_input_at=1000.8,
                tap=TAP_STATE_OK,
                time_fn=lambda: 1001.0,
            )
            write_spotty_bunny_health(
                health_dir=health_dir,
                tap=TAP_STATE_DISABLED,
                time_fn=lambda: 1002.0,
            )
            health = read_spotty_bunny_health(health_dir=health_dir)
            assert health is not None
            self.assertEqual(health.tap, TAP_STATE_DISABLED)
            self.assertEqual(health.last_chord_at, 1000.0)
            self.assertTrue(health.records_events)
            self.assertEqual(health.reinstall_failures, 2)
            self.assertEqual(health.secure_input_at, 1000.8)

    def test_try_write_spotty_bunny_health_swallows_os_error(self) -> None:
        from app.spotty_bunny_tap_health import (
            TAP_STATE_OK,
            try_write_spotty_bunny_health,
        )

        with TemporaryDirectory() as tmp:
            health_dir = Path(tmp)
            blocked = health_dir / ".spotty-bunny-health"
            blocked.mkdir()
            result = try_write_spotty_bunny_health(
                health_dir=health_dir,
                tap=TAP_STATE_OK,
            )
            self.assertIsNone(result)

    def test_next_reinstall_failure_count(self) -> None:
        from app.spotty_bunny_tap_health import (
            SpottyBunnyHealth,
            next_reinstall_failure_count,
        )

        self.assertEqual(next_reinstall_failure_count(None), 1)
        prior = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=2,
            tap="missing",
            updated_at=1.0,
        )
        self.assertEqual(next_reinstall_failure_count(prior), 3)

    def test_process_reinstall_failure_triggers_exit_at_threshold(self) -> None:
        from app.spotty_bunny_tap_health import (
            MAX_TAP_REINSTALL_FAILURES,
            SpottyBunnyHealth,
            process_reinstall_failure,
            reset_reinstall_failures,
        )

        reset_reinstall_failures()
        prior = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=MAX_TAP_REINSTALL_FAILURES - 1,
            tap="missing",
            updated_at=1.0,
        )
        failures, should_exit = process_reinstall_failure(prior)
        self.assertEqual(failures, MAX_TAP_REINSTALL_FAILURES)
        self.assertTrue(should_exit)

    def test_record_reinstall_failure_accumulates_when_disk_stale(self) -> None:
        from app.spotty_bunny_tap_health import (
            SpottyBunnyHealth,
            record_reinstall_failure,
            reset_reinstall_failures,
        )

        reset_reinstall_failures()
        stale = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=0,
            tap="missing",
            updated_at=1.0,
        )
        self.assertEqual(record_reinstall_failure(stale), 1)
        self.assertEqual(record_reinstall_failure(stale), 2)
        self.assertEqual(record_reinstall_failure(stale), 3)

    def test_tap_problem_flags_disabled_and_flapping_taps(self) -> None:
        from app.spotty_bunny_tap_health import SpottyBunnyHealth, tap_problem

        def health(tap: str, failures: int) -> SpottyBunnyHealth:
            return SpottyBunnyHealth(None, None, failures, tap, 1.0)

        self.assertIsNone(tap_problem(None))
        self.assertIsNone(tap_problem(health("ok", 0)))
        disabled = tap_problem(health("disabled", 2))
        assert disabled is not None
        self.assertIn("event tap is disabled (reinstall_failures: 2)", disabled)
        self.assertIn("will not work", disabled)
        one = tap_problem(health("ok", 1))
        assert one is not None
        self.assertIn("1 consecutive failed health check)", one)
        two = tap_problem(health("ok", 2))
        assert two is not None
        self.assertIn("2 consecutive failed health checks)", two)
        silent = tap_problem(health("silent", 1))
        assert silent is not None
        self.assertIn("event tap is silent", silent)

    def test_tap_silent_problem_requires_recent_typing_and_event_recording(
        self,
    ) -> None:
        from app.spotty_bunny_tap_health import SpottyBunnyHealth, tap_silent_problem

        now = 1_000.0
        recording = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 200,
            records_events=True,
            reinstall_failures=0,
            started_at=now - 400,
            tap="ok",
            updated_at=now,
        )
        silent = tap_silent_problem(recording, hid_idle_s=2.0, now=now)
        assert silent is not None
        self.assertIn("process alive", silent)
        self.assertIsNone(tap_silent_problem(recording, hid_idle_s=90.0, now=now))
        chord_only = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 200,
            records_events=False,
            reinstall_failures=0,
            started_at=now - 400,
            tap="ok",
            updated_at=now,
        )
        self.assertIsNone(tap_silent_problem(chord_only, hid_idle_s=2.0, now=now))

    def test_tap_silent_problem_ignores_a_previous_process_event(self) -> None:
        from app.spotty_bunny_tap_health import SpottyBunnyHealth, tap_silent_problem

        now = 1_000.0
        carried = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 400,
            records_events=True,
            reinstall_failures=0,
            started_at=now - 20,
            tap="ok",
            updated_at=now,
        )
        self.assertIsNone(tap_silent_problem(carried, hid_idle_s=2.0, now=now))
        overdue = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 400,
            records_events=True,
            reinstall_failures=0,
            started_at=now - 200,
            tap="ok",
            updated_at=now,
        )
        silent = tap_silent_problem(overdue, hid_idle_s=2.0, now=now)
        assert silent is not None
        self.assertIn("process alive", silent)

    def test_tap_silent_problem_honors_startup_grace(self) -> None:
        from app.spotty_bunny_tap_health import SpottyBunnyHealth, tap_silent_problem

        now = 1_000.0
        fresh = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            records_events=True,
            reinstall_failures=0,
            started_at=now - 20,
            tap="ok",
            updated_at=now,
        )
        self.assertIsNone(tap_silent_problem(fresh, hid_idle_s=2.0, now=now))
        overdue = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            records_events=True,
            reinstall_failures=0,
            started_at=now - 200,
            tap="ok",
            updated_at=now,
        )
        silent = tap_silent_problem(overdue, hid_idle_s=2.0, now=now)
        assert silent is not None
        self.assertIn("process alive", silent)

    def test_tap_silent_problem_honors_secure_input_grace(self) -> None:
        from app.spotty_bunny_tap_health import (
            TAP_SILENT_AFTER_S,
            SpottyBunnyHealth,
            tap_silent_problem,
        )

        now = 1_000.0
        recent = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 200,
            records_events=True,
            reinstall_failures=0,
            secure_input_at=now - 20,
            started_at=now - 400,
            tap="ok",
            updated_at=now,
        )
        self.assertIsNone(tap_silent_problem(recent, hid_idle_s=2.0, now=now))
        expired = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=now - 200,
            records_events=True,
            reinstall_failures=0,
            secure_input_at=now - TAP_SILENT_AFTER_S - 1,
            started_at=now - 400,
            tap="ok",
            updated_at=now,
        )
        silent = tap_silent_problem(expired, hid_idle_s=2.0, now=now)
        assert silent is not None
        self.assertIn("process alive", silent)

    def test_secure_event_input_enabled_returns_a_bool(self) -> None:
        from app.spotty_bunny_tap_health import secure_event_input_enabled

        self.assertIsInstance(secure_event_input_enabled(), bool)

    def test_secure_event_input_enabled_is_false_off_macos(self) -> None:
        from app import spotty_bunny_tap_health

        with patch.object(spotty_bunny_tap_health.sys, "platform", "linux"):
            self.assertFalse(spotty_bunny_tap_health.secure_event_input_enabled())

    def test_keyboard_idle_seconds_uses_the_most_recent_key_event(self) -> None:
        from app.spotty_bunny_tap_health import keyboard_idle_seconds

        idle = {10: 40.0, 11: 2.0, 12: 9.0}
        self.assertEqual(
            keyboard_idle_seconds(lambda event_type: idle[event_type], (10, 11, 12)),
            2.0,
        )
        self.assertIsNone(
            keyboard_idle_seconds(
                lambda _event_type: (_ for _ in ()).throw(OSError("no hid")),
                (10, 11),
            )
        )

    def test_should_exit_after_reinstall_failures(self) -> None:
        from app.spotty_bunny_tap_health import (
            MAX_TAP_REINSTALL_FAILURES,
            should_exit_after_reinstall_failures,
        )

        self.assertFalse(
            should_exit_after_reinstall_failures(MAX_TAP_REINSTALL_FAILURES - 1)
        )
        self.assertTrue(
            should_exit_after_reinstall_failures(MAX_TAP_REINSTALL_FAILURES)
        )
        self.assertFalse(
            should_exit_after_reinstall_failures(
                MAX_TAP_REINSTALL_FAILURES, grants_ok=False
            )
        )

    def test_process_reinstall_failure_skips_exit_when_grants_missing(self) -> None:
        from app.spotty_bunny_tap_health import (
            MAX_TAP_REINSTALL_FAILURES,
            SpottyBunnyHealth,
            process_reinstall_failure,
            reset_reinstall_failures,
        )

        reset_reinstall_failures()
        prior = SpottyBunnyHealth(
            last_chord_at=None,
            last_event_at=None,
            reinstall_failures=MAX_TAP_REINSTALL_FAILURES - 1,
            tap="disabled",
            updated_at=1.0,
        )
        failures, should_exit = process_reinstall_failure(prior, grants_ok=False)
        self.assertEqual(failures, MAX_TAP_REINSTALL_FAILURES)
        self.assertFalse(should_exit)

    def test_format_activity_timestamp_never(self) -> None:
        from app.spotty_bunny_tap_health import format_activity_timestamp

        self.assertEqual(format_activity_timestamp(None), "never")

    def test_format_activity_timestamp_renders_epoch(self) -> None:
        from datetime import UTC, datetime

        from app.spotty_bunny_tap_health import format_activity_timestamp

        epoch = 1_700_000_000.0
        expected = (
            datetime.fromtimestamp(epoch, tz=UTC)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S %Z")
        )
        self.assertEqual(format_activity_timestamp(epoch), expected)


class SpottyBunnyUpdateTests(SimpleTestCase):
    def test_cache_is_stale_after_a_day(self) -> None:
        from app.spotty_bunny_update import CHECK_INTERVAL_S, cache_is_stale

        self.assertTrue(cache_is_stale(None, now=100.0))
        self.assertFalse(cache_is_stale(100.0, now=100.0 + CHECK_INTERVAL_S - 1))
        self.assertTrue(cache_is_stale(100.0, now=100.0 + CHECK_INTERVAL_S))

    def test_badge_should_show_reflects_self_stale_or_pypi_outdated(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, badge_should_show

        current_status = UpdateStatus(
            checked_at=1.0, current="0.13.0", latest="0.13.0", outdated=False
        )
        outdated_status = UpdateStatus(
            checked_at=1.0, current="0.12.0", latest="0.13.0", outdated=True
        )
        self.assertFalse(badge_should_show(current_status, self_stale=False))
        self.assertTrue(badge_should_show(current_status, self_stale=True))
        self.assertTrue(badge_should_show(outdated_status, self_stale=False))
        self.assertTrue(badge_should_show(outdated_status, self_stale=True))
        self.assertTrue(
            badge_should_show(current_status, self_stale=False, server_skewed=True)
        )

    def test_summarize_update_check_prioritizes_self_stale(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        outdated_status = UpdateStatus(
            checked_at=1.0, current="0.12.0", latest="0.13.0", outdated=True
        )
        self.assertIn(
            "older build",
            summarize_update_check(
                outdated_status, self_stale=True, server_skewed=True
            ),
        )

    def test_summarize_update_check_reports_server_skew(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        current_status = UpdateStatus(
            checked_at=1.0, current="0.13.0", latest="0.13.0", outdated=False
        )
        self.assertIn(
            "Server build is behind",
            summarize_update_check(
                current_status, self_stale=False, server_skewed=True
            ),
        )

    def test_server_ahead_never_suggests_an_upgrade(self) -> None:
        from app.spotty_bunny_update import (
            UpdateStatus,
            badge_should_show,
            summarize_update_check,
        )

        current_status = UpdateStatus(
            checked_at=1.0, current="0.13.0", latest="0.13.0", outdated=False
        )
        # A server ahead of this install is advisory: the app passes
        # server_skewed=False for it, so no badge is raised.
        self.assertFalse(
            badge_should_show(current_status, self_stale=False, server_skewed=False)
        )
        message = summarize_update_check(
            current_status, self_stale=False, server_ahead=True
        )
        self.assertIn("newer build", message)
        self.assertIn("no upgrade is available", message)

    def test_summarize_update_check_pypi_release_beats_server_ahead(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        outdated_status = UpdateStatus(
            checked_at=1.0, current="0.12.0", latest="0.13.0", outdated=True
        )
        self.assertEqual(
            summarize_update_check(
                outdated_status, self_stale=False, server_ahead=True
            ),
            "Update available: 0.13.0",
        )

    def test_summarize_update_check_reports_pypi_release(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        outdated_status = UpdateStatus(
            checked_at=1.0, current="0.12.0", latest="0.13.0", outdated=True
        )
        self.assertEqual(
            summarize_update_check(outdated_status, self_stale=False),
            "Update available: 0.13.0",
        )

    def test_summarize_update_check_reports_up_to_date(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        current_status = UpdateStatus(
            checked_at=1.0, current="0.13.0", latest="0.13.0", outdated=False
        )
        self.assertEqual(
            summarize_update_check(current_status, self_stale=False),
            "Spotty Bunny is up to date.",
        )

    def test_summarize_update_check_reports_failure_not_up_to_date(self) -> None:
        from app.spotty_bunny_update import UpdateStatus, summarize_update_check

        # latest=None means no PyPI lookup has ever succeeded (offline,
        # unreachable, transient failure) — must not read as "confirmed
        # current".
        never_checked = UpdateStatus(
            checked_at=1.0, current="0.13.0", latest=None, outdated=False
        )
        self.assertEqual(
            summarize_update_check(never_checked, self_stale=False),
            "Could not check for updates.",
        )

    def test_is_version_outdated_compares_pep440(self) -> None:
        from app.spotty_bunny_update import is_version_outdated

        self.assertTrue(is_version_outdated("0.6.1", "0.7.0"))
        self.assertFalse(is_version_outdated("0.7.0", "0.7.0"))
        self.assertFalse(is_version_outdated("0.7.0", "0.6.1"))
        self.assertFalse(is_version_outdated("0.6.1", None))

    def test_is_version_outdated_unparseable_current_is_not_outdated(self) -> None:
        from app.spotty_bunny_update import is_version_outdated

        self.assertFalse(is_version_outdated("unknown", "0.7.0"))
        self.assertFalse(is_version_outdated("0.7.0", "not-a-version"))

    def test_logo_menu_specs_are_sorted_and_hide_upgrade_when_current(self) -> None:
        from app.spotty_bunny_menu import (
            CHECK_FOR_UPDATES_MENU_TITLE,
            INSTALL_MENU_TITLE,
            QUIT_MENU_TITLE,
            UNINSTALL_MENU_TITLE,
            UPGRADE_MENU_TITLE,
            logo_menu_specs,
        )

        missing = logo_menu_specs(installed=False, outdated=True)
        missing_titles = [title for title, _action in missing]
        self.assertEqual(missing_titles, sorted(missing_titles))
        self.assertEqual(
            missing_titles,
            [CHECK_FOR_UPDATES_MENU_TITLE, INSTALL_MENU_TITLE, QUIT_MENU_TITLE],
        )
        current = logo_menu_specs(installed=True, outdated=False)
        titles = [title for title, _action in current]
        self.assertEqual(titles, sorted(titles))
        self.assertEqual(
            titles,
            [CHECK_FOR_UPDATES_MENU_TITLE, QUIT_MENU_TITLE, UNINSTALL_MENU_TITLE],
        )
        outdated = logo_menu_specs(installed=True, outdated=True)
        outdated_titles = [title for title, _action in outdated]
        self.assertEqual(outdated_titles, sorted(outdated_titles))
        self.assertEqual(
            outdated_titles,
            [
                CHECK_FOR_UPDATES_MENU_TITLE,
                QUIT_MENU_TITLE,
                UNINSTALL_MENU_TITLE,
                UPGRADE_MENU_TITLE,
            ],
        )

    def test_pypi_latest_version_reads_info_version(self) -> None:
        from app.pypi import pypi_latest_version

        class _Response:
            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"info": {"version": "1.2.3"}}'

        latest = pypi_latest_version(urlopen=lambda *_a, **_k: _Response())
        self.assertEqual(latest, "1.2.3")

    def test_github_latest_release_version_reads_the_tag(self) -> None:
        from app.pypi import github_latest_release_version

        def respond(tag: bytes):
            class _Response:
                def __enter__(self) -> _Response:
                    return self

                def __exit__(self, *_exc: object) -> None:
                    return None

                def read(self) -> bytes:
                    return b'{"tag_name": "' + tag + b'"}'

            return _Response()

        self.assertEqual(
            github_latest_release_version(
                urlopen=lambda *_a, **_k: respond(b"bunnify-v1.6.2")
            ),
            "1.6.2",
        )
        self.assertEqual(
            github_latest_release_version(urlopen=lambda *_a, **_k: respond(b"v2.0.0")),
            "2.0.0",
        )
        self.assertIsNone(
            github_latest_release_version(urlopen=lambda *_a, **_k: respond(b"nightly"))
        )

    def test_github_latest_release_version_is_none_on_network_failure(self) -> None:
        from app.pypi import github_latest_release_version

        def fail(*_a: object, **_k: object) -> None:
            raise OSError("offline")

        self.assertIsNone(github_latest_release_version(urlopen=fail))

    def test_release_lookups_are_none_on_a_truncated_response(self) -> None:
        import http.client

        from app.pypi import github_latest_release_version, pypi_latest_version

        class _Truncated:
            def __enter__(self) -> _Truncated:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"{", 10)

        def opener(*_a: object, **_k: object) -> _Truncated:
            return _Truncated()

        self.assertIsNone(github_latest_release_version(urlopen=opener))
        self.assertIsNone(pypi_latest_version(urlopen=opener))

    def test_pypi_cache_lag_notice_only_when_github_is_ahead(self) -> None:
        from app.pypi import pypi_cache_lag_notice

        notice = pypi_cache_lag_notice("1.6.1", "1.6.2")
        assert notice is not None
        self.assertIn("GitHub has release 1.6.2, but PyPI still lists 1.6.1", notice)
        self.assertIn("15 minutes", notice)
        self.assertIn("not published to PyPI yet", notice)
        self.assertIsNone(pypi_cache_lag_notice("1.6.2", "1.6.2"))
        self.assertIsNone(pypi_cache_lag_notice("1.6.2", "1.6.1"))
        self.assertIsNone(pypi_cache_lag_notice("1.6.2", None))
        self.assertIsNone(pypi_cache_lag_notice(None, "1.6.2"))
        self.assertIsNone(pypi_cache_lag_notice("bogus", "1.6.2"))

    def test_overlay_checks_the_default_browser_at_login_and_daily(self) -> None:
        from pathlib import Path

        source = Path("app/spotty_bunny_app.py").read_text(encoding="utf-8")
        self.assertIn("def checkDefaultBrowser_(self, _timer)", source)
        self.assertIn("def pollDefaultBrowser_(self, _timer)", source)
        self.assertIn('(FIRST_CHECK_DELAY_S, "checkDefaultBrowser:", False)', source)
        # The repeating tick only asks whether a check is due: a plain 24 hour
        # timer drifts while the Mac sleeps.
        self.assertIn('(POLL_INTERVAL_S, "pollDefaultBrowser:", True)', source)
        self.assertIn("_check_default_browser(only_if_due=True)", source)
        self.assertIn("_schedule_default_browser_checks(controller)", source)
        # A refused opt-out is shown, not swallowed, and the rules are read the way
        # the Links app reads them (with the overrides it was built with).
        self.assertIn("outcome is Outcome.ASKED_STOP_FAILED", source)
        self.assertIn("app_environment(handler.route_env)", source)
        # An unattended check must never take the overlay down.
        self.assertIn('logger.warning("default browser check failed"', source)
        # macOS only lets the person change the default: open Settings, switch nothing.
        self.assertNotIn("set_default_browser", source)

    def test_read_cached_update_status_malformed_cache(self) -> None:
        from app.spotty_bunny_update import read_cached_update_status

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "pypi-latest.json"
            cache.write_text("{not json", encoding="utf-8")
            status = read_cached_update_status(cache_path=cache, current="1.0.0")
            self.assertIsNone(status.checked_at)
            self.assertIsNone(status.latest)
            self.assertFalse(status.outdated)

    def test_read_cached_update_status_round_trip(self) -> None:
        from app.spotty_bunny_update import (
            read_cached_update_status,
            refresh_update_status,
        )

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "pypi-latest.json"
            refresh_update_status(
                cache_path=cache,
                current="1.0.0",
                fetch=lambda: "2.0.0",
                now=10.0,
            )
            status = read_cached_update_status(cache_path=cache, current="1.0.0")
            self.assertEqual(status.checked_at, 10.0)
            self.assertEqual(status.latest, "2.0.0")
            self.assertTrue(status.outdated)

    def test_refresh_update_status_caches_and_skips_fresh_fetch(self) -> None:
        from app.spotty_bunny_update import (
            CHECK_INTERVAL_S,
            refresh_update_status,
        )

        fetches: list[int] = []

        def fetch() -> str:
            fetches.append(1)
            return "9.9.9"

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "pypi-latest.json"
            first = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=fetch,
                now=1_000.0,
            )
            self.assertTrue(first.outdated)
            self.assertEqual(first.latest, "9.9.9")
            self.assertEqual(len(fetches), 1)
            second = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=fetch,
                now=1_000.0 + CHECK_INTERVAL_S - 1,
            )
            self.assertEqual(len(fetches), 1)
            self.assertTrue(second.outdated)
            third = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=fetch,
                now=1_000.0 + CHECK_INTERVAL_S,
            )
            self.assertEqual(len(fetches), 2)
            self.assertTrue(third.outdated)

    def test_refresh_keeps_cache_when_fetch_fails(self) -> None:
        from app.spotty_bunny_update import refresh_update_status

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "pypi-latest.json"
            refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=lambda: "2.0.0",
                now=50.0,
            )
            failed = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=lambda: None,
                force=True,
                now=99.0,
            )
            self.assertEqual(failed.latest, "2.0.0")
            self.assertEqual(failed.checked_at, 99.0)
            self.assertTrue(failed.outdated)

    def test_refresh_throttles_after_failed_fetch(self) -> None:
        from app.spotty_bunny_update import (
            CHECK_INTERVAL_S,
            refresh_update_status,
        )

        fetches: list[int] = []

        def fetch() -> str | None:
            fetches.append(1)
            return None

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "pypi-latest.json"
            first = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=fetch,
                now=10.0,
            )
            self.assertIsNone(first.latest)
            self.assertEqual(first.checked_at, 10.0)
            self.assertFalse(first.outdated)
            self.assertEqual(len(fetches), 1)
            second = refresh_update_status(
                cache_path=cache,
                current="0.1.0",
                fetch=fetch,
                now=10.0 + CHECK_INTERVAL_S - 1,
            )
            self.assertEqual(len(fetches), 1)
            self.assertEqual(second.checked_at, 10.0)


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _about_runtime(
    *,
    self_stale: bool = False,
    server_agent_installed: bool = False,
    server_mode: Literal["local", "remote"],
    server_skew: ServerSkew = "match",
    server_origin: ServerOrigin | None = None,
) -> AboutRuntimeInfo:
    return AboutRuntimeInfo(
        bookmarks_display="~/.config/bunnify/bookmarks.json",
        bookmarks_uri="file:///Users/me/.config/bunnify/bookmarks.json",
        github_display=None,
        github_url=None,
        local_build_label="0.10.0 (newnewnewnew)",
        self_stale=self_stale,
        server_agent_installed=server_agent_installed,
        server_build_label="0.9.0 (oldoldoldold)",
        server_display="Local server · http://127.0.0.1:8000",
        server_mode=server_mode,
        server_skew=server_skew,
        server_url="http://127.0.0.1:8000",
        server_origin=server_origin,
    )


class ServerSkewClassificationTests(SimpleTestCase):
    def _classify(
        self,
        *,
        server_version: str | None = "0.10.0",
        server_commit: str | None = "bbbbbbbbbbbb",
        server_timestamp: str | None = None,
        local_timestamp: str = "",
    ) -> str:
        from app.client import HealthStatus
        from app.coherence import classify_server_skew_values

        return classify_server_skew_values(
            HealthStatus(
                ok=True,
                commit=server_commit,
                commit_timestamp=server_timestamp,
                version=server_version,
            ),
            local_commit="aaaaaaaaaaaa",
            local_commit_timestamp=local_timestamp,
            local_version="0.10.0",
        )

    def test_identical_build_matches(self) -> None:
        self.assertEqual(self._classify(server_commit="aaaaaaaaaaaa"), "match")

    def test_newer_server_version_is_ahead(self) -> None:
        self.assertEqual(self._classify(server_version="0.11.0"), "server_ahead")

    def test_older_server_version_is_behind(self) -> None:
        self.assertEqual(self._classify(server_version="0.9.0"), "server_behind")

    def test_same_version_newer_server_commit_is_ahead(self) -> None:
        self.assertEqual(
            self._classify(
                server_timestamp="2026-10-09T10:00:00+00:00",
                local_timestamp="2026-10-08T10:00:00+00:00",
            ),
            "server_ahead",
        )

    def test_same_version_older_server_commit_is_behind(self) -> None:
        self.assertEqual(
            self._classify(
                server_timestamp="2026-10-07T10:00:00+00:00",
                local_timestamp="2026-10-08T10:00:00+00:00",
            ),
            "server_behind",
        )

    def test_timestamps_compare_across_utc_offsets(self) -> None:
        self.assertEqual(
            self._classify(
                server_timestamp="2026-10-08T12:00:00-07:00",
                local_timestamp="2026-10-08T15:00:00+00:00",
            ),
            "server_ahead",
        )

    def test_same_version_without_timestamps_is_unknown(self) -> None:
        self.assertEqual(self._classify(), "unknown")
        self.assertEqual(
            self._classify(local_timestamp="2026-10-08T10:00:00+00:00"), "unknown"
        )
        self.assertEqual(
            self._classify(server_timestamp="2026-10-08T10:00:00+00:00"), "unknown"
        )

    def test_tied_timestamps_are_unknown(self) -> None:
        stamp = "2026-10-08T10:00:00+00:00"
        self.assertEqual(
            self._classify(server_timestamp=stamp, local_timestamp=stamp), "unknown"
        )

    def test_missing_server_build_or_bad_version_is_unknown(self) -> None:
        self.assertEqual(self._classify(server_version=None), "unknown")
        self.assertEqual(self._classify(server_commit=None), "unknown")
        self.assertEqual(self._classify(server_version="not-a-version"), "unknown")


class CommitTimestampTests(SimpleTestCase):
    def test_normalize_converts_to_utc_and_rejects_garbage(self) -> None:
        from app.version import normalize_commit_timestamp

        self.assertEqual(
            normalize_commit_timestamp("2026-10-08T07:32:00-07:00\n"),
            "2026-10-08T14:32:00+00:00",
        )
        self.assertEqual(normalize_commit_timestamp("yesterday"), "")
        # No offset: ordering against other timestamps would be a guess.
        self.assertEqual(normalize_commit_timestamp("2026-10-08T07:32:00"), "")

    def test_format_renders_utc_label(self) -> None:
        from app.version import format_commit_timestamp

        self.assertEqual(
            format_commit_timestamp("2026-10-08T14:32:00+00:00"),
            "2026-10-08 14:32 UTC",
        )
        self.assertEqual(format_commit_timestamp(None), "")
        self.assertEqual(format_commit_timestamp("garbage"), "")

    def test_env_override_wins(self) -> None:
        from app.version import git_commit_timestamp

        self.assertEqual(
            git_commit_timestamp(
                environ={"BUNNIFY_GIT_TIMESTAMP": "2026-10-08T14:32:00+00:00"}
            ),
            "2026-10-08T14:32:00+00:00",
        )

    def test_timestamp_not_mixed_with_env_sha_override(self) -> None:
        from app.version import git_commit_timestamp

        # The reported commit comes from the env, so a git/embedded time of
        # some other commit must not be attached to it.
        self.assertEqual(
            git_commit_timestamp(environ={"GITHUB_SHA": "abcdef1234567890"}), ""
        )
        self.assertEqual(
            git_commit_timestamp(environ={"BUNNIFY_GIT_SHA": "abcdef1234567890"}), ""
        )

    def test_timestamp_not_taken_from_git_when_commit_is_embedded(self) -> None:
        from unittest.mock import patch

        from app.version import git_commit_timestamp

        with patch("app.version._build_metadata") as metadata:
            metadata.EMBEDDED_COMMIT = "abcdef123456"
            metadata.EMBEDDED_COMMIT_TIMESTAMP = ""
            self.assertEqual(git_commit_timestamp(environ={}), "")
            metadata.EMBEDDED_COMMIT_TIMESTAMP = "2026-10-08T14:32:00+00:00"
            self.assertEqual(
                git_commit_timestamp(environ={}), "2026-10-08T14:32:00+00:00"
            )

    def test_embed_script_with_only_timestamp_writes_valid_module(self) -> None:
        script = Path(__file__).resolve().parent.parent / "scripts/embed_build_metadata"
        # exec the source rather than importing it: importing writes bytecode
        # into scripts/, which the shellcheck gate then trips over.
        module: dict[str, object] = {"__name__": "embed_build_metadata"}
        exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), module)
        write_metadata_file = module["_write_metadata_file"]
        assert callable(write_metadata_file)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app").mkdir()
            write_metadata_file(root, "", "", "2026-10-08T14:32:00+00:00")
            body = (root / "app" / "_build_metadata.py").read_text(encoding="utf-8")
        namespace: dict[str, object] = {}
        exec(compile(body, "_build_metadata.py", "exec"), namespace)
        self.assertEqual(
            namespace["EMBEDDED_COMMIT_TIMESTAMP"], "2026-10-08T14:32:00+00:00"
        )
        self.assertEqual(namespace["EMBEDDED_COMMIT"], "")

    def test_build_label_includes_timestamp_only_when_known(self) -> None:
        from app.coherence import build_label

        self.assertEqual(
            build_label("0.10.0", "abc123", "2026-10-08T14:32:00+00:00"),
            "0.10.0 (abc123, 2026-10-08 14:32 UTC)",
        )
        self.assertEqual(build_label("0.10.0", "abc123", None), "0.10.0 (abc123)")
