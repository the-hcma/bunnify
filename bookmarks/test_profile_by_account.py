"""A profile pin may be the signed-in account email: matching, launch and cache."""

from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import skipIf
from unittest.mock import patch

from django.test import SimpleTestCase

from app.browser_launch import (
    PROFILE_CACHE_VERSION,
    BrowserLaunchError,
    BrowserProfileNotFoundError,
    BrowserProfilesAccessError,
    _cache_file,
    _profiles_for_launch,
    describe_profiles,
    load_profile_cache,
    load_profile_cache_details,
    looks_like_account,
    match_profile_dirs,
    plan_launch,
    refresh_profile_cache,
    resolve_profile_dir,
    save_profile_cache,
)
from app.browser_spec import BrowserSpec

from .test_browser_launch import _deny_state

STATE = {
    "profile": {
        "info_cache": {
            "Default": {"name": "hcma @ BRK Tech", "user_name": "Me@Brk.Tech"},
            "Profile 1": {"name": "Commons", "user_name": "me@commons.example"},
            "Profile 2": {"name": "No account"},
            "Profile 3": {"name": "Twin A", "user_name": "twin@x.example"},
            "Profile 4": {"name": "Twin B", "user_name": "TWIN@x.example"},
            # A display name that is another profile's account email.
            "Profile 5": {"name": "me@commons.example"},
        }
    }
}


def _write_state(user_data: Path, state: dict | None = None) -> None:
    state = STATE if state is None else state
    user_data.mkdir(parents=True, exist_ok=True)
    for directory in state["profile"]["info_cache"]:
        (user_data / directory).mkdir(exist_ok=True)
    (user_data / "Local State").write_text(json.dumps(state), encoding="utf-8")


