"""Tests for the doctor check model and the Bunnify Links checks."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from app.doctor_checks import (
    LINKS_INSTALL_FIX,
    Check,
    links_checks,
    overall_ok,
    render_checks,
    run_links_checks,
)
from app.theme import Theme
from app.url_handler_app import HandlerStatus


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
    def _checks(self, status: HandlerStatus, run=_run_ok, log: str | None = None):  # noqa: ANN001
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bunnify-links.log"
            if log is not None:
                log_path.write_text(log, encoding="utf-8")
            return links_checks(status=status, run=run, log_path=log_path)

    def test_not_installed_is_not_applicable_and_not_a_failure(self) -> None:
        checks = self._checks(_status(installed=False))
        self.assertEqual([c.id for c in checks], ["links_app"])
        self.assertEqual(checks[0].state, "n/a")
        self.assertEqual(checks[0].fix, LINKS_INSTALL_FIX)
        self.assertTrue(overall_ok(checks))

    def test_a_healthy_install_passes_every_check(self) -> None:
        checks = self._checks(_status())
        self.assertEqual({c.state for c in checks}, {"ok"})
        self.assertEqual(
            [c.id for c in checks],
            [
                "links_app",
                "links_version",
                "links_signature",
                "links_bunnify",
                "links_route",
                "links_default_browser",
                "links_log",
            ],
        )
        self.assertTrue(overall_ok(checks))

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
                "https://example.com/",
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
                "https://example.com/",
            ],
        )

    def test_an_app_without_the_env_record_is_probed_in_this_shell(self) -> None:
        check = _by_id(self._checks(_status(route_env=None)))["links_route"]
        self.assertEqual(check.state, "ok")
        self.assertIn("probed in this shell's environment", check.detail)

    def test_not_the_default_browser_and_an_old_handler_are_warnings(self) -> None:
        checks = self._checks(_status(is_default=False, current=False))
        by_id = _by_id(checks)
        self.assertEqual(by_id["links_default_browser"].state, "warn")
        self.assertIn("Default web browser", by_id["links_default_browser"].fix or "")
        self.assertEqual(by_id["links_version"].state, "warn")
        self.assertTrue(overall_ok(checks))

    def test_recent_log_errors_warn_and_old_ones_do_not(self) -> None:
        recent = self._checks(_status(), log="fine\nopen failed: ERROR no browser\n")
        self.assertEqual(_by_id(recent)["links_log"].state, "warn")
        self.assertIn("ERROR no browser", _by_id(recent)["links_log"].detail)
        old = "ERROR long ago\n" + "ok\n" * 30
        self.assertEqual(
            _by_id(self._checks(_status(), log=old))["links_log"].state, "ok"
        )
        self.assertEqual(
            _by_id(self._checks(_status(), log=None))["links_log"].state, "ok"
        )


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
