"""A profile pin by account email in the doctor checks and ``bunnify browsers``."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from app.browser_launch import ProfileInfo, save_profile_cache
from app.browsers import run_browsers
from app.doctor_profile_cache import cache_problems
from app.doctor_profiles import (
    BrowserFacts,
    ProfileUse,
    cache_check,
    gather_facts,
    profiles_check,
)

from .test_profile_by_account import _Case, _write_state


class DoctorTests(_Case):
    USES = [ProfileUse("edge", "me@commons.example", "default_browser profile")]

    @staticmethod
    def _facts(live=None, cache=None, live_accounts=None, cache_accounts=None, **kw):
        access = "read" if live is not None else "denied"
        return {
            "edge": BrowserFacts(
                "edge", access, live, cache, "", live_accounts, cache_accounts
            )
        }

    def test_an_email_that_exists_live_is_found(self) -> None:
        facts = self._facts(
            live={"Profile 1": "Commons"},
            live_accounts={"Profile 1": "ME@commons.example"},
        )
        self.assertEqual(profiles_check(self.USES, facts).state, "ok")

    def test_an_email_that_exists_nowhere_fails_and_lists_the_accounts(self) -> None:
        facts = self._facts(
            live={"Default": "Work"}, live_accounts={"Default": "w@x.test"}
        )
        check = profiles_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("signed-in account", check.detail)
        self.assertIn('"Work" (w@x.test)', check.detail)

    def test_an_email_on_two_profiles_fails_as_ambiguous(self) -> None:
        facts = self._facts(
            live={"Profile 1": "A", "Profile 5": "me@commons.example"},
            live_accounts={"Profile 1": "me@commons.example"},
        )
        check = profiles_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("Profile 1, Profile 5", check.detail)
        self.assertIn("sign one out of the shared account", check.detail)

    def test_a_denied_read_uses_the_remembered_accounts(self) -> None:
        good = self._facts(
            cache={"Profile 1": "Commons"},
            cache_accounts={"Profile 1": "me@commons.example"},
        )
        self.assertEqual(profiles_check(self.USES, good).state, "ok")
        old = self._facts(cache={"Profile 1": "Commons"}, cache_accounts=None)
        check = profiles_check(self.USES, old)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("older Bunnify", check.detail)

    def test_the_cache_check_fails_for_an_email_the_app_cannot_resolve(self) -> None:
        facts = self._facts(
            live={"Profile 1": "Commons"},
            cache={"Profile 1": "Commons"},
            live_accounts={"Profile 1": "me@commons.example"},
            cache_accounts=None,
        )
        check = cache_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("older Bunnify", check.detail)

    def test_the_cache_check_catches_an_email_that_moved_to_another_folder(
        self,
    ) -> None:
        facts = self._facts(
            live={"Profile 1": "A", "Profile 2": "B"},
            cache={"Profile 1": "A", "Profile 2": "B"},
            live_accounts={"Profile 2": "me@commons.example"},
            cache_accounts={"Profile 1": "me@commons.example"},
        )
        check = cache_check(self.USES, facts)
        self.assertEqual(check.state, "FAIL")
        self.assertIn("resolves", check.detail)
        self.assertIn("wrong profile", check.detail)

    def test_an_account_that_changed_since_the_last_run_is_only_a_warning(self) -> None:
        uses = [ProfileUse("edge", "A", "default_browser profile")]
        facts = self._facts(
            live={"Profile 1": "A"},
            cache={"Profile 1": "A"},
            live_accounts={"Profile 1": "new@x.test"},
            cache_accounts={"Profile 1": "old@x.test"},
        )
        check = cache_check(uses, facts)
        self.assertEqual(check.state, "warn")
        self.assertIn("signed in", check.detail)

    def test_an_old_cache_is_not_a_warning_for_name_only_users(self) -> None:
        uses = [ProfileUse("edge", "A", "default_browser profile")]
        facts = self._facts(
            live={"Profile 1": "A"},
            cache={"Profile 1": "A"},
            live_accounts={"Profile 1": "new@x.test"},
            cache_accounts=None,
        )
        self.assertEqual(cache_check(uses, facts).state, "ok")

    def test_gather_facts_reads_accounts_live_and_remembered(self) -> None:
        home = self.root / "home"
        user_data = home / "Library/Application Support/Microsoft Edge"
        _write_state(user_data)
        save_profile_cache(
            self.cache,
            user_data,
            {"Default": "hcma @ BRK Tech"},
            {"Default": "Me@Brk.Tech"},
        )
        facts = gather_facts(
            cache_path=self.cache,
            home=home,
            find_app=lambda name: "/x" if name == "edge" else None,
            platform="darwin",
        )["edge"]
        self.assertEqual(facts.access, "read")
        self.assertEqual((facts.live_accounts or {})["Profile 1"], "me@commons.example")
        self.assertEqual(dict(facts.cache_accounts or {}), {"Default": "Me@Brk.Tech"})


class BrowsersListingTests(SimpleTestCase):
    FOUND = {
        "edge": [
            ProfileInfo("Default", "Work", "me@work.example"),
            ProfileInfo("Profile 1", "Home", "Me@Home.Example"),
        ]
    }

    def _listing(self, config: str) -> str:
        lines: list[str] = []
        with (
            patch("app.browsers.sys.platform", "darwin"),
            patch(
                "app.browsers.detect_default_browser_id",
                return_value="com.microsoft.edgemac",
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            path = Path(tmp) / "config.toml"
            path.write_text(config, encoding="utf-8")
            run_browsers([], env_path=path, print_fn=lines.append, found=self.FOUND)
        return "\n".join(lines)

    def test_a_default_pinned_by_email_is_marked_on_that_profile_only(self) -> None:
        for pin in ("me@home.example", "ME@HOME.EXAMPLE"):
            text = self._listing(f'default_browser_profile = "{pin}"\n')
            marked = [
                line
                for line in text.splitlines()
                if "← default for unpinned shortcuts" in line
            ]
            self.assertEqual(len(marked), 1, text)
            self.assertIn("Home", marked[0])

    def test_a_default_pinned_by_name_is_marked_as_before(self) -> None:
        text = self._listing('default_browser_profile = "Work"\n')
        marked = [line for line in text.splitlines() if "← default" in line]
        self.assertEqual(len(marked), 1, text)
        self.assertIn("Work", marked[0])

    def test_the_hint_says_a_pin_can_be_an_account_email(self) -> None:
        text = self._listing("")
        self.assertIn("<name or account email>", text)
        self.assertIn("case-insensitive", text)


class AmbiguousDefaultMarkerTests(SimpleTestCase):
    """A default no launch can resolve is not shown as the one that opens."""

    TWINS = {
        "edge": [
            ProfileInfo("Default", "Work", "twin@x.example"),
            ProfileInfo("Profile 1", "Home", "TWIN@x.example"),
            ProfileInfo("Profile 2", "Solo", "solo@x.example"),
        ]
    }

    def _text(self, args: list[str], config: str) -> str:
        lines: list[str] = []
        with (
            patch("app.browsers.sys.platform", "darwin"),
            patch(
                "app.browsers.detect_default_browser_id",
                return_value="com.microsoft.edgemac",
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            path = Path(tmp) / "config.toml"
            path.write_text(config, encoding="utf-8")
            run_browsers(
                args,
                env_path=path,
                print_fn=lines.append,
                prompt_fn=lambda _m: "",
                found=self.TWINS,
            )
        return "\n".join(lines)

    def test_one_account_on_two_profiles_marks_neither_in_either_listing(self) -> None:
        config = 'default_browser_profile = "twin@x.example"\n'
        for args in ([], ["default", "global"]):
            text = self._text(args, config)
            self.assertNotIn("← default for unpinned shortcuts", text)
            self.assertNotIn("← current default", text)

    def test_an_unambiguous_account_is_still_marked(self) -> None:
        text = self._text([], 'default_browser_profile = "SOLO@x.example"\n')
        marked = [line for line in text.splitlines() if "← default" in line]
        self.assertEqual(len(marked), 1, text)
        self.assertIn("Solo", marked[0])


class DoctorWordingTests(SimpleTestCase):
    def test_a_missing_display_name_does_not_talk_about_accounts(self) -> None:
        uses = [ProfileUse("edge", "hcma @ BRK Tech", "default_browser profile")]
        facts = {
            "edge": BrowserFacts(
                "edge", "read", {"Default": "Work"}, None, "", {"Default": "w@x.test"}
            )
        }
        detail = profiles_check(uses, facts).detail
        self.assertIn('no profile "hcma @ BRK Tech"', detail)
        self.assertNotIn("signed-in account", detail)
        self.assertIn('"Work" (w@x.test)', detail)


class DefaultChoiceCollisionTests(SimpleTestCase):
    def test_a_name_equal_to_another_profiles_account_cannot_be_saved(self) -> None:
        found = {
            "edge": [
                ProfileInfo("Default", "me@home.example"),
                ProfileInfo("Profile 1", "Other", "me@home.example"),
                ProfileInfo("Profile 2", "Unique"),
            ]
        }
        lines: list[str] = []
        pending = ["1", "3"]
        with (
            patch("app.browsers.sys.platform", "darwin"),
            tempfile.TemporaryDirectory() as tmp,
        ):
            path = Path(tmp) / "config.toml"
            run_browsers(
                ["default"],
                env_path=path,
                print_fn=lines.append,
                prompt_fn=lambda _m: pending.pop(0),
                found=found,
            )
            saved = path.read_text(encoding="utf-8")
        text = "\n".join(lines)
        self.assertIn('"me@home.example" names 2 Edge profiles', text)
        self.assertNotIn('"me@home.example"\n', saved)
        self.assertIn('default_browser_profile = "Unique"', saved)


class CacheProblemWordingTests(SimpleTestCase):
    def test_an_ambiguous_remembered_match_is_reported_as_ambiguous(self) -> None:
        problems = cache_problems(
            "edge",
            {"me@x.example"},
            {"Default": "A"},
            {"Default": "A", "Profile 1": "B"},
            {"Default": "me@x.example"},
            {"Default": "me@x.example", "Profile 1": "me@x.example"},
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("ambiguous", problems[0])
        self.assertNotIn("wrong profile", problems[0])

    def test_an_email_against_an_old_cache_is_a_problem_even_when_names_match(
        self,
    ) -> None:
        problems = cache_problems(
            "edge",
            {"me@x.example"},
            {"Default": "me@x.example"},
            {"Default": "me@x.example"},
            {"Default": "me@x.example"},
            None,
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("older Bunnify", problems[0])


class DoctorOldCacheEmailTests(SimpleTestCase):
    def test_an_email_shaped_name_in_an_old_cache_is_a_problem_without_a_live_list(
        self,
    ) -> None:
        uses = [ProfileUse("edge", "me@x.example", "default_browser profile")]
        facts = {
            "edge": BrowserFacts(
                "edge", "denied", None, {"Default": "me@x.example"}, "", None, None
            )
        }
        check = profiles_check(uses, facts)
        self.assertIn("older Bunnify", check.detail)
