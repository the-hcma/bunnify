"""Tests for the profile-related doctor checks of the Bunnify Links app."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from app.browser_launch import (
    BrowserProfilesAccessError,
    save_profile_cache,
    user_data_dir,
)
from app.browser_spec import BrowserSpec
from app.doctor_profiles import (
    LINKS_REFRESH_FIX,
    BrowserFacts,
    ProfileUse,
    access_check,
    cache_check,
    env_check,
    gather_facts,
    profile_uses,
    profiles_check,
)
from app.url_router import UrlRule

ENV_NAMES = ("BUNNIFY_DATA_DIR", "BUNNIFY_HOST", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


def _rule(match: str, app: str | None, profile: str | None) -> UrlRule:
    return UrlRule(match=match, spec=BrowserSpec(app=app, profile=profile))


def _read(app: str, live: dict[str, str], cache: dict[str, str] | None = None):
    return BrowserFacts(app, "read", live, cache)


def _denied(app: str, cache: dict[str, str] | None = None):
    return BrowserFacts(app, "denied", None, cache, "denied")


class ProfileUsesTests(SimpleTestCase):
    def test_rules_and_the_default_profile_are_collected(self) -> None:
        uses = profile_uses(
            [_rule("github.com/*", "edge", "Work"), _rule("a.test/*", "edge", None)],
            BrowserSpec(app="chrome", profile="Home"),
        )
        self.assertEqual(
            uses,
            [
                ProfileUse("edge", "Work", "url_rules entry 1 (github.com/*)"),
                ProfileUse("chrome", "Home", "default_browser profile"),
            ],
        )

    def test_a_profile_only_rule_borrows_the_default_browser(self) -> None:
        uses = profile_uses(
            [_rule("x.test/*", None, "Work")], BrowserSpec(app="edge", profile=None)
        )
        self.assertEqual([(u.app, u.name) for u in uses], [("edge", "Work")])

    def test_a_profile_with_no_browser_anywhere_is_skipped(self) -> None:
        self.assertEqual(profile_uses([_rule("x.test/*", None, "Work")], None), [])
        self.assertEqual(
            profile_uses([], BrowserSpec(app=None, profile="Work")),
            [],
        )


class ProfilesCheckTests(SimpleTestCase):
    def test_nothing_named_is_fine(self) -> None:
        check = profiles_check([], {})
        self.assertEqual((check.state, check.detail), ("ok", "no profile is named"))

    def test_named_profiles_that_exist_pass(self) -> None:
        uses = [ProfileUse("edge", "Work", "url_rules entry 1 (a/*)")]
        check = profiles_check(uses, {"edge": _read("edge", {"Default": "Work"})})
        self.assertEqual((check.state, check.detail), ("ok", "1 named profile found"))

    def test_a_missing_profile_fails_and_lists_the_real_ones(self) -> None:
        uses = [ProfileUse("edge", "Wrok", "url_rules entry 2 (github.com/*)")]
        facts = {"edge": _read("edge", {"Default": "Work", "Profile 1": "Home"})}
        check = profiles_check(uses, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn('no profile "Wrok"', check.detail)
        self.assertIn("url_rules entry 2 (github.com/*)", check.detail)
        self.assertIn('"Home", "Work"', check.detail)
        self.assertIn(LINKS_REFRESH_FIX, check.fix or "")

    def test_two_profiles_with_one_name_are_ambiguous(self) -> None:
        uses = [ProfileUse("edge", "Work", "default_browser profile")]
        facts = {"edge": _read("edge", {"Default": "Work", "Profile 1": "Work"})}
        check = profiles_check(uses, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("2 profiles named", check.detail)

    def test_an_unreadable_live_list_falls_back_to_the_remembered_one(self) -> None:
        uses = [ProfileUse("edge", "Work", "default_browser profile")]
        ok = profiles_check(uses, {"edge": _denied("edge", {"Default": "Work"})})
        self.assertEqual(ok.state, "ok")
        bad = profiles_check(uses, {"edge": _denied("edge", {"Default": "Home"})})
        self.assertEqual(bad.state, "FAIL")

    def test_nothing_readable_and_nothing_remembered_is_unverified(self) -> None:
        uses = [ProfileUse("edge", "Work", "default_browser profile")]
        check = profiles_check(uses, {"edge": _denied("edge")})
        self.assertEqual(check.state, "warn")
        self.assertIn("cannot verify", check.detail)

    def test_a_profile_pinned_to_an_uninstalled_browser_fails(self) -> None:
        # Only installed browsers have facts, so a missing one is not installed:
        # reinstalling the app cannot help and every matching link fails.
        uses = [ProfileUse("chrome", "Work", "url_rules entry 1 (a/*)")]
        check = profiles_check(uses, {"edge": _read("edge", {"Default": "Work"})})
        self.assertEqual(check.state, "FAIL")
        self.assertIn("Chrome is not installed", check.detail)
        self.assertIn('"Work"', check.detail)
        self.assertIn("url_rules entry 1 (a/*)", check.detail)
        self.assertNotIn("unreadable", check.detail)
        self.assertEqual(profiles_check(uses, {}).state, "FAIL")


class CacheCheckTests(SimpleTestCase):
    USES = [ProfileUse("edge", "Work", "default_browser profile")]

    def test_no_profile_named_needs_no_cache(self) -> None:
        self.assertEqual(cache_check([], {}).state, "ok")

    def test_no_remembered_list_fails_because_the_app_cannot_read_one(self) -> None:
        check = cache_check(self.USES, {"edge": _read("edge", {"Default": "Work"})})
        self.assertEqual(check.state, "FAIL")
        self.assertIn("nothing is remembered", check.detail)
        self.assertEqual(check.fix, LINKS_REFRESH_FIX)

    def test_a_profile_the_app_does_not_know_yet_fails(self) -> None:
        facts = {
            "edge": _read(
                "edge", {"Default": "Home", "Profile 1": "Work"}, {"Default": "Home"}
            )
        }
        check = cache_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn('"Work"', check.detail)

    def test_a_cache_that_only_differs_elsewhere_is_a_warning(self) -> None:
        live = {"Default": "Work", "Profile 1": "New"}
        check = cache_check(
            self.USES, {"edge": _read("edge", live, {"Default": "Work"})}
        )
        self.assertEqual(check.state, "warn")
        self.assertIn("since the last terminal run", check.detail)

    def test_a_name_that_now_belongs_to_another_folder_fails(self) -> None:
        # The app resolves "Work" through its list to Default, which is now Home.
        facts = {
            "edge": _read(
                "edge",
                {"Default": "Home", "Profile 1": "Work"},
                {"Default": "Work"},
            )
        }
        check = cache_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn(
            'resolves "Work" to Default, but it is now Profile 1', check.detail
        )
        self.assertIn("wrong profile", check.detail)

    def test_an_identical_cache_is_current(self) -> None:
        live = {"Default": "Work"}
        check = cache_check(self.USES, {"edge": _read("edge", live, dict(live))})
        self.assertEqual((check.state, check.detail), ("ok", "matches the live list"))

    def test_without_the_live_list_it_cannot_be_compared(self) -> None:
        check = cache_check(self.USES, {"edge": _denied("edge", {"Default": "Work"})})
        self.assertEqual(check.state, "ok")
        self.assertIn("cannot compare", check.detail)

    def test_a_name_missing_everywhere_is_left_to_the_profiles_check(self) -> None:
        # "Work" is in neither list: profiles_check reports it, not this one.
        facts = {"edge": _read("edge", {"Default": "Home"}, {"Default": "Home"})}
        self.assertEqual(cache_check(self.USES, facts).state, "ok")


class EnvCheckTests(SimpleTestCase):
    def test_an_app_that_predates_the_record_is_skipped(self) -> None:
        check = env_check(None, {}, ENV_NAMES)
        self.assertEqual(check.state, "skip")
        self.assertIn("links install", check.fix or "")

    def test_the_same_overrides_pass(self) -> None:
        env = {"XDG_CONFIG_HOME": "/cfg"}
        self.assertEqual(env_check(env, dict(env), ENV_NAMES).state, "ok")
        self.assertEqual(env_check({}, {}, ENV_NAMES).state, "ok")

    def test_every_difference_is_named(self) -> None:
        check = env_check(
            {"XDG_CONFIG_HOME": "/app", "BUNNIFY_HOST": "box"},
            {"XDG_CONFIG_HOME": "/shell", "XDG_DATA_HOME": "/data"},
            ENV_NAMES,
        )
        self.assertEqual(check.state, "warn")
        self.assertIn("XDG_CONFIG_HOME: app /app, shell /shell", check.detail)
        self.assertIn("BUNNIFY_HOST: app box, shell unset", check.detail)
        self.assertIn("XDG_DATA_HOME: app unset, shell /data", check.detail)

    def test_a_blank_value_is_the_same_as_unset(self) -> None:
        # The app never records a blank override and data_dir ignores one.
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                self.assertEqual(
                    env_check({}, {"XDG_CONFIG_HOME": blank}, ENV_NAMES).state, "ok"
                )
                self.assertEqual(
                    env_check({"XDG_CONFIG_HOME": blank}, {}, ENV_NAMES).state, "ok"
                )
        self.assertEqual(
            env_check(
                {"BUNNIFY_HOST": " box "}, {"BUNNIFY_HOST": "box"}, ENV_NAMES
            ).state,
            "ok",
        )

    def test_only_the_named_variables_count(self) -> None:
        self.assertEqual(
            env_check({}, {"HOME": "/h", "PATH": "/p"}, ENV_NAMES).state, "ok"
        )


class AccessCheckTests(SimpleTestCase):
    USES = [ProfileUse("edge", "Work", "default_browser profile")]

    def test_no_browser_installed_is_fine(self) -> None:
        self.assertEqual(access_check([], {}).state, "ok")

    def test_it_says_what_the_terminal_and_the_app_can_do(self) -> None:
        facts = {
            "edge": _read("edge", {"Default": "Work"}, {"Default": "Work"}),
            "chrome": _denied("chrome"),
        }
        check = access_check([], facts)
        self.assertEqual(check.state, "ok")
        self.assertIn("this terminal: Chrome denied, Edge yes", check.detail)
        self.assertIn("the app: no (no Full Disk Access, by design)", check.detail)
        self.assertIn("Chrome missing, Edge present", check.detail)

    def test_nothing_able_to_refresh_a_needed_list_is_a_warning(self) -> None:
        check = access_check(self.USES, {"edge": _denied("edge")})
        self.assertEqual(check.state, "warn")
        self.assertIn("This terminal cannot read the list for Edge", check.detail)
        self.assertIn("nothing is remembered yet", check.detail)
        self.assertIn("Spotty Bunny", check.fix or "")
        self.assertIn("Full Disk Access", check.fix or "")

    def test_a_remembered_list_is_enough_when_the_terminal_cannot_read(self) -> None:
        check = access_check(self.USES, {"edge": _denied("edge", {"Default": "Work"})})
        self.assertEqual(check.state, "ok")

    def test_only_a_privacy_denial_points_to_full_disk_access(self) -> None:
        never_run = access_check(self.USES, {"edge": BrowserFacts("edge", "missing")})
        self.assertEqual(never_run.state, "warn")
        self.assertIn("never been run", never_run.detail)
        self.assertNotIn("Full Disk Access", never_run.fix or "")
        self.assertIn("start the browser once", never_run.fix or "")
        broken = access_check(
            self.USES,
            {"edge": BrowserFacts("edge", "error", None, None, "bad json")},
        )
        self.assertEqual(broken.state, "warn")
        self.assertIn("bad json", broken.detail)
        self.assertIn("does not change this", broken.fix or "")
        denied = access_check(self.USES, {"edge": _denied("edge")})
        self.assertIn("Full Disk Access", denied.fix or "")

    def test_a_remembered_list_does_not_cover_a_read_error_or_a_missing_browser(
        self,
    ) -> None:
        # Only a privacy denial falls back to the remembered list at launch.
        cached = {"Default": "Work"}
        broken = access_check(
            self.USES,
            {"edge": BrowserFacts("edge", "error", None, cached, "bad json")},
        )
        self.assertEqual(broken.state, "warn")
        self.assertIn("bad json", broken.detail)
        missing = access_check(
            self.USES, {"edge": BrowserFacts("edge", "missing", None, cached)}
        )
        self.assertEqual(missing.state, "warn")
        self.assertIn("never been run", missing.detail)

    def test_an_unneeded_browser_that_cannot_be_read_is_not_a_problem(self) -> None:
        self.assertEqual(access_check([], {"edge": _denied("edge")}).state, "ok")


class GatherFactsTests(SimpleTestCase):
    def _make(self, home: Path, state: object | None, profiles: list[str]):
        user_data = user_data_dir("edge", platform="darwin", home=home)
        assert user_data is not None
        user_data.mkdir(parents=True)
        for directory in profiles:
            (user_data / directory).mkdir()
        if state is not None:
            (user_data / "Local State").write_text(json.dumps(state), "utf-8")
        return user_data

    def _facts(self, home: Path, cache_path: Path):
        return gather_facts(
            cache_path=cache_path,
            home=home,
            find_app=lambda name: "/A/x.app" if name == "edge" else None,
            platform="darwin",
        )

    def test_live_and_remembered_lists_are_both_read(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = {"profile": {"info_cache": {"Default": {"name": "Work"}}}}
            user_data = self._make(home, state, ["Default"])
            cache_path = home / "cache" / "browser-profiles.json"
            save_profile_cache(cache_path, user_data, {"Default": "Old name"})
            facts = self._facts(home, cache_path)
        self.assertEqual(list(facts), ["edge"])  # Chrome is not installed
        self.assertEqual(facts["edge"].access, "read")
        self.assertEqual(dict(facts["edge"].live or {}), {"Default": "Work"})
        self.assertEqual(dict(facts["edge"].cache or {}), {"Default": "Old name"})

    def test_a_browser_that_never_ran_is_missing_not_denied(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._make(home, None, [])
            facts = self._facts(home, home / "cache.json")
        self.assertEqual(facts["edge"].access, "missing")
        self.assertIsNone(facts["edge"].cache)

    def test_a_privacy_denial_is_reported_with_the_remembered_list(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            user_data = self._make(home, {}, ["Default"])
            cache_path = home / "cache" / "browser-profiles.json"
            save_profile_cache(cache_path, user_data, {"Default": "Work"})
            with patch(
                "app.browser_launch.list_profile_details",
                side_effect=BrowserProfilesAccessError("denied"),
            ):
                facts = self._facts(home, cache_path)
        self.assertEqual(facts["edge"].access, "denied")
        self.assertIsNone(facts["edge"].live)
        self.assertEqual(dict(facts["edge"].cache or {}), {"Default": "Work"})

    def test_malformed_state_is_an_error(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._make(home, {"profile": "nope"}, [])
            facts = self._facts(home, home / "cache.json")
        self.assertEqual(facts["edge"].access, "error")
        self.assertIn("Unexpected profile data", facts["edge"].reason)
