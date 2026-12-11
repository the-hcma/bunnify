"""Tests for the doctor check model and the Bunnify Links checks."""

from __future__ import annotations

import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from app.browsers import BrowserSpec
from app.doctor_checks import (
    LINKS_INSTALL_FIX,
    LINKS_ROUTE_PROBE_URL,
    Check,
    _browser_profile_count,
    _fallback_check,
    _log_check,
    _unmatched_probe_url,
    links_checks,
    overall_ok,
    render_checks,
    run_links_checks,
)
from app.theme import Theme
from app.url_handler_app import BUNDLE_ID, HandlerStatus


def _status(**overrides: object) -> HandlerStatus:
    values: dict[str, object] = {
        "path": Path("/Applications/Bunnify Links.app"),
        "installed": True,
        "current": True,
        "is_default": True,
        "bunnify": "/home/me/.local/bin/bunnify",
        "problem": None,
    }
    values.update(overrides)
    return HandlerStatus(**values)  # type: ignore[arg-type]


def _run_ok(argv):  # noqa: ANN001
    if "route" in argv:
        return 0, "browser: edge (Work)"
    return 0, ""


def _by_id(checks: list[Check]) -> dict[str, Check]:
    return {check.id: check for check in checks}


class LinksChecksTests(SimpleTestCase):
    def _absent(self) -> HandlerStatus:
        """A not-installed status whose path certainly does not exist.

        The default path is a real location, so a machine with the app
        installed would take the broken-bundle branch instead.
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return _status(installed=False, path=Path(tmp.name) / "Bunnify Links.app")

    def _checks(
        self,
        status: HandlerStatus,
        run=_run_ok,  # noqa: ANN001
        log: str | None = None,
        http_default: str | None = BUNDLE_ID,
        https_default: str | None = BUNDLE_ID,
        watch_enabled: bool | None = True,
        rules: list | None = None,
        has_default: bool = True,
        profile_count=lambda: None,  # noqa: ANN001 - never read the real browsers
        profile_facts=lambda: {},  # noqa: ANN001
    ):
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bunnify-links.log"
            if log is not None:
                log_path.write_text(log, encoding="utf-8")
            # Never read the developer's real url_rules.
            default = BrowserSpec(app="edge") if has_default else None
            with (
                patch("app.url_router.load_url_rules", return_value=rules or []),
                patch("app.browser_default.load_default_browser", return_value=default),
                patch("app.browser_launch.find_installed_app", return_value="/A/x.app"),
            ):
                return links_checks(
                    status=status,
                    run=run,
                    log_path=log_path,
                    http_default_id=lambda: http_default,
                    https_default_id=lambda: https_default,
                    watch_enabled=(
                        None if watch_enabled is None else lambda: watch_enabled
                    ),
                    profile_count=profile_count,
                    profile_facts=profile_facts,
                    current_env={},  # never this shell's real overrides
                )

    def test_not_installed_is_not_applicable_and_not_a_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            absent = Path(tmp) / "Bunnify Links.app"
            checks = self._checks(_status(installed=False, path=absent))
        self.assertEqual([c.id for c in checks], ["links_app"])
        self.assertEqual(checks[0].state, "n/a")
        self.assertEqual(checks[0].fix, LINKS_INSTALL_FIX)
        self.assertTrue(overall_ok(checks))

    def test_a_healthy_install_passes_every_check(self) -> None:
        checks = self._checks(_status(route_env={}))
        self.assertEqual({c.state for c in checks}, {"ok"})
        self.assertEqual(
            [c.id for c in checks],
            [
                "links_app",
                "links_version",
                "links_signature",
                "links_bunnify",
                "links_route",
                "links_fallback",
                "links_profiles",
                "links_profile_cache",
                "links_env",
                "links_profile_access",
                "links_default_browser",
                "links_default_browser_watch",
                "links_log",
            ],
        )
        self.assertTrue(overall_ok(checks))

    def test_several_profiles_turn_the_absent_note_into_an_offer(self) -> None:
        checks = self._checks(self._absent(), profile_count=lambda: 3)
        self.assertEqual([c.id for c in checks], ["links_app"])
        self.assertEqual(checks[0].state, "n/a")
        self.assertIn("3 browser profiles found", checks[0].detail)
        self.assertIn("url_rules", checks[0].detail)
        self.assertIn(LINKS_INSTALL_FIX, checks[0].detail)
        # An offer is advice: it changes neither the verdict nor the exit code.
        self.assertTrue(overall_ok(checks))
        lines: list[str] = []
        render_checks(checks, print_fn=lines.append, theme=Theme(enabled=False))
        self.assertEqual(lines[-1], "Overall: ok")

    def test_no_offer_with_one_profile_none_or_an_unknown_count(self) -> None:
        for count in (0, 1, None):
            with self.subTest(count=count):
                checks = self._checks(
                    self._absent(), profile_count=lambda count=count: count
                )
                self.assertEqual(checks[0].detail, "not installed (optional)")

    def test_an_installed_app_is_unchanged_by_the_profile_count(self) -> None:
        plain = self._checks(_status())
        many = self._checks(_status(), profile_count=lambda: 5)
        self.assertEqual(plain, many)

    def test_a_broken_bundle_is_not_offered_an_install(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "Bunnify Links.app"
            app.mkdir()
            checks = self._checks(
                _status(installed=False, path=app), profile_count=lambda: 4
            )
        self.assertEqual(checks[0].state, "FAIL")
        self.assertNotIn("browser profiles found", checks[0].detail)

    def test_an_unreadable_count_is_never_read_for_an_installed_app(self) -> None:
        def boom() -> int:
            raise AssertionError("the profile list must not be read")

        self._checks(_status(), profile_count=boom)

    def test_an_unusable_bunnify_fails_and_skips_the_route_check(self) -> None:
        checks = _by_id(
            self._checks(_status(problem="the bunnify it runs no longer exists: /x"))
        )
        self.assertEqual(checks["links_bunnify"].state, "FAIL")
        self.assertIn("every clicked link would fail", checks["links_bunnify"].detail)
        self.assertEqual(checks["links_bunnify"].fix, LINKS_INSTALL_FIX)
        self.assertEqual(checks["links_route"].state, "skip")

    def test_a_bad_signature_fails(self) -> None:
        def run(argv):  # noqa: ANN001
            if "--verify" in argv:
                return 1, "a sealed resource is missing or invalid"
            return _run_ok(argv)

        check = _by_id(self._checks(_status(), run=run))["links_signature"]
        self.assertEqual(check.state, "FAIL")
        self.assertIn("sealed resource", check.detail)

    def test_the_signature_reason_is_not_the_architecture_note(self) -> None:
        app = _status().path  # a Path, so separators match on every platform

        def run(argv):  # noqa: ANN001
            if "--verify" in argv:
                return 1, (
                    f"{app}: invalid Info.plist (plist or signature have been "
                    "modified)\nIn architecture: arm64"
                )
            return _run_ok(argv)

        check = _by_id(self._checks(_status(), run=run))["links_signature"]
        self.assertEqual(check.state, "FAIL")
        self.assertEqual(
            check.detail, "invalid Info.plist (plist or signature have been modified)"
        )
        self.assertEqual(check.fix, LINKS_INSTALL_FIX)

    def test_a_signature_failure_with_no_reason_names_the_exit_code(self) -> None:
        def run(argv):  # noqa: ANN001
            if "--verify" in argv:
                return 3, "In architecture: arm64\n\n"
            return _run_ok(argv)

        check = _by_id(self._checks(_status(), run=run))["links_signature"]
        self.assertEqual(check.detail, "codesign exited 3")

    def test_a_route_that_cannot_resolve_fails_with_the_reason(self) -> None:
        def run(argv):  # noqa: ANN001
            if "route" in argv:
                return 1, "error: no default browser is set"
            return _run_ok(argv)

        check = _by_id(self._checks(_status(), run=run))["links_route"]
        self.assertEqual(check.state, "FAIL")
        self.assertIn("no default browser is set", check.detail)
        self.assertIn("bunnify browsers default", check.fix or "")

    def test_the_route_probe_runs_the_apps_own_bunnify(self) -> None:
        seen: list[list[str]] = []

        def run(argv):  # noqa: ANN001
            seen.append(list(argv))
            return _run_ok(argv)

        self._checks(_status(), run=run)
        self.assertIn(
            [
                "/home/me/.local/bin/bunnify",
                "route",
                "--dry-run",
                "https://bunnify-doctor-probe.invalid/",
            ],
            seen,
        )

    def test_the_probe_sets_the_baked_env_and_unsets_the_rest(self) -> None:
        seen: list[list[str]] = []

        def run(argv):  # noqa: ANN001
            seen.append(list(argv))
            return _run_ok(argv)

        self._checks(_status(route_env={"XDG_CONFIG_HOME": "/cfg"}), run=run)
        probe = next(argv for argv in seen if "route" in argv)
        self.assertEqual(probe[0], "/usr/bin/env")
        self.assertEqual(
            probe[probe.index("XDG_CONFIG_HOME=/cfg")], "XDG_CONFIG_HOME=/cfg"
        )
        for var in ("BUNNIFY_DATA_DIR", "BUNNIFY_HOST", "XDG_DATA_HOME"):
            index = probe.index(var)
            self.assertEqual(probe[index - 1], "-u")
        self.assertNotIn(
            "XDG_CONFIG_HOME", probe[: probe.index("XDG_CONFIG_HOME=/cfg")]
        )
        self.assertEqual(
            probe[-4:],
            [
                "/home/me/.local/bin/bunnify",
                "route",
                "--dry-run",
                "https://bunnify-doctor-probe.invalid/",
            ],
        )

    def test_an_app_without_the_env_record_is_probed_in_this_shell(self) -> None:
        check = _by_id(self._checks(_status(route_env=None)))["links_route"]
        self.assertEqual(check.state, "ok")
        self.assertIn("probed in this shell's environment", check.detail)

    def test_not_the_default_browser_and_an_old_handler_are_warnings(self) -> None:
        checks = self._checks(
            _status(is_default=False, current=False),
            https_default="com.apple.Safari",
        )
        by_id = _by_id(checks)
        self.assertEqual(by_id["links_default_browser"].state, "warn")
        self.assertIn("Default web browser", by_id["links_default_browser"].fix or "")
        self.assertEqual(by_id["links_version"].state, "warn")
        self.assertTrue(overall_ok(checks))

    def test_a_default_restored_during_the_probes_is_not_reported_as_lost(
        self,
    ) -> None:
        # The app probe saw "not the default", but the handlers read afterwards
        # are Bunnify Links for both schemes: the verdict follows what was read.
        check = _by_id(self._checks(_status(is_default=False)))["links_default_browser"]
        self.assertEqual(check.state, "ok")
        self.assertNotIn("skip url_rules", check.detail)

    def test_a_default_lost_during_the_probes_is_not_reported_as_ok(self) -> None:
        # The app probe saw Bunnify Links as the default for both schemes, but
        # https was taken over before the handlers were read again.
        check = _by_id(
            self._checks(_status(is_default=True), https_default="com.apple.Safari")
        )["links_default_browser"]
        self.assertEqual(check.state, "warn")
        self.assertIn("https -> com.apple.Safari", check.detail)

    def test_any_recent_log_record_is_a_failure_warning(self) -> None:
        # The app writes the log only from its error handler, and a failure
        # message need not contain the word "error".
        checks = self._checks(
            _status(), log="/bin/sh: /gone/bunnify: No such file or directory\n"
        )
        check = _by_id(checks)["links_log"]
        self.assertEqual(check.state, "warn")
        self.assertIn("No such file or directory", check.detail)

    def test_an_empty_or_missing_log_is_fine(self) -> None:
        self.assertEqual(
            _by_id(self._checks(_status(), log=""))["links_log"].state, "ok"
        )
        missing = _by_id(self._checks(_status(), log=None))["links_log"]
        self.assertEqual((missing.state, missing.detail), ("ok", "no log yet"))

    def test_an_unreadable_log_is_a_warning_not_a_clean_bill(self) -> None:
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bunnify-links.log"
            log_path.write_text("x\n", encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                check = _log_check(log_path)
        self.assertEqual(check.state, "warn")
        self.assertIn("denied", check.detail)

    def test_an_old_log_is_history_not_a_warning(self) -> None:
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bunnify-links.log"
            log_path.write_text("some old failure\n", encoding="utf-8")
            long_ago = time.time() - 30 * 24 * 60 * 60
            os.utime(log_path, (long_ago, long_ago))
            check = _log_check(log_path)
        self.assertEqual(check.state, "ok")
        self.assertIn("none in the last 7 days", check.detail)

    def test_a_broken_bundle_is_a_failure_not_an_absence(self) -> None:
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "Bunnify Links.app"
            app.mkdir()
            checks = self._checks(_status(installed=False, path=app))
        self.assertEqual([c.id for c in checks], ["links_app"])
        self.assertEqual(checks[0].state, "FAIL")
        self.assertIn("Info.plist cannot be read", checks[0].detail)
        self.assertFalse(overall_ok(checks))

    def test_http_must_go_to_bunnify_links_too(self) -> None:
        check = _by_id(self._checks(_status(), http_default="com.apple.safari"))[
            "links_default_browser"
        ]
        self.assertEqual(check.state, "warn")
        self.assertIn("http goes to com.apple.safari", check.detail)
        neither = _by_id(self._checks(_status(is_default=False), http_default=None))[
            "links_default_browser"
        ]
        self.assertEqual(neither.state, "warn")

    def test_a_mismatch_reports_the_current_handlers(self) -> None:
        check = _by_id(
            self._checks(
                _status(is_default=False),
                http_default=None,
                https_default="com.microsoft.edgemac",
            )
        )["links_default_browser"]
        self.assertEqual(check.state, "warn")
        self.assertIn(
            "now: http -> the system default, https -> com.microsoft.edgemac",
            check.detail,
        )

    def test_the_default_browser_check_is_reported_on_or_off(self) -> None:
        on = _by_id(self._checks(_status(), watch_enabled=True))[
            "links_default_browser_watch"
        ]
        self.assertEqual(on.state, "ok")
        self.assertIn("a running Spotty Bunny asks at login and daily", on.detail)
        off = _by_id(self._checks(_status(), watch_enabled=False))[
            "links_default_browser_watch"
        ]
        self.assertEqual(off.state, "skip")
        self.assertIn("default_browser_check = false", off.detail)

    def test_the_check_setting_is_read_with_the_links_apps_recorded_environment(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "bunnify" / "config.toml"
            config.parent.mkdir()
            config.write_text(
                "[hosts.box]\ndefault_browser_check = false\n", encoding="utf-8"
            )
            recorded = {"BUNNIFY_HOST": "box", "XDG_CONFIG_HOME": tmp}
            off = _by_id(self._checks(_status(route_env=recorded), watch_enabled=None))[
                "links_default_browser_watch"
            ]
            elsewhere = {"BUNNIFY_HOST": "other", "XDG_CONFIG_HOME": tmp}
            on = _by_id(self._checks(_status(route_env=elsewhere), watch_enabled=None))[
                "links_default_browser_watch"
            ]
        self.assertEqual(off.state, "skip")
        self.assertEqual(on.state, "ok")


class FallbackCheckTests(SimpleTestCase):
    def _fallback(self, *, default, rules=None, env=None, installed="/A/x.app"):  # noqa: ANN001
        with (
            patch("app.url_router.load_url_rules", return_value=rules or []),
            patch("app.browser_default.load_default_browser", return_value=default),
            patch(
                "app.browser_launch.find_installed_app",
                return_value=installed,
            ),
        ):
            return _fallback_check(env)

    def _rule(self, match: str, app: str | None = "edge"):
        from app.url_router import UrlRule

        return UrlRule(match=match, spec=BrowserSpec(app=app, profile="Work"))

    def test_a_pinned_catch_all_is_not_blocked_by_an_invalid_default(self) -> None:
        from app.browser_launch import BrowserLaunchError

        with (
            patch("app.url_router.load_url_rules", return_value=[self._rule("*")]),
            patch(
                "app.browser_default.load_default_browser",
                side_effect=BrowserLaunchError("bad default"),
            ),
        ):
            check = _fallback_check(None)
        self.assertEqual(check.state, "ok")

    def test_a_profile_only_catch_all_still_needs_a_default(self) -> None:
        check = self._fallback(default=None, rules=[self._rule("*", app=None)])
        self.assertEqual(check.state, "FAIL")

    def test_a_profile_only_rule_before_the_catch_all_still_needs_a_default(
        self,
    ) -> None:
        rules = [self._rule("*/", app=None), self._rule("*")]
        self.assertEqual(self._fallback(default=None, rules=rules).state, "FAIL")

    def test_a_default_browser_that_is_not_installed_fails(self) -> None:
        check = self._fallback(default=BrowserSpec(app="edge"), installed=None)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("not installed", check.detail)

    def test_a_double_star_catch_all_waives_the_fallback(self) -> None:
        self.assertEqual(
            self._fallback(default=None, rules=[self._rule("**")]).state, "ok"
        )

    def test_a_profile_only_rule_ahead_of_a_pinned_catch_all_fails(self) -> None:
        rules = [self._rule("*.corp/*", app=None), self._rule("*")]
        check = self._fallback(default=None, rules=rules)
        self.assertEqual(check.state, "FAIL")

    def test_a_set_default_browser_is_ok(self) -> None:
        check = self._fallback(default=BrowserSpec(app="chrome", profile="Work"))
        self.assertEqual((check.state, check.detail), ("ok", "chrome (Work)"))

    def test_no_default_fails_even_when_a_rule_covers_part_of_the_links(self) -> None:
        # "*/" matches the probe links but not https://host/docs.
        check = self._fallback(default=None, rules=[self._rule("*/")])
        self.assertEqual(check.state, "FAIL")
        self.assertIn("default_browser is not set", check.detail)
        self.assertEqual(check.fix, "bunnify browsers default")

    def test_only_a_bare_star_rule_waives_the_fallback(self) -> None:
        check = self._fallback(default=None, rules=[self._rule("*")])
        self.assertEqual(check.state, "ok")
        self.assertIn("routes every link", check.detail)

    def test_rules_after_the_catch_all_are_never_reached(self) -> None:
        rules = [self._rule("*"), self._rule("x/*", app=None)]
        self.assertEqual(self._fallback(default=None, rules=rules).state, "ok")

    def test_a_default_naming_only_a_profile_fails(self) -> None:
        check = self._fallback(default=BrowserSpec(app=None, profile="Work"))
        self.assertEqual(check.state, "FAIL")
        self.assertIn("names a profile but no browser", check.detail)

    def test_an_unreadable_config_fails_with_the_reason(self) -> None:
        from app.browser_launch import BrowserLaunchError

        with patch(
            "app.url_router.load_url_rules", side_effect=BrowserLaunchError("bad toml")
        ):
            check = _fallback_check(None)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("bad toml", check.detail)

    def test_the_config_is_read_with_the_apps_recorded_environment(self) -> None:
        with (
            patch("app.url_router.load_url_rules", return_value=[]) as rules,
            patch(
                "app.browser_default.load_default_browser",
                return_value=BrowserSpec(app="edge"),
            ) as default,
            patch("app.browser_launch.find_installed_app", return_value="/A/x.app"),
        ):
            _fallback_check({"BUNNIFY_HOST": "box"})
        self.assertEqual(rules.call_args.kwargs["environ"]["BUNNIFY_HOST"], "box")
        self.assertEqual(default.call_args.kwargs["environ"]["BUNNIFY_HOST"], "box")


class UnreadableConfigProfileChecksTests(SimpleTestCase):
    def test_the_checks_that_need_no_config_still_run(self) -> None:
        from app.browser_launch import BrowserLaunchError
        from app.doctor_checks import _profile_checks

        with patch(
            "app.url_router.load_url_rules", side_effect=BrowserLaunchError("bad toml")
        ):
            checks = _profile_checks(
                {"XDG_CONFIG_HOME": "/app"},
                home=None,
                facts=lambda: {},
                current_env={"XDG_CONFIG_HOME": "/shell"},
            )
        by_id = _by_id(checks)
        self.assertEqual(
            list(by_id),
            [
                "links_profiles",
                "links_profile_cache",
                "links_env",
                "links_profile_access",
            ],
        )
        self.assertEqual(by_id["links_profiles"].state, "skip")
        self.assertIn("bad toml", by_id["links_profiles"].detail)
        self.assertEqual(by_id["links_profile_cache"].state, "skip")
        # The environment difference is the likely cause: it must still show.
        self.assertEqual(by_id["links_env"].state, "warn")
        self.assertIn("XDG_CONFIG_HOME", by_id["links_env"].detail)


class DefaultBrowserUnreadableTests(SimpleTestCase):
    def test_explicit_profiles_are_still_checked_and_borrowing_ones_flagged(
        self,
    ) -> None:
        from app.browser_launch import BrowserLaunchError
        from app.doctor_checks import _profile_checks
        from app.doctor_profiles import BrowserFacts
        from app.url_router import UrlRule

        rules = [
            UrlRule("*://a/*", BrowserSpec(app="edge", profile="Ghost")),
            UrlRule("*://b/*", BrowserSpec(profile="Other")),
        ]
        facts = {
            "edge": BrowserFacts(
                app="edge", access="read", live={}, cache={}, reason=""
            )
        }
        with (
            patch("app.url_router.load_url_rules", return_value=rules),
            patch(
                "app.browser_default.load_default_browser",
                side_effect=BrowserLaunchError("bad default"),
            ),
        ):
            checks = _profile_checks({}, home=None, facts=lambda: facts, current_env={})
        profiles = _by_id(checks)["links_profiles"]
        self.assertEqual(profiles.state, "FAIL")
        self.assertIn("Ghost", profiles.detail)
        self.assertIn("unverified", profiles.detail)
        self.assertIn("bad default", profiles.detail)

    def test_a_clean_result_becomes_a_warning_naming_the_unverified_part(
        self,
    ) -> None:
        from app.browser_launch import BrowserLaunchError
        from app.doctor_checks import _profile_checks

        with (
            patch("app.url_router.load_url_rules", return_value=[]),
            patch(
                "app.browser_default.load_default_browser",
                side_effect=BrowserLaunchError("bad default"),
            ),
        ):
            checks = _profile_checks({}, home=None, facts=lambda: {}, current_env={})
        profiles = _by_id(checks)["links_profiles"]
        self.assertEqual(profiles.state, "warn")
        self.assertIn("unverified", profiles.detail)


class ProfileFactsBeforeRouteProbeTests(SimpleTestCase):
    def test_facts_are_read_before_the_route_probe_but_listed_after_it(self) -> None:
        order: list[str] = []

        def facts():  # noqa: ANN202
            order.append("facts")
            return {}

        def run(argv):  # noqa: ANN001, ANN202
            if "route" in argv:  # the signature check also runs a command
                order.append("probe")
            return _run_ok(argv)

        with TemporaryDirectory() as tmp:
            with (
                patch("app.url_router.load_url_rules", return_value=[]),
                patch("app.browser_default.load_default_browser", return_value=None),
            ):
                checks = links_checks(
                    status=_status(route_env={}),
                    run=run,
                    log_path=Path(tmp) / "none.log",
                    http_default_id=lambda: BUNDLE_ID,
                    https_default_id=lambda: BUNDLE_ID,
                    watch_enabled=lambda: True,
                    profile_count=lambda: None,
                    profile_facts=facts,
                    current_env={},
                )
        self.assertLess(order.index("facts"), order.index("probe"))
        ids = [c.id for c in checks]
        self.assertLess(ids.index("links_route"), ids.index("links_profiles"))


class ProfileCachePathTests(SimpleTestCase):
    """The remembered list is read from the app's data directory, not the shell's."""

    def _cache_path(self, env, shell):  # noqa: ANN001
        from app.doctor_checks import _profile_checks

        seen: dict[str, Path] = {}

        def fake(*, cache_path, home=None, **_kwargs):  # noqa: ANN001
            seen["path"] = cache_path
            return {}

        with (
            patch.dict("os.environ", shell, clear=False),
            patch("app.url_router.load_url_rules", return_value=[]),
            patch("app.browser_default.load_default_browser", return_value=None),
            patch("app.doctor_profiles.gather_facts", fake),
        ):
            _profile_checks(env, home=None, facts=None, current_env={})
        return seen["path"]

    def test_the_apps_bunnify_data_dir_wins_over_the_shells(self) -> None:
        path = self._cache_path(
            {"BUNNIFY_DATA_DIR": "/app/data"}, {"BUNNIFY_DATA_DIR": "/shell/data"}
        )
        self.assertEqual(path, Path("/app/data") / "browser-profiles.json")

    def test_the_apps_xdg_data_home_is_used_and_the_shells_is_not(self) -> None:
        path = self._cache_path(
            {"XDG_DATA_HOME": "/app/xdg"},
            {"XDG_DATA_HOME": "/shell/xdg", "BUNNIFY_DATA_DIR": ""},
        )
        self.assertEqual(path, Path("/app/xdg") / "bunnify" / "browser-profiles.json")

    def test_an_override_only_the_shell_has_is_not_the_apps(self) -> None:
        path = self._cache_path({}, {"BUNNIFY_DATA_DIR": "/shell/data"})
        self.assertNotEqual(path.parent, Path("/shell/data"))


class BrowserProfileCountTests(SimpleTestCase):
    def _count(self, found, errors=(), raises=None):  # noqa: ANN001
        def fake(*, home=None, on_error=None):  # noqa: ANN001
            if raises is not None:
                raise raises
            for error in errors:
                if on_error is not None:
                    on_error(error)
            return found

        with patch("app.browser_launch.installed_browser_profiles", fake):
            return _browser_profile_count(None)

    def _profiles(self, n: int) -> list[object]:
        return [object() for _ in range(n)]

    def test_profiles_are_counted_across_browsers(self) -> None:
        found = {"edge": self._profiles(2), "chrome": self._profiles(1)}
        self.assertEqual(self._count(found), 3)

    def test_a_small_total_is_exact_when_nothing_failed(self) -> None:
        self.assertEqual(self._count({"edge": self._profiles(1)}), 1)
        self.assertEqual(self._count({}), 0)

    def test_a_small_total_is_unknown_when_a_browser_could_not_be_read(self) -> None:
        from app.browser_launch import BrowserLaunchError

        err = BrowserLaunchError("denied")
        self.assertIsNone(self._count({"edge": self._profiles(1)}, errors=[err]))
        self.assertIsNone(self._count({}, errors=[err]))

    def test_a_total_above_one_is_certain_even_with_a_failed_browser(self) -> None:
        from app.browser_launch import BrowserLaunchError

        found = {"edge": self._profiles(2)}
        err = BrowserLaunchError("chrome denied")
        self.assertEqual(self._count(found, errors=[err]), 2)

    def test_no_readable_browser_at_all_is_unknown(self) -> None:
        from app.browser_launch import BrowserLaunchError

        self.assertIsNone(self._count({}, raises=BrowserLaunchError("denied")))


class UnmatchedProbeTests(SimpleTestCase):
    def _url(self, rules, env=None):  # noqa: ANN001
        with patch("app.url_router.load_url_rules", return_value=rules) as load:
            return _unmatched_probe_url(env), load

    def _rule(self, match: str):
        from app.browsers import BrowserSpec
        from app.url_router import UrlRule

        return UrlRule(match=match, spec=BrowserSpec(app="edge"))

    def test_with_no_rules_the_first_host_is_used(self) -> None:
        url, _load = self._url([])
        self.assertEqual(url, "https://bunnify-doctor-probe.invalid/")

    def test_a_host_a_rule_matches_is_skipped(self) -> None:
        url, _load = self._url([self._rule("bunnify-doctor-probe.invalid/*")])
        self.assertEqual(url, "https://bunnify-doctor-probe.example.test/")

    def test_a_catch_all_rule_leaves_no_unmatched_link(self) -> None:
        url, _load = self._url([self._rule("*")])
        self.assertEqual(url, LINKS_ROUTE_PROBE_URL)

    def test_unreadable_rules_fall_back_to_the_default_probe(self) -> None:
        from app.browser_launch import BrowserLaunchError

        with patch(
            "app.url_router.load_url_rules", side_effect=BrowserLaunchError("x")
        ):
            self.assertEqual(_unmatched_probe_url(None), LINKS_ROUTE_PROBE_URL)

    def test_rules_are_read_with_the_apps_recorded_environment(self) -> None:
        with patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": "/shell", "HOME_KEEP": "1"}, clear=False
        ):
            _url, load = self._url([], env={"BUNNIFY_HOST": "box"})
        environ = load.call_args.kwargs["environ"]
        self.assertEqual(environ["BUNNIFY_HOST"], "box")
        self.assertNotIn("XDG_CONFIG_HOME", environ)
        self.assertEqual(environ["HOME_KEEP"], "1")


class RenderChecksTests(SimpleTestCase):
    def _render(self, checks: list[Check]) -> list[str]:
        lines: list[str] = []
        render_checks(checks, print_fn=lines.append, theme=Theme(enabled=False))
        return lines

    def test_failures_name_themselves_and_print_their_fix(self) -> None:
        lines = self._render(
            [
                Check("a", "first", "ok", "fine"),
                Check("b", "second", "FAIL", "broken", "run the fix"),
            ]
        )
        self.assertIn("[ok] a: first - fine", lines)
        self.assertIn("[FAIL] b: second - broken", lines)
        self.assertIn("      fix: run the fix", lines)
        self.assertEqual(lines[-1], "Overall: FAIL (b)")

    def test_warnings_keep_the_verdict_ok_but_are_listed(self) -> None:
        lines = self._render([Check("w", "warned", "warn", "hmm", "do it")])
        self.assertEqual(lines[-1], "Overall: ok (warnings: w)")

    def test_a_fix_is_not_printed_for_ok_or_n_a(self) -> None:
        lines = self._render([Check("n", "absent", "n/a", "none", "install it")])
        self.assertFalse(any("fix:" in line for line in lines))
        self.assertEqual(lines[-1], "Overall: ok")


class RunLinksChecksTests(SimpleTestCase):
    def test_off_macos_it_says_so_and_passes(self) -> None:
        lines: list[str] = []
        with patch("app.doctor_checks.sys.platform", "linux"):
            code = run_links_checks(print_fn=lines.append, theme=Theme(enabled=False))
        self.assertEqual(code, 0)
        self.assertIn("only available on macOS", "\n".join(lines))

    def test_a_failing_check_makes_the_exit_code_one(self) -> None:
        for state, expected in (("FAIL", 1), ("warn", 0)):
            with (
                self.subTest(state=state),
                patch("app.doctor_checks.sys.platform", "darwin"),
                patch(
                    "app.doctor_checks.links_checks",
                    return_value=[Check("x", "thing", state, "d")],  # type: ignore[list-item]
                ),
            ):
                code = run_links_checks(
                    print_fn=lambda _l: None, theme=Theme(enabled=False)
                )
            self.assertEqual(code, expected)
