"""Tests for ``[[url_rules]]`` and ``bunnify route``."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from django.test import SimpleTestCase

from app.browser_launch import (
    BrowserLaunchError,
    LaunchPlan,
    ProfileInfo,
    launch,
    plan_launch,
)
from app.browser_spec import BrowserSpec
from app.cli import main
from app.config import ConfigParseError, read_scoped_config_tables
from app.theme import Theme
from app.url_router import (
    UrlRule,
    load_url_rules,
    match_url_rule,
    resolve_route,
    run_route,
)

COLORS = Theme(enabled=False)
COMMONS = "hcma @ BRK Commons"
HOST = "test-host"
TECH = "hcma @ BRK Tech"

BRK_RULES = f"""
[[url_rules]]
match = "github.com/brk-tech-*"
profile = "{COMMONS}"

[[url_rules]]
match = "github.com/enterprises/brk-tech*"
browser = "edge"
profile = "{COMMONS}"
"""
EDGE_DEFAULT = f'default_browser = "edge"\ndefault_browser_profile = "{TECH}"\n'

_host_patch = patch("app.config._system_host_label", return_value=HOST)
# A developer's own BUNNIFY_HOST must not override the host these tests assume.
_env_patch = patch.dict(os.environ)
_data_dir: tempfile.TemporaryDirectory[str] | None = None


def setUpModule() -> None:  # noqa: N802 - unittest hook
    _env_patch.start()
    os.environ.pop("BUNNIFY_HOST", None)
    # Planning remembers profile names; never into a developer's real data dir.
    # Created here, not at import: parallel test workers fork after import and
    # each must own its directory.
    global _data_dir
    _data_dir = tempfile.TemporaryDirectory()
    os.environ["BUNNIFY_DATA_DIR"] = _data_dir.name
    _host_patch.start()


def tearDownModule() -> None:  # noqa: N802 - unittest hook
    if _data_dir is not None:
        _data_dir.cleanup()
    _host_patch.stop()
    _env_patch.stop()


def _plan(url: str, spec: BrowserSpec) -> LaunchPlan:
    """A launch plan that never touches the machine's real browsers."""
    return LaunchPlan(
        app=spec.app or "edge",
        profile_name=spec.profile,
        profile_dir="Profile 1",
        argv=("open", url),
    )