class _Case(SimpleTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user_data = self.root / "edge"
        self.cache = self.root / "browser-profiles.json"

    def plan(self, pin: str, *, cache: bool = True):
        with patch("app.browser_launch.user_data_dir", return_value=self.user_data):
            return plan_launch(
                "https://example.test/",
                BrowserSpec(app="edge", profile=pin),
                platform="darwin",
                find_app=lambda name: "/Applications/Edge.app",
                profile_cache=self.cache if cache else None,
            )

    def deny_reads(self):
        denied = PermissionError(errno.EPERM, "Operation not permitted")
        return patch.object(Path, "read_text", new=_deny_state(denied))


class MatchTests(SimpleTestCase):
    NAMES = {"Default": "Work", "Profile 1": "Home"}
    ACCOUNTS = {"Default": "Me@Corp.Example"}

    def test_an_account_matches_ignoring_case(self) -> None:
        self.assertEqual(
            match_profile_dirs("me@corp.example", self.NAMES, self.ACCOUNTS),
            (["Default"], True),
        )

    def test_a_name_still_matches_exactly_and_with_case(self) -> None:
        self.assertEqual(
            match_profile_dirs("Work", self.NAMES, self.ACCOUNTS), (["Default"], False)
        )
        self.assertEqual(
            match_profile_dirs("work", self.NAMES, self.ACCOUNTS), ([], False)
        )

    def test_no_accounts_is_the_old_name_only_behavior(self) -> None:
        self.assertEqual(match_profile_dirs("Home", self.NAMES), (["Profile 1"], False))
        self.assertEqual(match_profile_dirs("me@corp.example", self.NAMES), ([], False))

    def test_describe_profiles_shows_the_account_beside_the_name(self) -> None:
        self.assertEqual(
            describe_profiles(self.NAMES, self.ACCOUNTS),
            '"Home", "Work" (Me@Corp.Example)',
        )
        self.assertEqual(describe_profiles({}), "none")


class LooksLikeAccountTests(SimpleTestCase):
    def test_an_email_is_an_account_and_a_display_name_with_spaces_is_not(self) -> None:
        for pin in ("me@example.com", "a.b+c@sub.example.org", "ME@X.Y"):
            self.assertTrue(looks_like_account(pin), pin)
        for pin in (
            "hcma @ BRK Tech",
            "Work",
            "@handle ",
            "a@b@c",
            "no at sign",
            "",
        ):
            self.assertFalse(looks_like_account(pin), repr(pin))


class ResolveTests(SimpleTestCase):
    def test_resolve_by_account_and_by_name(self) -> None:
        names = {"Default": "Work", "Profile 1": "Home"}
        accounts = {"Profile 1": "home@x.example"}
        self.assertEqual(
            resolve_profile_dir("edge", "HOME@x.example", names, accounts), "Profile 1"
        )
        self.assertEqual(
            resolve_profile_dir("edge", "Work", names, accounts), "Default"
        )
        # The old three-argument call still works.
        self.assertEqual(resolve_profile_dir("edge", "Work", names), "Default")

    def test_two_profiles_with_one_account_fail_closed_and_list_both(self) -> None:
        names = {"Profile 3": "Twin A", "Profile 4": "Twin B"}
        accounts = {"Profile 3": "twin@x.example", "Profile 4": "TWIN@x.example"}
        with self.assertRaises(BrowserLaunchError) as ctx:
            resolve_profile_dir("edge", "twin@x.example", names, accounts)
        text = str(ctx.exception)
        self.assertIn('Profile 3 ("Twin A", twin@x.example)', text)
        self.assertIn('Profile 4 ("Twin B", TWIN@x.example)', text)
        self.assertIn("Nothing was opened", text)

    def test_a_name_equal_to_another_accounts_email_is_ambiguous_not_guessed(
        self,
    ) -> None:
        names = {"Profile 1": "Commons", "Profile 5": "me@commons.example"}
        accounts = {"Profile 1": "me@commons.example"}
        with self.assertRaises(BrowserLaunchError) as ctx:
            resolve_profile_dir("edge", "me@commons.example", names, accounts)
        self.assertIn("Profile 1", str(ctx.exception))
        self.assertIn("Profile 5", str(ctx.exception))

    def test_duplicate_names_keep_their_old_message(self) -> None:
        names = {"Profile 2": "Dup", "Profile 3": "Dup"}
        with self.assertRaises(BrowserLaunchError) as ctx:
            resolve_profile_dir("edge", "Dup", names, {})
        self.assertIn("2 profiles named", str(ctx.exception))

    def test_a_display_name_pin_keeps_the_name_only_wording(self) -> None:
        with self.assertRaises(BrowserProfileNotFoundError) as ctx:
            resolve_profile_dir(
                "edge", "hcma @ BRK Tech", {"Default": "Work"}, {"Default": "w@x.test"}
            )
        text = str(ctx.exception)
        self.assertIn('no profile named "hcma @ BRK Tech" on this machine', text)
        self.assertNotIn("signed in as that account", text)
        self.assertNotIn("sign one in", text)
        self.assertIn('"Work" (w@x.test)', text)  # the accounts are still listed

    def test_the_ambiguity_message_says_how_to_resolve_a_shared_account(self) -> None:
        names = {"Profile 3": "Twin A", "Profile 4": "Twin B"}
        accounts = {"Profile 3": "twin@x.example", "Profile 4": "twin@x.example"}
        with self.assertRaises(BrowserLaunchError) as ctx:
            resolve_profile_dir("edge", "twin@x.example", names, accounts)
        self.assertIn("Sign one profile out of the shared account", str(ctx.exception))

    def test_an_unknown_account_lists_what_is_here_with_accounts(self) -> None:
        with self.assertRaises(BrowserProfileNotFoundError) as ctx:
            resolve_profile_dir(
                "edge", "nobody@x.example", {"Default": "Work"}, {"Default": "w@x.test"}
            )
        text = str(ctx.exception)
        self.assertIn('no profile named "nobody@x.example"', text)
        self.assertIn("signed in as that account", text)
        self.assertIn('"Work" (w@x.test)', text)


class LaunchByAccountTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        _write_state(self.user_data)

    def test_an_email_opens_the_profile_signed_in_as_it(self) -> None:
        plan = self.plan("me@brk.tech")
        self.assertEqual(plan.profile_dir, "Default")
        self.assertIn("--profile-directory=Default", plan.argv)
        self.assertEqual(self.plan("ME@BRK.TECH").profile_dir, "Default")

    def test_a_name_pin_is_unchanged(self) -> None:
        self.assertEqual(self.plan("No account").profile_dir, "Profile 2")
        self.assertEqual(self.plan("hcma @ BRK Tech").profile_dir, "Default")
        with self.assertRaises(BrowserProfileNotFoundError):
            self.plan("no account")  # names stay case-sensitive

    def test_one_account_on_two_profiles_opens_nothing(self) -> None:
        with self.assertRaises(BrowserLaunchError) as ctx:
            self.plan("twin@x.example")
        self.assertIn("Profile 3", str(ctx.exception))
        self.assertIn("Profile 4", str(ctx.exception))

    def test_a_name_that_is_also_an_email_opens_nothing(self) -> None:
        with self.assertRaises(BrowserLaunchError) as ctx:
            self.plan("me@commons.example")
        self.assertIn("Profile 1", str(ctx.exception))
        self.assertIn("Profile 5", str(ctx.exception))

    def test_an_unknown_email_says_it_may_belong_to_another_machine(self) -> None:
        with self.assertRaises(BrowserProfileNotFoundError) as ctx:
            self.plan("nobody@x.example")
        self.assertIn("different machine", str(ctx.exception))
        self.assertIn("(Me@Brk.Tech)", str(ctx.exception))


class CacheTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        _write_state(self.user_data)

    def _write_cache(self, payload: object) -> None:
        entry = _cache_file(self.cache, self.user_data)
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(json.dumps(payload), encoding="utf-8")

    def test_a_live_read_saves_names_and_accounts_with_the_version(self) -> None:
        _profiles_for_launch(self.user_data, self.cache)
        saved = json.loads(_cache_file(self.cache, self.user_data).read_text("utf-8"))
        self.assertEqual(saved["version"], PROFILE_CACHE_VERSION)
        self.assertEqual(saved["accounts"]["Default"], "Me@Brk.Tech")
        self.assertNotIn("Profile 2", saved["accounts"])  # no account, no entry
        names, accounts = load_profile_cache_details(self.cache, self.user_data) or (
            {},
            None,
        )
        self.assertEqual(names["Profile 2"], "No account")
        self.assertEqual((accounts or {}).get("Profile 1"), "me@commons.example")

    def test_a_denied_read_resolves_an_email_from_the_remembered_list(self) -> None:
        _profiles_for_launch(self.user_data, self.cache)
        with self.deny_reads():
            self.assertEqual(self.plan("me@brk.tech").profile_dir, "Default")
            with self.assertRaises(BrowserLaunchError):
                self.plan("twin@x.example")  # ambiguity survives the cache too

    def test_a_cache_from_before_accounts_still_resolves_names(self) -> None:
        self._write_cache(
            {
                "user_data": str(self.user_data),
                "profiles": {"Default": "hcma @ BRK Tech"},
            }
        )
        self.assertEqual(
            load_profile_cache(self.cache, self.user_data),
            {"Default": "hcma @ BRK Tech"},
        )
        details = load_profile_cache_details(self.cache, self.user_data)
        assert details is not None
        self.assertIsNone(details[1])  # "unknown", not "nobody is signed in"
        with self.deny_reads():
            self.assertEqual(self.plan("hcma @ BRK Tech").profile_dir, "Default")

    def test_an_old_cache_does_not_blame_accounts_for_a_display_name_pin(self) -> None:
        self._write_cache(
            {"user_data": str(self.user_data), "profiles": {"Default": "Other"}}
        )
        with self.deny_reads(), self.assertRaises(BrowserProfileNotFoundError) as ctx:
            self.plan("hcma @ BRK Tech")
        self.assertNotIn("older Bunnify", str(ctx.exception))
        self.assertNotIn("signed in as that account", str(ctx.exception))

    def test_an_old_cache_cannot_resolve_an_email_and_says_how_to_fix_it(self) -> None:
        self._write_cache(
            {
                "user_data": str(self.user_data),
                "profiles": {"Default": "hcma @ BRK Tech"},
            }
        )
        with self.deny_reads(), self.assertRaises(BrowserProfileNotFoundError) as ctx:
            self.plan("me@brk.tech")
        text = str(ctx.exception)
        self.assertIn("older Bunnify", text)
        self.assertIn("links install", text)

    @skipIf(sys.platform == "win32", "POSIX permission bits")
    def test_the_cache_holds_emails_so_it_is_owner_only_even_over_an_old_file(
        self,
    ) -> None:
        self._write_cache({"user_data": str(self.user_data), "profiles": {}})
        entry = _cache_file(self.cache, self.user_data)
        entry.chmod(0o644)
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        _profiles_for_launch(self.user_data, self.cache)
        self.assertEqual(entry.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(entry.parent.glob("*.tmp")), [])

    def test_an_old_cache_never_guesses_an_email_shaped_name(self) -> None:
        self._write_cache(
            {"user_data": str(self.user_data), "profiles": {"Default": "me@x.example"}}
        )
        with self.deny_reads(), self.assertRaises(BrowserProfileNotFoundError) as ctx:
            self.plan("me@x.example")
        self.assertIn("older Bunnify", str(ctx.exception))

    def test_a_live_read_upgrades_an_old_cache_file(self) -> None:
        self._write_cache(
            {
                "user_data": str(self.user_data),
                "profiles": {"Default": "hcma @ BRK Tech"},
            }
        )
        self.plan("me@brk.tech")
        saved = json.loads(_cache_file(self.cache, self.user_data).read_text("utf-8"))
        self.assertEqual(saved["version"], PROFILE_CACHE_VERSION)
        with self.deny_reads():
            self.assertEqual(self.plan("me@brk.tech").profile_dir, "Default")

    def test_odd_account_data_is_ignored_not_fatal(self) -> None:
        for accounts in ("text", ["a"], None, 3):
            self._write_cache(
                {
                    "version": PROFILE_CACHE_VERSION,
                    "profiles": {"Default": "hcma @ BRK Tech"},
                    "accounts": accounts,
                }
            )
            details = load_profile_cache_details(self.cache, self.user_data)
            assert details is not None, accounts
            self.assertIsNone(details[1], msg=repr(accounts))
        self._write_cache(
            {
                "version": PROFILE_CACHE_VERSION,
                "profiles": {"Default": "hcma @ BRK Tech"},
                "accounts": {"Default": 5, "Gone": "x@y.z", "../x": "a@b.c"},
            }
        )
        details = load_profile_cache_details(self.cache, self.user_data)
        assert details is not None
        self.assertEqual(details[1], {})  # bad values and unknown folders dropped

    def test_a_non_integer_version_is_treated_as_an_old_file(self) -> None:
        for version in ("2", True, 1.5, None):
            self._write_cache(
                {
                    "version": version,
                    "profiles": {"Default": "hcma @ BRK Tech"},
                    "accounts": {"Default": "me@brk.tech"},
                }
            )
            details = load_profile_cache_details(self.cache, self.user_data)
            assert details is not None, version
            self.assertIsNone(details[1], msg=repr(version))

    def test_accounts_of_a_deleted_profile_are_dropped(self) -> None:
        save_profile_cache(
            self.cache,
            self.user_data,
            {"Default": "A", "Profile 1": "B"},
            {"Default": "a@x.test", "Profile 1": "b@x.test"},
        )
        (self.user_data / "Profile 1").rmdir()
        details = load_profile_cache_details(self.cache, self.user_data)
        assert details is not None
        self.assertEqual(details, ({"Default": "A"}, {"Default": "a@x.test"}))

    def test_refresh_remembers_the_accounts_too(self) -> None:
        with patch("app.browser_launch.user_data_dir", return_value=self.user_data):
            refresh_profile_cache(
                self.cache,
                platform="darwin",
                find_app=lambda name: "/x" if name == "edge" else None,
            )
        details = load_profile_cache_details(self.cache, self.user_data)
        assert details is not None
        self.assertEqual((details[1] or {}).get("Default"), "Me@Brk.Tech")

    def test_a_denied_read_with_nothing_remembered_is_still_an_access_error(
        self,
    ) -> None:
        with self.deny_reads(), self.assertRaises(BrowserProfilesAccessError):
            _profiles_for_launch(self.user_data, self.cache)
