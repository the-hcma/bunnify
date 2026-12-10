"""Tests for the macOS "Bunnify Links" handler app (no real build, sign or register)."""

from __future__ import annotations

import plistlib
import sys
import tempfile
import threading
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock, skipIf

from django.test import SimpleTestCase

from app.url_handler_app import (
    APP_NAME,
    BUNDLE_ID,
    HANDLER_VERSION,
    LSREGISTER,
    LinkHandlerError,
    _applescript_string,
    _handler_lock,
    build_script,
    fcntl,
    handler_app_path,
    handler_status,
    install_handler_app,
    release_default_browser,
    safari_installed,
    set_default_browser,
    uninstall_handler_app,
)


class _FakeTools:
    """Stands in for osacompile, codesign and lsregister."""

    def __init__(self, *, fail: str | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = fail
        self.probes: list[tuple[str, ...]] = []
        self.probe_exit = 0
        self.route_supported = True
        self.script = ""

    def __call__(self, argv: Sequence[str]) -> tuple[int, str]:
        if argv[-1] == "--help":  # the support probe, not one of the build tools
            self.probes.append(tuple(argv))
            if self.probe_exit:
                return self.probe_exit, "Traceback ... failed running `bunnify route`"
            if self.route_supported:
                return 0, "Usage: bunnify [OPTIONS]\n  bunnify route <url>"
            return 0, "Usage: bunnify [OPTIONS] [SHORTCUT_ARGS]..."
        self.calls.append(tuple(argv))
        tool = Path(argv[0]).name
        if tool == self.fail:
            return 1, f"{tool} exploded"
        if tool == "osacompile":
            out = Path(argv[argv.index("-o") + 1])
            self.script = Path(argv[-1]).read_text(encoding="utf-8")
            (out / "Contents").mkdir(parents=True)
            with (out / "Contents" / "Info.plist").open("wb") as handle:
                plistlib.dump(
                    {
                        "CFBundleName": "links",
                        "CFBundleExecutable": "applet",
                        "NSCameraUsageDescription": "needs your camera",
                        "NSContactsUsageDescription": "needs your contacts",
                    },
                    handle,
                    fmt=plistlib.FMT_BINARY,
                )
        return 0, ""

    def tools(self) -> list[str]:
        return [Path(call[0]).name for call in self.calls]


class _HomeCase(SimpleTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bunnify = self.home / "bin" / "bunnify"
        self.bunnify.parent.mkdir()
        self.bunnify.write_text("#!/bin/sh\n", encoding="utf-8")
        self.bunnify.chmod(0o755)
        self.tools = _FakeTools()

    def info(self) -> dict[str, object]:
        path = handler_app_path(home=self.home) / "Contents" / "Info.plist"
        with path.open("rb") as handle:
            return plistlib.load(handle)

    def install(self, **kwargs: object) -> Path:
        return install_handler_app(
            bunnify=self.bunnify,
            home=self.home,
            platform="darwin",
            run=self.tools,
            **kwargs,  # type: ignore[arg-type]
        )


class BuildScriptTests(SimpleTestCase):
    def test_links_are_passed_to_bunnify_route_quoted(self) -> None:
        script = build_script("/Users/me/.local/bin/bunnify")
        self.assertIn("on open location theURL", script)
        self.assertIn(
            'do shell script quoted form of "/Users/me/.local/bin/bunnify" '
            '& " route " & quoted form of theURL',
            script,
        )

    def test_a_failure_becomes_a_notification_not_a_dialog(self) -> None:
        script = build_script("/b")
        self.assertIn("on error errorMessage", script)
        self.assertIn("display notification errorMessage", script)

    def test_a_path_with_quotes_or_backslashes_cannot_break_out(self) -> None:
        script = build_script('/odd "dir"\\bin/bunnify')
        self.assertIn('quoted form of "/odd \\"dir\\"\\\\bin/bunnify"', script)

    def test_location_overrides_are_passed_to_the_command(self) -> None:
        script = build_script(
            "/b", {"BUNNIFY_DATA_DIR": "/data dir", "XDG_CONFIG_HOME": "/cfg"}
        )
        self.assertIn(
            'do shell script "env " & quoted form of "BUNNIFY_DATA_DIR=/data dir" '
            '& " " & quoted form of "XDG_CONFIG_HOME=/cfg" & " " & '
            'quoted form of "/b" & " route " & quoted form of theURL',
            script,
        )

    def test_without_overrides_the_command_is_unchanged(self) -> None:
        self.assertNotIn('"env "', build_script("/b"))
        self.assertNotIn('"env "', build_script("/b", {}))

    def test_a_local_file_gets_a_notification_not_silence(self) -> None:
        script = build_script("/b")
        self.assertIn("on open theFiles", script)
        self.assertIn("only routes web links", script)

    def test_opening_the_app_itself_explains_what_to_do(self) -> None:
        self.assertIn("on run", build_script("/b"))
        self.assertIn("default web browser", build_script("/b"))


class InstallTests(_HomeCase):
    def test_it_builds_signs_and_registers_in_that_order(self) -> None:
        target = self.install()
        self.assertEqual(target, self.home / "Applications" / APP_NAME)
        self.assertEqual(self.tools.tools(), ["osacompile", "codesign", "lsregister"])
        # Signed where it was built, before anything installed is touched.
        self.assertNotEqual(self.tools.calls[1][-1], str(target))
        self.assertTrue(self.tools.calls[1][-1].endswith(APP_NAME))
        self.assertEqual(self.tools.calls[2], (str(LSREGISTER), "-f", str(target)))

    def test_the_compiled_script_targets_the_given_bunnify(self) -> None:
        self.install()
        # The path is escaped for an AppleScript string (backslashes on Windows).
        self.assertIn(_applescript_string(str(self.bunnify)), self.tools.script)

    def test_the_bundle_claims_web_links_with_its_own_identity(self) -> None:
        self.install()
        info = self.info()
        self.assertEqual(info["CFBundleIdentifier"], BUNDLE_ID)
        self.assertEqual(
            info["CFBundleURLTypes"],
            [{"CFBundleURLName": "Web link", "CFBundleURLSchemes": ["http", "https"]}],
        )
        self.assertIs(info["LSUIElement"], True)
        self.assertEqual(info["CFBundleExecutable"], "applet")

    def test_it_records_what_it_was_built_for(self) -> None:
        self.install()
        info = self.info()
        self.assertEqual(info["BunnifyLinksVersion"], HANDLER_VERSION)
        self.assertEqual(info["BunnifyLinksBunnify"], str(self.bunnify))

    def test_it_records_the_route_environment_it_bakes_in(self) -> None:
        self.install(environ={"XDG_CONFIG_HOME": "/cfg", "HOME": "/ignored"})
        self.assertEqual(self.info()["BunnifyLinksEnv"], {"XDG_CONFIG_HOME": "/cfg"})
        self.assertEqual(
            self.status_for_env(),
            {"XDG_CONFIG_HOME": "/cfg"},
        )

    def status_for_env(self):
        return handler_status(
            home=self.home, default_id=lambda: None, run=self.tools
        ).route_env

    def test_privacy_prompts_the_applet_never_needs_are_dropped(self) -> None:
        self.install()
        self.assertEqual(
            [key for key in self.info() if key.endswith("UsageDescription")], []
        )

    def test_reinstalling_unregisters_and_replaces_the_old_app(self) -> None:
        target = self.install()
        (target / "stale-marker").write_text("old", encoding="utf-8")
        self.tools.calls.clear()
        self.install()
        self.assertEqual(
            self.tools.tools(), ["osacompile", "codesign", "lsregister", "lsregister"]
        )
        self.assertEqual(self.tools.calls[2][1], "-u")
        self.assertFalse((target / "stale-marker").exists())

    def test_a_failed_build_leaves_a_working_install_alone(self) -> None:
        target = self.install()
        (target / "keep").write_text("working", encoding="utf-8")
        self.tools.fail = "osacompile"
        with self.assertRaises(LinkHandlerError) as ctx:
            self.install()
        self.assertIn("build", str(ctx.exception))
        self.assertIn("osacompile exploded", str(ctx.exception))
        self.assertTrue((target / "keep").exists())

    def test_install_captures_the_overrides_in_effect(self) -> None:
        self.install(
            environ={
                "BUNNIFY_DATA_DIR": "/custom/data",
                "XDG_CONFIG_HOME": " ",
                "UNRELATED": "x",
            }
        )
        self.assertIn("BUNNIFY_DATA_DIR=/custom/data", self.tools.script)
        self.assertNotIn("XDG_CONFIG_HOME", self.tools.script)
        self.assertNotIn("UNRELATED", self.tools.script)

    def test_an_overlapping_install_does_not_delete_the_others_app(self) -> None:
        target = handler_app_path(home=self.home)

        def other_install_wins(built: object, destination: object, **kw: object):
            target.mkdir(parents=True)
            (target / "theirs").write_text("working", encoding="utf-8")
            raise FileExistsError(str(destination))

        with (
            mock.patch(
                "app.url_handler_app.shutil.copytree", side_effect=other_install_wins
            ),
            self.assertRaises(LinkHandlerError) as ctx,
        ):
            self.install()
        self.assertIn("in progress", str(ctx.exception))
        self.assertTrue((target / "theirs").exists())

    def test_a_failed_signature_leaves_the_working_install_alone(self) -> None:
        target = self.install()
        (target / "keep").write_text("working", encoding="utf-8")
        self.tools.fail = "codesign"
        with self.assertRaises(LinkHandlerError):
            self.install()
        self.assertTrue((target / "keep").exists())

    def test_a_failed_registration_restores_the_previous_app(self) -> None:
        target = self.install()
        (target / "keep").write_text("working", encoding="utf-8")
        self.tools.fail = "lsregister"
        with self.assertRaises(LinkHandlerError):
            self.install()
        self.assertTrue((target / "keep").exists())

    def test_signing_and_registering_failures_are_reported(self) -> None:
        for tool, word in (("codesign", "sign"), ("lsregister", "register")):
            with self.subTest(tool):
                self.tools.fail = tool
                with self.assertRaises(LinkHandlerError) as ctx:
                    self.install()
                self.assertIn(f"Could not {word}", str(ctx.exception))

    def test_it_probes_the_bunnify_it_is_about_to_bake_in(self) -> None:
        self.install()
        # `--help` is eager and runs nothing; an older bunnify would run `route`
        # as an ordinary shortcut, so the probe must never call it.
        self.assertEqual(self.tools.probes, [(str(self.bunnify), "--help")])
        self.assertFalse(any("route" in call for call in self.tools.calls))

    def test_a_bunnify_without_route_is_refused_before_anything_changes(self) -> None:
        target = self.install()
        (target / "keep").write_text("working", encoding="utf-8")
        self.tools.calls.clear()
        self.tools.route_supported = False
        with self.assertRaises(LinkHandlerError) as ctx:
            self.install()
        message = str(ctx.exception)
        self.assertIn("does not support `bunnify route`", message)
        self.assertIn("left unchanged", message)
        self.assertEqual(self.tools.calls, [])  # not even osacompile ran
        self.assertTrue((target / "keep").exists())

    def test_a_failing_probe_is_refused_even_if_its_output_names_route(self) -> None:
        target = self.install()
        (target / "keep").write_text("working", encoding="utf-8")
        self.tools.calls.clear()
        self.tools.probe_exit = 1
        with self.assertRaises(LinkHandlerError) as ctx:
            self.install()
        self.assertIn("exited with 1", str(ctx.exception))
        self.assertIn("left unchanged", str(ctx.exception))
        self.assertEqual(self.tools.calls, [])
        self.assertTrue((target / "keep").exists())

    def test_it_refuses_other_platforms_and_a_missing_bunnify(self) -> None:
        with self.assertRaises(LinkHandlerError):
            install_handler_app(
                bunnify=self.bunnify, home=self.home, platform="linux", run=self.tools
            )
        with self.assertRaises(LinkHandlerError) as ctx:
            install_handler_app(
                bunnify=self.home / "missing",
                home=self.home,
                platform="darwin",
                run=self.tools,
            )
        self.assertIn("Cannot find the bunnify executable", str(ctx.exception))
        self.assertEqual(self.tools.calls, [])


class LockTests(_HomeCase):
    """Install and uninstall never interleave their replace/register/rollback."""

    def finishes_while_locked(self, action) -> bool:
        parent = handler_app_path(home=self.home).parent
        done = threading.Event()
        worker = threading.Thread(target=lambda: (action(), done.set()), daemon=True)
        with _handler_lock(parent):
            worker.start()
            blocked = not done.wait(0.4)
        worker.join(5)
        self.assertTrue(done.is_set(), "the action must finish once unlocked")
        return not blocked

    @skipIf(fcntl is None, "file locks need fcntl (not on Windows)")
    def test_install_waits_for_the_lock(self) -> None:
        self.assertFalse(self.finishes_while_locked(self.install))

    @skipIf(fcntl is None, "file locks need fcntl (not on Windows)")
    def test_uninstall_waits_for_the_lock(self) -> None:
        self.install()
        self.assertFalse(
            self.finishes_while_locked(
                lambda: uninstall_handler_app(home=self.home, run=self.tools)
            )
        )

    def test_the_lock_is_a_no_op_without_fcntl(self) -> None:
        with mock.patch("app.url_handler_app.fcntl", None):
            self.install()
            self.assertTrue(uninstall_handler_app(home=self.home, run=self.tools))

    def test_uninstalling_with_no_applications_folder_creates_nothing(self) -> None:
        self.assertFalse(uninstall_handler_app(home=self.home, run=self.tools))
        self.assertFalse((self.home / "Applications").exists())


class UninstallTests(_HomeCase):
    def test_it_unregisters_then_deletes(self) -> None:
        target = self.install()
        self.tools.calls.clear()
        self.assertTrue(uninstall_handler_app(home=self.home, run=self.tools))
        self.assertEqual(self.tools.calls, [(str(LSREGISTER), "-u", str(target))])
        self.assertFalse(target.exists())

    def test_nothing_installed_is_a_quiet_no_op(self) -> None:
        self.assertFalse(uninstall_handler_app(home=self.home, run=self.tools))
        self.assertEqual(self.tools.calls, [])


class StatusTests(_HomeCase):
    def status(self, **kwargs: object):
        kwargs.setdefault("run", self.tools)
        return handler_status(
            home=self.home,
            default_id=lambda: None,
            **kwargs,  # type: ignore[arg-type]
        )

    def _rebake(self, value: str | None) -> None:
        path = (
            self.home / "Applications" / "Bunnify Links.app" / "Contents" / "Info.plist"
        )
        info = self.info()
        if value is None:
            info.pop("BunnifyLinksBunnify", None)
        else:
            info["BunnifyLinksBunnify"] = value
        with path.open("wb") as handle:
            plistlib.dump(info, handle)

    def test_an_app_without_the_env_record_reports_none(self) -> None:
        self.install()
        path = (
            self.home / "Applications" / "Bunnify Links.app" / "Contents" / "Info.plist"
        )
        info = self.info()
        info.pop("BunnifyLinksEnv", None)
        with path.open("wb") as handle:
            plistlib.dump(info, handle)
        self.assertIsNone(self.status(bunnify=self.bunnify).route_env)

    def test_a_healthy_app_has_no_problem(self) -> None:
        self.install()
        self.assertIsNone(self.status(bunnify=self.bunnify).problem)

    def test_a_missing_bunnify_is_a_problem(self) -> None:
        self.install()
        self._rebake(str(self.home / "gone" / "bunnify"))
        self.assertIn("no longer exists", self.status().problem or "")

    @unittest.skipIf(sys.platform == "win32", "Windows has no executable bit")
    def test_a_bunnify_that_is_not_executable_is_a_problem(self) -> None:
        self.install()
        self.bunnify.chmod(0o644)
        self.assertIn("not executable", self.status().problem or "")

    def test_a_bunnify_without_route_is_a_problem(self) -> None:
        self.install()
        self.tools.route_supported = False
        self.assertIn("no `bunnify route` command", self.status().problem or "")

    def test_a_failing_help_check_is_a_problem(self) -> None:
        self.install()
        self.tools.probe_exit = 3
        self.assertIn("failed its --help check (exit 3)", self.status().problem or "")

    def test_an_app_that_records_no_bunnify_is_a_problem(self) -> None:
        self.install()
        self._rebake(None)
        self.assertIn("does not record which bunnify", self.status().problem or "")

    def test_the_check_can_be_skipped_and_then_runs_nothing(self) -> None:
        self.install()
        self.tools.probes.clear()
        self.assertIsNone(self.status(check_bunnify=False).problem)
        self.assertEqual(self.tools.probes, [])

    def test_a_missing_app_has_no_problem_and_runs_nothing(self) -> None:
        self.assertIsNone(self.status().problem)
        self.assertEqual(self.tools.probes, [])

    def test_not_installed(self) -> None:
        status = self.status()
        self.assertFalse(status.installed)
        self.assertFalse(status.current)
        self.assertIsNone(status.bunnify)

    def test_installed_and_current(self) -> None:
        self.install()
        status = self.status(bunnify=self.bunnify)
        self.assertTrue(status.installed)
        self.assertTrue(status.current)
        self.assertEqual(status.bunnify, str(self.bunnify))

    def test_an_app_built_for_another_bunnify_is_stale(self) -> None:
        self.install()
        self.assertFalse(self.status(bunnify=self.home / "elsewhere").current)

    def test_an_app_from_an_older_build_is_stale(self) -> None:
        target = self.install()
        path = target / "Contents" / "Info.plist"
        info = self.info()
        info["BunnifyLinksVersion"] = HANDLER_VERSION - 1
        with path.open("wb") as handle:
            plistlib.dump(info, handle)
        self.assertFalse(self.status(bunnify=self.bunnify).current)

    def test_it_reports_whether_it_is_the_default_browser(self) -> None:
        self.install()
        for identifier, expected in (
            (BUNDLE_ID, True),
            (BUNDLE_ID.upper(), True),
            ("com.microsoft.edgemac", False),
            (None, False),
        ):
            with self.subTest(identifier):
                status = handler_status(
                    home=self.home,
                    default_id=lambda i=identifier: i,
                    check_bunnify=False,
                )
                self.assertIs(status.is_default, expected)

    def test_truncated_xml_in_the_info_plist_means_not_installed(self) -> None:
        target = self.install()
        (target / "Contents" / "Info.plist").write_text(
            '<?xml version="1.0"?><plist><dict><key>CFBundleName', encoding="utf-8"
        )
        self.assertFalse(self.status().installed)

    def test_an_unreadable_info_plist_means_not_installed(self) -> None:
        target = self.install()
        (target / "Contents" / "Info.plist").write_text("not a plist", encoding="utf-8")
        self.assertFalse(self.status().installed)


class _Clock:
    """A fake monotonic clock that moves only when something sleeps or is advanced."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class _Defaults:
    """A stand-in for Launch Services: which app each scheme goes to."""

    def __init__(self, **schemes: str | None) -> None:
        self.schemes: dict[str, str | None] = {"http": None, "https": None}
        self.schemes.update(schemes)
        self.switches = 0
        self.accepts = True

    def read(self, scheme: str) -> str | None:
        return self.schemes[scheme]

    def switch(self) -> bool:
        self.switches += 1
        if self.accepts:
            self.schemes = {"http": "com.apple.Safari", "https": "com.apple.Safari"}
        return True


class ReleaseDefaultBrowserTests(SimpleTestCase):
    def _release(self, defaults: _Defaults, *, safari: bool = True) -> str | None:
        clock = _Clock()
        return release_default_browser(
            default_id=defaults.read,
            set_default=defaults.switch,
            safari_present=lambda: safari,
            clock=clock.now,
            sleep=clock.sleep,
        )

    def test_not_the_default_is_untouched_and_silent(self) -> None:
        defaults = _Defaults(https="com.apple.Safari", http="com.apple.Safari")
        self.assertIsNone(self._release(defaults))
        self.assertEqual(defaults.switches, 0)

    def test_the_default_is_switched_to_safari_and_verified(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)
        message = self._release(defaults)
        self.assertEqual(defaults.switches, 1)
        self.assertEqual(message, "switched the default web browser back to Safari")

    def test_http_alone_counts_as_the_default(self) -> None:
        defaults = _Defaults(https="com.apple.Safari", http=BUNDLE_ID)
        self.assertIn("Safari", self._release(defaults) or "")
        self.assertEqual(defaults.switches, 1)

    def test_a_refused_switch_says_how_to_choose_by_hand(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)
        defaults.accepts = False
        message = self._release(defaults) or ""
        self.assertIn("still the default", message)
        self.assertIn("System Settings", message)

    def test_a_missing_safari_is_not_attempted(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        message = self._release(defaults, safari=False) or ""
        self.assertEqual(defaults.switches, 0)
        self.assertIn("Safari was not found", message)
        self.assertIn("System Settings", message)

    def test_it_waits_for_launch_services_to_record_the_switch(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        pauses: list[float] = []
        clock = _Clock()

        def sleep(seconds: float) -> None:
            pauses.append(seconds)
            clock.sleep(seconds)
            if len(pauses) == 2:  # it lands a moment after the call returns
                defaults.schemes["https"] = "com.apple.Safari"

        defaults.accepts = False
        message = release_default_browser(
            default_id=defaults.read,
            set_default=defaults.switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=sleep,
        )
        self.assertEqual(message, "switched the default web browser back to Safari")
        self.assertEqual(len(pauses), 2)

    def test_it_tells_the_person_to_answer_the_prompt_while_it_waits(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        defaults.accepts = False
        said: list[str] = []
        clock = _Clock()
        release_default_browser(
            default_id=defaults.read,
            set_default=defaults.switch,
            safari_present=lambda: True,
            say=said.append,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(len(said), 1)
        self.assertIn("confirm", said[0])
        # macOS asks once per scheme, so the person is told to expect two.
        self.assertIn("once for http and once for https", said[0])
        self.assertIn("up to two dialogs", said[0])
        self.assertIn("60 seconds", said[0])

    def test_one_answered_dialog_names_the_scheme_still_ours(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)

        def switch_only_http() -> bool:
            defaults.switches += 1
            defaults.schemes["http"] = "com.apple.Safari"  # https left unanswered
            return True

        clock = _Clock()
        message = (
            release_default_browser(
                default_id=defaults.read,
                set_default=switch_only_http,
                safari_present=lambda: True,
                clock=clock.now,
                sleep=clock.sleep,
            )
            or ""
        )
        self.assertIn("still the default web browser for https", message)
        self.assertNotIn("http and https", message)
        self.assertIn("System Settings", message)

    def test_no_answer_to_either_dialog_names_both_schemes(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)
        defaults.accepts = False
        clock = _Clock()
        message = (
            release_default_browser(
                default_id=defaults.read,
                set_default=defaults.switch,
                safari_present=lambda: True,
                clock=clock.now,
                sleep=clock.sleep,
            )
            or ""
        )
        self.assertIn("still the default web browser for http and https", message)

    def test_it_stays_silent_when_the_switch_lands_at_once(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        said: list[str] = []
        clock = _Clock()
        release_default_browser(
            default_id=defaults.read,
            set_default=defaults.switch,
            safari_present=lambda: True,
            say=said.append,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(said, [])

    def test_it_waits_up_to_the_settle_time_for_the_prompt(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        defaults.accepts = False
        clock = _Clock()
        release_default_browser(
            default_id=defaults.read,
            set_default=defaults.switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=clock.sleep,
            settle_s=60.0,
        )
        self.assertAlmostEqual(clock.t, 60.0)

    def test_slow_reads_cannot_stretch_the_wait(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        defaults.accepts = False
        clock = _Clock()

        def slow_read(scheme: str) -> str | None:
            clock.t += 1.0  # every read of the default costs a second
            return defaults.read(scheme)

        release_default_browser(
            default_id=slow_read,
            set_default=defaults.switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=clock.sleep,
            settle_s=60.0,
        )
        self.assertLess(clock.t, 70.0)

    def test_a_failed_request_does_not_wait_or_promise_a_prompt(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID)
        clock = _Clock()
        said: list[str] = []
        message = release_default_browser(
            default_id=defaults.read,
            set_default=lambda: False,
            safari_present=lambda: True,
            say=said.append,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(said, [])
        self.assertEqual(clock.t, 0.0)
        self.assertIn("request to switch it to Safari failed", message or "")
        self.assertIn("System Settings", message or "")

    def test_the_html_association_is_left_alone(self) -> None:
        with mock.patch(
            "app.url_handler_app._run_with_timeout", return_value=(0, "0,0")
        ) as run:
            set_default_browser()
        self.assertNotIn("public.html", run.call_args.args[0][-1])

    def test_unreadable_preferences_are_never_reported_as_safari(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)
        defaults.accepts = False
        clock = _Clock()

        def switch() -> bool:
            defaults.schemes = {"http": None, "https": None}  # nothing readable
            return True

        message = release_default_browser(
            default_id=defaults.read,
            set_default=switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertIn("Could not confirm", message or "")
        self.assertIn("System Settings", message or "")
        self.assertAlmostEqual(clock.t, 60.0)

    def test_another_browser_chosen_in_the_prompt_is_reported_as_that(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)

        def switch() -> bool:
            defaults.schemes = {
                "http": "com.google.chrome",
                "https": "com.google.chrome",
            }
            return True

        clock = _Clock()
        message = release_default_browser(
            default_id=defaults.read,
            set_default=switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertIn("no longer the default", message or "")
        self.assertIn("com.google.chrome", message or "")
        self.assertNotIn("Safari", message or "")

    def test_safari_on_one_scheme_and_no_entry_on_the_other_is_confirmed(self) -> None:
        defaults = _Defaults(https=BUNDLE_ID, http=BUNDLE_ID)

        def switch() -> bool:
            defaults.schemes = {"http": None, "https": "com.apple.Safari"}
            return True

        clock = _Clock()
        message = release_default_browser(
            default_id=defaults.read,
            set_default=switch,
            safari_present=lambda: True,
            clock=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(message, "switched the default web browser back to Safari")

    def test_the_real_reader_uses_the_given_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                release_default_browser(home=Path(tmp), safari_present=lambda: True)
            )


class SetDefaultBrowserTests(SimpleTestCase):
    def test_only_a_zero_status_is_success(self) -> None:
        for result, expected in (
            ((0, "0,0"), True),
            ((0, "0,-10814"), True),  # one scheme accepted: a prompt may follow
            ((0, "-10814,0"), True),
            ((0, "-10814,-10814"), False),
            ((1, "osascript: boom"), False),
            ((0, ""), False),
        ):
            with self.subTest(result=result):
                with mock.patch(
                    "app.url_handler_app._run_with_timeout", return_value=result
                ) as run:
                    self.assertEqual(set_default_browser(), expected)
                argv = run.call_args.args[0]
                self.assertEqual(argv[:3], ["/usr/bin/osascript", "-l", "JavaScript"])
                self.assertIn("com.apple.Safari", argv[-1])
                self.assertIn("LSSetDefaultHandlerForURLScheme", argv[-1])

    def test_the_call_itself_is_bounded(self) -> None:
        with mock.patch(
            "app.url_handler_app._run_with_timeout", return_value=(0, "0,0")
        ) as run:
            set_default_browser()
        self.assertLessEqual(run.call_args.args[1], 30)


class SafariInstalledTests(SimpleTestCase):
    def test_any_known_location_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            present = Path(tmp) / "Safari.app"
            present.mkdir()
            self.assertTrue(safari_installed((Path(tmp) / "gone.app", present)))
            self.assertFalse(safari_installed((Path(tmp) / "gone.app",)))


class AppEnvironmentTests(SimpleTestCase):
    def test_an_app_that_predates_the_record_uses_this_processs_environment(
        self,
    ) -> None:
        from app.url_handler_app import app_environment

        self.assertIsNone(app_environment(None))

    def test_only_the_recorded_overrides_reach_the_app(self) -> None:
        from app.url_handler_app import app_environment

        with mock.patch.dict(
            "os.environ",
            {"BUNNIFY_HOST": "login-agent", "XDG_DATA_HOME": "/x", "PATH": "/bin"},
            clear=True,
        ):
            environ = app_environment({"BUNNIFY_HOST": "work"})
        self.assertEqual(environ, {"PATH": "/bin", "BUNNIFY_HOST": "work"})

    def test_an_empty_record_drops_every_override_of_this_process(self) -> None:
        from app.url_handler_app import app_environment

        with mock.patch.dict(
            "os.environ", {"BUNNIFY_HOST": "login-agent", "PATH": "/bin"}, clear=True
        ):
            self.assertEqual(app_environment({}), {"PATH": "/bin"})