class _ConfigCase(SimpleTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        # apply_default_browser ignores the default off macOS/Windows; pin the
        # platform so these tests mean the same on a Linux CI runner.
        platform = patch("app.browser_default.sys.platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def write(self, text: str) -> Path:
        self.path.write_text(text, encoding="utf-8")
        return self.path


class ConfigReaderTests(_ConfigCase):
    def test_a_scalar_instead_of_an_array_of_tables_is_an_error(self) -> None:
        self.write('url_rules = "github.com/*"\n')
        with self.assertRaises(ConfigParseError) as ctx:
            read_scoped_config_tables("url_rules", env_path=self.path)
        self.assertIn("array of tables", str(ctx.exception))

    def test_a_host_without_the_key_reports_none_not_empty(self) -> None:
        self.write(f'{BRK_RULES}\n[hosts.{HOST}]\ndefault_browser = "edge"\n')
        scoped = read_scoped_config_tables("url_rules", env_path=self.path)
        self.assertIsNone(scoped.this_host)
        self.assertEqual(len(scoped.everywhere), 2)

    def test_missing_file_means_no_tables(self) -> None:
        scoped = read_scoped_config_tables("url_rules", env_path=self.path)
        self.assertEqual((scoped.everywhere, scoped.this_host), ([], None))


class LoadRulesTests(_ConfigCase):
    def test_rules_keep_file_order_and_normalise_the_glob(self) -> None:
        self.write(
            '[[url_rules]]\nmatch = "GitHub.com/BRK-*"\nbrowser = "Edge"\n'
            '[[url_rules]]\nmatch = "example.com"\nprofile = "P"\n'
        )
        self.assertEqual(
            load_url_rules(env_path=self.path),
            [
                UrlRule("github.com/brk-*", BrowserSpec(app="edge")),
                UrlRule("example.com", BrowserSpec(profile="P")),
            ],
        )

    def test_this_hosts_rules_replace_the_top_level_list_as_a_whole(self) -> None:
        self.write(
            f'{BRK_RULES}\n[[hosts.{HOST}.url_rules]]\nmatch = "only.test*"\n'
            'browser = "chrome"\n'
        )
        self.assertEqual(
            load_url_rules(env_path=self.path),
            [UrlRule("only.test*", BrowserSpec(app="chrome"))],
        )

    def test_another_hosts_rules_are_ignored(self) -> None:
        self.write(
            f'{BRK_RULES}\n[[hosts.other-host.url_rules]]\nmatch = "x.test*"\n'
            'browser = "chrome"\n'
        )
        self.assertEqual(len(load_url_rules(env_path=self.path)), 2)

    def test_an_empty_host_list_switches_routing_off_for_that_host(self) -> None:
        self.write(f"{BRK_RULES}\n[hosts.{HOST}]\nurl_rules = []\n")
        self.assertEqual(load_url_rules(env_path=self.path), [])

    def test_malformed_rules_are_refused_with_their_position(self) -> None:
        cases = {
            "unknown key": '[[url_rules]]\nmatch = "a.test"\nprofil = "P"\n',
            "no match": '[[url_rules]]\nprofile = "P"\n',
            "empty match": '[[url_rules]]\nmatch = " "\nprofile = "P"\n',
            "scheme in match": (
                '[[url_rules]]\nmatch = "https://a.test"\nprofile = "P"\n'
            ),
            "bad browser": '[[url_rules]]\nmatch = "a.test"\nbrowser = "firefox"\n',
            "empty profile": '[[url_rules]]\nmatch = "a.test"\nprofile = ""\n',
            "no target": '[[url_rules]]\nmatch = "a.test"\n',
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.write(f'[[url_rules]]\nmatch = "ok.test"\nprofile = "P"\n{text}')
                with self.assertRaises(BrowserLaunchError) as ctx:
                    load_url_rules(env_path=self.path)
                self.assertIn("url_rules entry 2", str(ctx.exception))

    def test_an_unreadable_config_is_a_launch_error(self) -> None:
        self.write("this is = = not toml")
        with self.assertRaises(BrowserLaunchError) as ctx:
            load_url_rules(env_path=self.path)
        self.assertIn("Cannot read url_rules", str(ctx.exception))


class MatchTests(SimpleTestCase):
    RULES = [
        UrlRule("github.com/brk-tech-*", BrowserSpec(profile=COMMONS)),
        UrlRule("github.com/enterprises/brk-tech*", BrowserSpec(profile="Ent")),
        UrlRule("github.com/*", BrowserSpec(profile="Any")),
    ]

    def match(self, url: str) -> str | None:
        rule = match_url_rule(self.RULES, url)
        return None if rule is None else rule.spec.profile

    def test_org_repo_links_match_the_org_glob(self) -> None:
        self.assertEqual(self.match("https://github.com/brk-tech-labs/engage"), COMMONS)

    def test_enterprise_pages_match_their_glob(self) -> None:
        self.assertEqual(
            self.match("https://github.com/enterprises/brk-tech/settings/domains"),
            "Ent",
        )

    def test_matching_ignores_case_scheme_query_fragment_and_port(self) -> None:
        for url in (
            "HTTPS://GitHub.COM/BRK-Tech-OSS/x",
            "http://github.com/brk-tech-oss/x?tab=readme#top",
            "https://github.com:443/brk-tech-oss/x",
        ):
            with self.subTest(url):
                self.assertEqual(self.match(url), COMMONS)

    def test_first_matching_rule_wins(self) -> None:
        self.assertEqual(self.match("https://github.com/the-hcma/bunnify"), "Any")

    def test_no_match_is_none(self) -> None:
        self.assertIsNone(self.match("https://example.com/brk-tech-labs"))
        self.assertIsNone(self.match("https://github.com"))

    def test_a_backslash_in_the_host_part_is_refused(self) -> None:
        # A browser reads the backslash as a slash and visits outside.test, while
        # urlsplit reports github.com: matching the GitHub rule would open an
        # unrelated site in that rule's profile.
        for url in (
            "https://outside.test\\@github.com/brk-tech-labs/x",
            "https://github.com\\evil.test/brk-tech-labs/x",
        ):
            with self.subTest(url), self.assertRaises(BrowserLaunchError) as ctx:
                match_url_rule(self.RULES, url)
            self.assertIn("backslash", str(ctx.exception))

    def test_a_backslash_in_the_path_still_routes(self) -> None:
        # The host is unambiguous, so the link keeps its rule.
        self.assertEqual(self.match("https://github.com/brk-tech-labs/x\\y"), COMMONS)

    def test_only_web_links_are_routed(self) -> None:
        for url in ("ftp://github.com/x", "file:///etc/hosts", "github.com/x", ""):
            with self.subTest(url), self.assertRaises(BrowserLaunchError):
                match_url_rule(self.RULES, url)


class ResolveRouteTests(_ConfigCase):
    def resolve(self, text: str, url: str) -> BrowserSpec:
        return resolve_route(url, env_path=self.write(text))

    def test_a_rule_with_browser_and_profile_is_used_as_written(self) -> None:
        spec = self.resolve(
            f"{EDGE_DEFAULT}{BRK_RULES}", "https://github.com/enterprises/brk-tech"
        )
        self.assertEqual(spec, BrowserSpec(app="edge", profile=COMMONS))

    def test_a_profile_only_rule_borrows_the_default_browser(self) -> None:
        spec = self.resolve(
            f"{EDGE_DEFAULT}{BRK_RULES}", "https://github.com/brk-tech-labs/engage"
        )
        self.assertEqual(spec, BrowserSpec(app="edge", profile=COMMONS))

    def test_a_browser_only_rule_takes_the_defaults_profile_for_that_browser(
        self,
    ) -> None:
        spec = self.resolve(
            f'{EDGE_DEFAULT}[[url_rules]]\nmatch = "a.test*"\nbrowser = "edge"\n',
            "https://a.test/x",
        )
        self.assertEqual(spec, BrowserSpec(app="edge", profile=TECH))

    def test_an_unmatched_link_uses_the_configured_default(self) -> None:
        spec = self.resolve(f"{EDGE_DEFAULT}{BRK_RULES}", "https://example.com/")
        self.assertEqual(spec, BrowserSpec(app="edge", profile=TECH))

    def test_an_unmatched_link_without_a_default_is_refused(self) -> None:
        with self.assertRaises(BrowserLaunchError) as ctx:
            self.resolve(BRK_RULES, "https://example.com/")
        self.assertIn("no default browser is set", str(ctx.exception))

    def test_a_profile_only_rule_without_a_default_browser_is_refused(self) -> None:
        with self.assertRaises(BrowserLaunchError) as ctx:
            self.resolve(BRK_RULES, "https://github.com/brk-tech-labs/engage")
        self.assertIn("no browser is named", str(ctx.exception))

    def test_a_profile_only_default_cannot_name_the_browser_either(self) -> None:
        with self.assertRaises(BrowserLaunchError):
            self.resolve(
                f'default_browser_profile = "{TECH}"\n', "https://example.com/"
            )

    def test_a_complete_rule_does_not_need_a_valid_default(self) -> None:
        spec = self.resolve(
            f'default_browser = "edgee"\n{BRK_RULES}',
            "https://github.com/enterprises/brk-tech",
        )
        self.assertEqual(spec, BrowserSpec(app="edge", profile=COMMONS))

    def test_a_browser_only_rule_survives_a_broken_default(self) -> None:
        spec = self.resolve(
            'default_browser = "edgee"\n[[url_rules]]\nmatch = "a.test*"\n'
            'browser = "chrome"\n',
            "https://a.test/x",
        )
        self.assertEqual(spec, BrowserSpec(app="chrome"))

    def test_a_profile_only_rule_needs_a_valid_default_browser(self) -> None:
        with self.assertRaises(BrowserLaunchError) as ctx:
            self.resolve(
                f'default_browser = "edgee"\n{BRK_RULES}',
                "https://github.com/brk-tech-labs/engage",
            )
        self.assertIn("default_browser", str(ctx.exception))

    def test_routing_never_asks_the_system_for_its_default_browser(self) -> None:
        # Once bunnify is the system's default browser, asking would answer
        # "bunnify": resolution, refused or not, must never ask. Planning and
        # launching are covered by RealPlanningTests.
        asked = MagicMock(side_effect=AssertionError("asked the system"))
        opened = MagicMock(side_effect=AssertionError("opened via the system"))
        with (
            patch("app.browser_launch.detect_default_browser_id", asked),
            patch("webbrowser.open", opened),
        ):
            self.resolve(
                f"{EDGE_DEFAULT}{BRK_RULES}", "https://github.com/brk-tech-labs/x"
            )
            for text in (BRK_RULES, ""):
                with self.assertRaises(BrowserLaunchError):
                    self.resolve(text, "https://github.com/brk-tech-labs/x")
        asked.assert_not_called()
        opened.assert_not_called()


class RunRouteTests(_ConfigCase):
    def setUp(self) -> None:
        super().setUp()
        self.write(f"{EDGE_DEFAULT}{BRK_RULES}")
        self.out: list[tuple[str, bool]] = []
        self.launched: list[LaunchPlan] = []

    def echo(self, message: str, err: bool = False) -> None:
        self.out.append((message, err))

    def run_it(self, args: list[str], *, dry_run: bool = False) -> int:
        return run_route(
            args,
            env_path=self.path,
            dry_run=dry_run,
            print_fn=self.echo,
            theme=COLORS,
            plan_fn=_plan,
            launch_fn=self.launched.append,
        )

    def test_dry_run_prints_the_url_and_target_and_launches_nothing(self) -> None:
        url = "https://github.com/brk-tech-labs/engage"
        for args, flag in (
            ([url], True),
            (["--dry-run", url], False),
            ([url, "--dry-run"], False),
        ):
            with self.subTest(args=args):
                self.out.clear()
                self.assertEqual(self.run_it(args, dry_run=flag), 0)
                self.assertEqual(
                    self.out,
                    [(url, False), (f'browser: Edge, profile "{COMMONS}"', True)],
                )
        self.assertEqual(self.launched, [])

    def test_a_routed_link_is_launched_once(self) -> None:
        url = "https://github.com/brk-tech-labs/engage"
        self.assertEqual(self.run_it([url]), 0)
        self.assertEqual([plan.argv for plan in self.launched], [("open", url)])
        self.assertEqual(self.launched[0].profile_name, COMMONS)
        self.assertIn("opened", self.out[-1][0])
        self.assertTrue(self.out[-1][1])

    def test_wrong_arguments_print_usage_and_exit_two(self) -> None:
        for args in ([], ["a", "b"], ["--dry-run"]):
            with self.subTest(args=args):
                self.out.clear()
                self.assertEqual(self.run_it(args), 2)
                self.assertIn("usage: bunnify route", self.out[0][0])
        self.assertEqual(self.launched, [])

    def test_a_refused_link_reports_the_error_and_opens_nothing(self) -> None:
        self.assertEqual(self.run_it(["ftp://x.test/a"]), 1)
        self.assertIn("error: Only http(s) links", self.out[0][0])
        self.assertEqual(self.launched, [])

    def test_a_missing_profile_surfaces_the_launch_error(self) -> None:
        def missing(url: str, spec: BrowserSpec) -> LaunchPlan:
            raise BrowserLaunchError(f'no profile named "{spec.profile}"')

        code = run_route(
            ["https://github.com/brk-tech-labs/engage"],
            env_path=self.path,
            print_fn=self.echo,
            theme=COLORS,
            plan_fn=missing,
            launch_fn=self.launched.append,
        )
        self.assertEqual(code, 1)
        self.assertIn(COMMONS, self.out[0][0])
        self.assertEqual(self.launched, [])


class RealPlanningTests(_ConfigCase):
    URL = "https://github.com/brk-tech-labs/engage"

    def _home_with_edge_profiles(self) -> Path:
        home = self.path.parent / "home"
        data = home / "Library" / "Application Support" / "Microsoft Edge"
        (data / "Profile 1").mkdir(parents=True)
        (data / "Local State").write_text(
            json.dumps({"profile": {"info_cache": {"Profile 1": {"name": COMMONS}}}}),
            encoding="utf-8",
        )
        return home

    def _route(self, config: str, url: str) -> list[tuple[str, ...]]:
        """Route ``url`` through the real plan_launch and launch.

        Only the process spawn is replaced. Once bunnify is the default
        browser, asking the system for it, or handing the link to webbrowser,
        would come straight back to bunnify, so both fail the test.
        """
        home = self._home_with_edge_profiles()
        self.write(config)
        spawned: list[tuple[str, ...]] = []
        asked = MagicMock(side_effect=AssertionError("asked the system"))
        opened = MagicMock(side_effect=AssertionError("opened via the system"))

        def plan(link: str, spec: BrowserSpec) -> LaunchPlan:
            return plan_launch(
                link,
                spec,
                platform="darwin",
                home=home,
                find_app=lambda _name: "/Applications/Microsoft Edge.app",
            )

        def spawn(argv: tuple[str, ...]) -> int:
            spawned.append(argv)
            return 0

        with (
            patch("app.browser_launch.detect_default_browser_id", asked),
            patch("webbrowser.open", opened),
        ):
            code = run_route(
                [url],
                env_path=self.path,
                print_fn=lambda *_args, **_kwargs: None,
                theme=COLORS,
                plan_fn=plan,
                launch_fn=lambda planned: launch(planned, run=spawn),
            )
        self.assertEqual(code, 0)
        asked.assert_not_called()
        opened.assert_not_called()
        return spawned

    def test_a_browser_only_rule_needs_no_default_and_no_system_lookup(self) -> None:
        # An app-only spec is complete for planning: plan_launch consults the
        # system only when the app is missing, which a routed spec never is.
        spawned = self._route(
            '[[url_rules]]\nmatch = "a.test*"\nbrowser = "edge"\n',
            "https://a.test/x",
        )
        self.assertEqual(
            spawned,
            [("open", "-a", "/Applications/Microsoft Edge.app", "https://a.test/x")],
        )

    def test_planning_and_launching_never_use_the_system_default(self) -> None:
        spawned = self._route(f"{EDGE_DEFAULT}{BRK_RULES}", self.URL)
        self.assertEqual(
            spawned,
            [
                (
                    "open",
                    "-na",
                    "/Applications/Microsoft Edge.app",
                    "--args",
                    "--profile-directory=Profile 1",
                    self.URL,
                )
            ],
        )

    def test_an_unmatched_link_with_a_default_also_stays_off_the_system(self) -> None:
        spawned = self._route(
            f'default_browser = "edge"\n{BRK_RULES}', "https://example.com/"
        )
        self.assertEqual(
            spawned,
            [
                (
                    "open",
                    "-a",
                    "/Applications/Microsoft Edge.app",
                    "https://example.com/",
                )
            ],
        )


class RouteCommandTests(_ConfigCase):
    def invoke(self, *args: str) -> tuple[int, str]:
        result = CliRunner().invoke(
            main,
            ["--env-file", str(self.path), *args],
        )
        return result.exit_code, result.output

    def test_dry_run_through_the_real_command_uses_the_configured_rule(self) -> None:
        self.write(f"{EDGE_DEFAULT}{BRK_RULES}")
        profiles = {"edge": {COMMONS: "Profile 1", TECH: "Default"}}
        with (
            patch("app.browser_launch.sys.platform", "darwin"),
            patch("app.browser_default.sys.platform", "darwin"),
            patch(
                "app.browser_launch.find_installed_app",
                return_value="/Applications/Microsoft Edge.app",
            ),
            patch(
                "app.browser_launch.list_profile_details",
                side_effect=lambda _dir: [
                    ProfileInfo(directory=d, name=n)
                    for n, d in profiles["edge"].items()
                ],
            ),
            patch("app.browser_launch.user_data_dir", return_value=Path("/x")),
        ):
            code, output = self.invoke(
                "route", "--dry-run", "https://github.com/brk-tech-labs/engage"
            )
        self.assertEqual(code, 0, output)
        self.assertIn("https://github.com/brk-tech-labs/engage", output)
        self.assertIn(f'profile "{COMMONS}"', output)

    def test_a_bad_link_exits_nonzero(self) -> None:
        self.write(f"{EDGE_DEFAULT}{BRK_RULES}")
        code, output = self.invoke("route", "--dry-run", "ftp://x.test/a")
        self.assertEqual(code, 1)
        self.assertIn("Only http(s) links", output)
