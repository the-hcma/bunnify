"""Tests for the link handler app inside the Spotty Bunny lifecycle."""

from __future__ import annotations

import plistlib
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from app.spotty_bunny_agent import (
    LINKS_USAGE,
    _sync_link_handler,
    agent_plist_path,
    links_command,
    run_agent_command,
    status_agent,
    uninstall_agent,
)
from app.url_handler_app import APP_NAME, BUNDLE_ID, handler_app_path


class _Tools:
    def __init__(self, *, fail: str | None = None) -> None:
        self.calls: list[str] = []
        self.fail = fail
        self.route_supported = True
        self.help_calls = 0

    def __call__(self, argv: Sequence[str]) -> tuple[int, str]:
        if argv[-1] == "--help":  # does this bunnify support routing?
            self.help_calls += 1
            if self.route_supported:
                return 0, "Usage: bunnify [OPTIONS]\n  bunnify route <url>"
            return 0, "Usage: bunnify [OPTIONS] [SHORTCUT_ARGS]..."
        tool = Path(argv[0]).name
        self.calls.append(tool)
        if tool == self.fail:
            return 1, f"{tool} exploded"
        if tool == "osacompile":
            out = Path(argv[argv.index("-o") + 1])
            (out / "Contents").mkdir(parents=True)
            with (out / "Contents" / "Info.plist").open("wb") as handle:
                plistlib.dump({"CFBundleName": "links"}, handle)
        return 0, ""


class _Case(SimpleTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        self.program = bin_dir / "spotty-bunny"
        self.program.write_text("#!/bin/sh\n", encoding="utf-8")
        self.bunnify = bin_dir / "bunnify"
        self.bunnify.write_text("#!/bin/sh\n", encoding="utf-8")
        self.bunnify.chmod(0o755)
        self.tools = _Tools()
        self.err: list[str] = []
        self.out: list[str] = []
        patcher = mock.patch(
            "app.spotty_bunny_agent.load_default_browser", return_value=object()
        )
        self.load_default = patcher.start()
        self.addCleanup(patcher.stop)
        # The installer checks the host it really runs on; these tests are
        # about the lifecycle, so pretend to be macOS on any CI runner.
        platform = mock.patch("app.url_handler_app.sys.platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def links(self, *rest: str, **kwargs: object) -> int:
        return links_command(
            rest,
            home=self.home,
            link_default_id=kwargs.pop("link_default_id", lambda: None),  # type: ignore[arg-type]
            link_run=self.tools,
            platform="darwin",
            print_err=self.err.append,
            print_fn=self.out.append,
            program=self.program,
            **kwargs,  # type: ignore[arg-type]
        )

    @property
    def app(self) -> Path:
        return handler_app_path(home=self.home)


class LinksCommandTests(_Case):
    def test_install_builds_the_app_and_explains_the_manual_step(self) -> None:
        self.assertEqual(self.links("install"), 0)
        self.assertEqual(self.tools.calls, ["osacompile", "codesign", "lsregister"])
        self.assertEqual(self.app, self.home / "Applications" / APP_NAME)
        self.assertTrue(any("Default web browser" in line for line in self.err))

    def test_no_hint_once_it_is_the_default(self) -> None:
        with mock.patch("app.spotty_bunny_agent.handler_status") as status:
            status.return_value.is_default = True
            status.return_value.installed = True
            self.assertEqual(self.links("install"), 0)
        self.assertFalse(any("Default web browser" in line for line in self.err))

    def test_a_missing_default_browser_is_called_out(self) -> None:
        self.load_default.return_value = None
        self.links("install")
        self.assertTrue(any("no default_browser" in line for line in self.err))

    def test_a_build_failure_is_reported_and_fails_the_command(self) -> None:
        self.tools.fail = "osacompile"
        self.assertEqual(self.links("install"), 1)
        self.assertTrue(any("osacompile exploded" in line for line in self.err))

    def test_an_old_bunnify_without_route_is_refused_and_nothing_changes(self) -> None:
        self.links("install")
        self.tools.calls.clear()
        self.err.clear()
        self.tools.route_supported = False
        self.assertEqual(self.links("install"), 1)
        self.assertTrue(any("does not support `bunnify route`" in m for m in self.err))
        self.assertEqual(self.tools.calls, [])
        self.assertTrue(self.app.exists())

    def test_install_without_a_bunnify_beside_the_service_fails(self) -> None:
        self.bunnify.unlink()
        self.assertEqual(self.links("install"), 1)
        self.assertEqual(self.tools.calls, [])
        self.assertTrue(any("cannot find a bunnify" in line for line in self.err))

    def test_status_defaults_and_reports_each_state(self) -> None:
        self.assertEqual(self.links(), 0)
        self.assertEqual(self.out, ["link_handler: not installed"])
        self.links("install")
        self.out.clear()
        self.links("status")
        self.assertIn("current, not the default browser", self.out[0])
        self.out.clear()
        self.links("status", link_default_id=lambda: BUNDLE_ID)
        self.assertIn("current, default browser", self.out[0])

    def test_status_says_so_when_the_baked_bunnify_is_gone(self) -> None:
        self.links("install")
        self.bunnify.unlink()
        self.out.clear()
        self.assertEqual(self.links("status"), 1)
        self.assertIn("broken", self.out[0])
        self.assertTrue(
            any(
                line.startswith("problem:") and "no longer exists" in line
                for line in self.out
            )
        )
        self.assertTrue(any(line.startswith("Fix:") for line in self.out))

    def test_status_says_so_when_the_baked_bunnify_has_no_route(self) -> None:
        self.links("install")
        self.tools.route_supported = False
        self.out.clear()
        self.assertEqual(self.links("status"), 1)
        self.assertIn("broken", self.out[0])
        self.assertTrue(any("no `bunnify route` command" in line for line in self.out))

    @unittest.skipIf(sys.platform == "win32", "Windows has no executable bit")
    def test_status_says_so_when_the_baked_bunnify_is_not_executable(self) -> None:
        self.links("install")
        self.bunnify.chmod(0o644)
        self.out.clear()
        self.assertEqual(self.links("status"), 1)
        self.assertTrue(any("not executable" in line for line in self.out))

    def test_status_says_so_when_the_baked_bunnify_fails_its_help_check(self) -> None:
        self.links("install")
        failing = mock.Mock(return_value=(3, "boom"))
        self.out.clear()
        code = links_command(
            ["status"],
            home=self.home,
            link_default_id=lambda: None,
            link_run=failing,
            platform="darwin",
            print_err=self.err.append,
            print_fn=self.out.append,
            program=self.program,
        )
        self.assertEqual(code, 1)
        self.assertTrue(
            any("failed its --help check (exit 3)" in line for line in self.out)
        )

    def test_install_probes_the_bunnify_once_not_again_for_the_default_hint(
        self,
    ) -> None:
        self.assertEqual(self.links("install"), 0)
        self.assertEqual(self.tools.help_calls, 1)

    def test_the_service_status_takes_the_runner_and_reports_a_broken_app(self) -> None:
        import inspect

        from app.spotty_bunny_agent import _link_handler_lines, status_agent

        self.assertIn("link_run", inspect.signature(status_agent).parameters)
        self.links("install")
        self.tools.route_supported = False
        lines = _link_handler_lines(
            self.program, home=self.home, default_id=lambda: None, run=self.tools
        )
        self.assertIn("broken", lines[0])
        self.assertTrue(any(line.startswith("problem:") for line in lines))

    def test_a_healthy_app_still_exits_zero(self) -> None:
        self.links("install")
        self.out.clear()
        self.assertEqual(self.links("status"), 0)
        self.assertFalse(any(line.startswith("problem:") for line in self.out))

    def test_uninstall_removes_it_and_is_quiet_when_absent(self) -> None:
        self.links("install")
        self.assertEqual(self.links("uninstall"), 0)
        self.assertFalse(self.app.exists())
        self.err.clear()
        self.assertEqual(self.links("uninstall"), 0)
        self.assertIn("not installed", self.err[0])

    def test_uninstall_restores_the_default_browser_first(self) -> None:
        self.links("install")
        events: list[str] = []

        def release() -> str:
            events.append(f"release app_exists={self.app.exists()}")
            return "switched the default web browser back to Safari"

        self.assertEqual(self.links("uninstall", link_release=release), 0)
        self.assertEqual(events, ["release app_exists=True"])
        self.assertFalse(self.app.exists())
        self.assertIn(
            "spotty-bunny: switched the default web browser back to Safari",
            self.err,
        )

    def test_a_refused_restore_still_removes_the_app(self) -> None:
        self.links("install")
        code = self.links(
            "uninstall", link_release=lambda: "Bunnify Links is still the default"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.app.exists())
        self.assertTrue(any("still the default" in line for line in self.err))
        self.assertTrue(any("removed the link handler app" in m for m in self.err))

    def test_a_failing_restore_never_blocks_the_uninstall(self) -> None:
        self.links("install")

        def boom() -> str:
            raise RuntimeError("osascript vanished")

        self.assertEqual(self.links("uninstall", link_release=boom), 0)
        self.assertFalse(self.app.exists())
        self.assertTrue(any("osascript vanished" in line for line in self.err))

    def test_nothing_is_restored_when_the_app_is_not_installed(self) -> None:
        calls: list[str] = []
        self.links("uninstall", link_release=lambda: calls.append("x") or None)
        self.assertEqual(calls, [])

    def test_bad_usage_and_other_platforms(self) -> None:
        self.assertEqual(self.links("bogus"), 2)
        self.assertEqual(self.links("install", "extra"), 2)
        self.assertIn(LINKS_USAGE, self.err)
        self.assertEqual(
            links_command(["install"], platform="linux", print_err=self.err.append),
            1,
        )

    def test_it_is_reachable_through_the_agent_dispatcher(self) -> None:
        code = run_agent_command(
            "links",
            ["status"],
            home=self.home,
            link_default_id=lambda: None,
            platform="darwin",
            print_fn=self.out.append,
            program=self.program,
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.out, ["link_handler: not installed"])


class ProfileRefreshTests(_Case):
    def sync(self, **kwargs: object) -> bool:
        return _sync_link_handler(
            self.program,
            home=self.home,
            err=self.err.append,
            default_id=lambda: None,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_a_real_install_refreshes_the_remembered_profiles_first(self) -> None:
        with (
            mock.patch("app.spotty_bunny_agent.refresh_profile_cache") as refresh,
            mock.patch("app.spotty_bunny_agent.install_handler_app") as install,
        ):
            install.return_value = self.home / "app"
            self.assertTrue(self.sync(run=None))
        refresh.assert_called_once()

    def test_the_refresh_happens_even_without_a_bunnify_beside_the_service(
        self,
    ) -> None:
        self.bunnify.unlink()
        with mock.patch("app.spotty_bunny_agent.refresh_profile_cache") as refresh:
            self.assertFalse(self.sync(run=None, explicit=True))
        refresh.assert_called_once()
        self.assertTrue(any("cannot find a bunnify" in m for m in self.err))

    def test_an_injected_runner_leaves_the_real_cache_alone(self) -> None:
        with mock.patch("app.spotty_bunny_agent.refresh_profile_cache") as refresh:
            self.sync(run=self.tools)
        refresh.assert_not_called()


class InstallUpgradeTests(_Case):
    """``install`` and ``upgrade`` build the app, and never fail over it."""

    def run_lifecycle(self, command, **kwargs: object) -> int:
        from app.spotty_bunny_agent import TccStatus, install_agent, upgrade_agent
        from bookmarks.test_spotty_bunny import _FakeLaunchctl, _FakeTcc

        tcc = _FakeTcc(TccStatus(True, True))
        self.program.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        self.program.chmod(0o755)
        function = {"install": install_agent, "upgrade": upgrade_agent}[command]
        return function(
            home=self.home,
            launchctl=_FakeLaunchctl(),
            link_run=self.tools,
            platform="darwin",
            print_err=self.err.append,
            probe_tcc=tcc.probe,
            program=self.program,
            request_tcc=tcc.request,
            skip_chord_confirm=True,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_install_builds_the_app(self) -> None:
        self.assertEqual(self.run_lifecycle("install"), 0)
        self.assertTrue(self.app.exists())

    def test_upgrade_refreshes_the_app(self) -> None:
        self.run_lifecycle("install")
        self.tools.calls.clear()
        self.assertEqual(self.run_lifecycle("upgrade"), 0)
        self.assertIn("osacompile", self.tools.calls)

    def test_a_failed_build_is_a_warning_not_a_failed_install(self) -> None:
        self.tools.fail = "osacompile"
        self.assertEqual(self.run_lifecycle("install"), 0)
        self.assertFalse(self.app.exists())
        self.assertTrue(any("link handler app not installed" in m for m in self.err))

    def test_an_old_bunnify_is_a_warning_not_a_failed_install(self) -> None:
        self.tools.route_supported = False
        self.assertEqual(self.run_lifecycle("install"), 0)
        self.assertFalse(self.app.exists())
        self.assertTrue(any("does not support `bunnify route`" in m for m in self.err))

    def test_no_bunnify_beside_the_service_skips_the_app_quietly(self) -> None:
        self.bunnify.unlink()
        self.assertEqual(self.run_lifecycle("install"), 0)
        self.assertEqual(self.tools.calls, [])


class LifecycleTests(_Case):
    def test_uninstall_removes_the_handler_app_too(self) -> None:
        self.links("install")
        code = uninstall_agent(
            home=self.home,
            launchctl=lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr=""),
            link_run=self.tools,
            pid_dir=self.home / "pids",
            platform="darwin",
            print_err=self.err.append,
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.app.exists())
        self.assertTrue(any("removed the link handler app" in m for m in self.err))

    def test_uninstall_restores_the_default_browser_before_removing_the_app(
        self,
    ) -> None:
        self.links("install")
        seen: list[tuple[bool, bool]] = []
        plist = agent_plist_path(home=self.home)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text("<plist/>", encoding="utf-8")

        def release() -> str:
            # Before the app is deleted and before the agent is torn down.
            seen.append((self.app.exists(), plist.exists()))
            return "switched the default web browser back to Safari"

        code = uninstall_agent(
            home=self.home,
            launchctl=lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr=""),
            link_release=release,
            link_run=self.tools,
            pid_dir=self.home / "pids",
            platform="darwin",
            print_err=self.err.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(seen, [(True, True)])
        self.assertTrue(any("back to Safari" in m for m in self.err))
        self.assertFalse(self.app.exists())

    def test_uninstall_without_the_app_does_not_touch_the_default(self) -> None:
        calls: list[str] = []
        uninstall_agent(
            home=self.home,
            launchctl=lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr=""),
            link_release=lambda: calls.append("x") or None,
            link_run=self.tools,
            pid_dir=self.home / "pids",
            platform="darwin",
            print_err=self.err.append,
        )
        self.assertEqual(calls, [])

    def test_status_includes_the_handler_line(self) -> None:
        self.links("install")
        with (
            mock.patch(
                "app.spotty_bunny_agent.spotty_bunny_is_running", return_value=False
            ),
            mock.patch(
                "app.spotty_bunny_agent.read_spotty_bunny_health", return_value=None
            ),
        ):
            status_agent(
                home=self.home,
                launchctl=lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr=""),
                link_default_id=lambda: None,
                pid_dir=self.home / "pids",
                platform="darwin",
                print_err=self.err.append,
                print_fn=self.out.append,
                probe_tcc=lambda interpreter: None,
                program=self.program,
            )
        self.assertTrue(any(line.startswith("link_handler: ") for line in self.out))
