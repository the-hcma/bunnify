"""Tests for the default-browser check that asks when Bunnify Links is replaced."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.default_browser_guard import (
    BUTTONS_IN_ORDER,
    CHECK_INTERVAL_S,
    PROMPT_INTERVAL_S,
    Choice,
    GuardState,
    Handlers,
    Outcome,
    browser_name,
    check_enabled,
    check_is_due,
    choice_for_button,
    disable_check,
    question,
    read_handlers,
    read_state,
    run_check,
    status_lines,
    write_state,
)
from app.url_handler_app import BUNDLE_ID

OURS = Handlers(http=BUNDLE_ID, https=BUNDLE_ID)
EDGE = Handlers(http=None, https="com.microsoft.edgemac")
ENV = {"BUNNIFY_HOST": "box"}


class _Recorder:
    """Stands in for the alert and the Settings opener, recording each use."""

    def __init__(self, answer: Choice = Choice.LATER) -> None:
        self.answer = answer
        self.asked: list[Handlers] = []
        self.settings_opened = 0
        self.stopped = 0

    def ask(self, handlers: Handlers) -> Choice:
        self.asked.append(handlers)
        return self.answer

    def open_settings(self) -> None:
        self.settings_opened += 1

    def stop(self) -> None:
        self.stopped += 1


def _run(
    state_path: Path,
    recorder: _Recorder,
    *,
    handlers: Handlers,
    now: float = 1_000_000.0,
    installed: bool = True,
    enabled: bool = True,
    rules: bool = False,
) -> Outcome:
    return run_check(
        readable=lambda: True,
        installed=installed,
        ask=recorder.ask,
        open_settings=recorder.open_settings,
        enabled=lambda: enabled,
        handlers=lambda: handlers,
        rules_configured=lambda: rules,
        stop_checking=recorder.stop,
        state_path=state_path,
        now=now,
    )


class HandlersTests(TestCase):
    def test_ok_only_when_both_schemes_go_to_bunnify_links(self) -> None:
        self.assertTrue(OURS.ok)
        self.assertTrue(Handlers(BUNDLE_ID.upper(), BUNDLE_ID).ok)
        self.assertFalse(Handlers(http=None, https=BUNDLE_ID).ok)
        self.assertFalse(Handlers(http=BUNDLE_ID, https="com.apple.safari").ok)

    def test_describe_names_a_missing_handler(self) -> None:
        self.assertEqual(
            EDGE.describe(),
            "http -> the system default, https -> com.microsoft.edgemac",
        )

    def test_read_handlers_looks_up_each_scheme(self) -> None:
        seen: list[str] = []

        def detect(scheme: str) -> str | None:
            seen.append(scheme)
            return {"http": None, "https": "com.microsoft.edgemac"}[scheme]

        self.assertEqual(read_handlers(detect=detect), EDGE)
        self.assertEqual(seen, ["http", "https"])


class CheckEnabledTests(TestCase):
    def _config(self, text: str) -> tuple[TemporaryDirectory[str], Path]:
        tmp = TemporaryDirectory()
        path = Path(tmp.name) / "config.toml"
        path.write_text(text, encoding="utf-8")
        return tmp, path

    def test_on_by_default_and_without_a_config_file(self) -> None:
        with TemporaryDirectory() as tmp:
            self.assertTrue(
                check_enabled(env_path=Path(tmp) / "missing.toml", environ=ENV)
            )

    def test_top_level_false_turns_it_off_for_every_host(self) -> None:
        tmp, path = self._config("default_browser_check = false\n")
        with tmp:
            self.assertFalse(check_enabled(env_path=path, environ=ENV))

    def test_this_hosts_setting_wins_over_the_top_level(self) -> None:
        tmp, path = self._config(
            "default_browser_check = false\n\n"
            "[hosts.box]\ndefault_browser_check = true\n"
        )
        with tmp:
            self.assertTrue(check_enabled(env_path=path, environ=ENV))
            self.assertFalse(
                check_enabled(env_path=path, environ={"BUNNIFY_HOST": "other"})
            )

    def test_an_unreadable_config_keeps_the_check_on(self) -> None:
        tmp, path = self._config("this is = = not toml\n")
        with tmp:
            self.assertTrue(check_enabled(env_path=path, environ=ENV))

    def test_disable_check_turns_it_off_for_this_host_only(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            disable_check(env_path=path, environ=ENV)
            self.assertFalse(check_enabled(env_path=path, environ=ENV))
            self.assertTrue(
                check_enabled(env_path=path, environ={"BUNNIFY_HOST": "other"})
            )
            self.assertIn("[hosts.box]", path.read_text(encoding="utf-8"))


class StateTests(TestCase):
    def test_round_trip(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "state.json"
            state = GuardState(was_default=True, last_checked=5.0, last_prompted=7.5)
            write_state(path, state)
            self.assertEqual(read_state(path), state)

    def test_missing_or_damaged_file_is_a_fresh_start(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self.assertEqual(read_state(path), GuardState())
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(read_state(path), GuardState())
            path.write_text("[1, 2]", encoding="utf-8")
            self.assertEqual(read_state(path), GuardState())
            path.write_text('{"was_default": "yes", "last_checked": true}')
            self.assertEqual(read_state(path), GuardState())

    def test_unwritable_location_is_quiet(self) -> None:
        with TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x", encoding="utf-8")
            write_state(blocker / "state.json", GuardState(was_default=True))

    def test_check_is_due_after_a_day_or_with_no_record(self) -> None:
        self.assertTrue(check_is_due(GuardState(), now=10.0))
        recent = GuardState(last_checked=100.0)
        self.assertFalse(check_is_due(recent, now=100.0 + CHECK_INTERVAL_S - 1))
        self.assertTrue(check_is_due(recent, now=100.0 + CHECK_INTERVAL_S))


class RunCheckTests(TestCase):
    def test_the_hourly_tick_only_checks_when_a_day_has_passed(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True, last_checked=100.0))
            recorder = _Recorder()

            def tick(now: float) -> Outcome:
                return run_check(
                    readable=lambda: True,
                    installed=True,
                    ask=recorder.ask,
                    open_settings=recorder.open_settings,
                    enabled=lambda: True,
                    handlers=lambda: EDGE,
                    rules_configured=lambda: False,
                    state_path=path,
                    now=now,
                    only_if_due=True,
                )

            self.assertEqual(tick(100.0 + CHECK_INTERVAL_S - 1), Outcome.NOT_DUE)
            self.assertEqual(recorder.asked, [])
            self.assertEqual(tick(100.0 + CHECK_INTERVAL_S), Outcome.ASKED_LATER)
            self.assertEqual(len(recorder.asked), 1)

    def test_an_unwritable_state_file_still_asks_at_most_once_a_day(self) -> None:
        with TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x", encoding="utf-8")
            path = blocker / "state.json"  # cannot be created: its parent is a file
            recorder = _Recorder()

            def tick(now: float) -> Outcome:
                return run_check(
                    readable=lambda: True,
                    installed=True,
                    ask=recorder.ask,
                    open_settings=recorder.open_settings,
                    enabled=lambda: True,
                    handlers=lambda: EDGE,
                    rules_configured=lambda: True,
                    state_path=path,
                    now=now,
                    only_if_due=True,
                )

            start = 7_000_000.0
            self.assertEqual(tick(start), Outcome.ASKED_LATER)
            self.assertFalse(path.exists())
            for hour in range(1, 24):
                self.assertEqual(tick(start + hour * 3600), Outcome.NOT_DUE)
            self.assertEqual(len(recorder.asked), 1)
            self.assertEqual(tick(start + CHECK_INTERVAL_S), Outcome.ASKED_LATER)
            self.assertEqual(len(recorder.asked), 2)

    def test_the_start_up_check_runs_even_when_one_ran_recently(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True, last_checked=999_999.0))
            recorder = _Recorder()
            self.assertEqual(
                _run(path, recorder, handlers=EDGE, now=1_000_000.0),
                Outcome.ASKED_LATER,
            )

    def test_disabled_check_does_nothing_and_never_asks(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            recorder = _Recorder()
            outcome = _run(path, recorder, handlers=EDGE, enabled=False, rules=True)
            self.assertEqual(outcome, Outcome.DISABLED)
            self.assertEqual(recorder.asked, [])
            self.assertFalse(path.exists())

    def test_app_that_is_not_installed_is_not_checked(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder = _Recorder()
            outcome = _run(
                Path(tmp) / "s.json",
                recorder,
                handlers=EDGE,
                installed=False,
                rules=True,
            )
            self.assertEqual(outcome, Outcome.NOT_INSTALLED)
            self.assertEqual(recorder.asked, [])

    def test_default_that_is_still_ours_is_remembered_and_quiet(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            recorder = _Recorder()
            self.assertEqual(_run(path, recorder, handlers=OURS), Outcome.OK)
            self.assertEqual(recorder.asked, [])
            self.assertEqual(
                read_state(path),
                GuardState(was_default=True, last_checked=1_000_000.0),
            )

    def test_someone_who_never_used_the_routing_is_not_asked(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder = _Recorder()
            outcome = _run(Path(tmp) / "s.json", recorder, handlers=EDGE)
            self.assertEqual(outcome, Outcome.UNUSED)
            self.assertEqual(recorder.asked, [])

    def test_configured_url_rules_count_as_using_the_routing(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder = _Recorder()
            outcome = _run(Path(tmp) / "s.json", recorder, handlers=EDGE, rules=True)
            self.assertEqual(outcome, Outcome.ASKED_LATER)
            self.assertEqual(recorder.asked, [EDGE])

    def test_a_lost_default_is_asked_about_once_a_day(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder()
            start = 5_000_000.0
            self.assertEqual(
                _run(path, recorder, handlers=EDGE, now=start), Outcome.ASKED_LATER
            )
            self.assertEqual(
                _run(path, recorder, handlers=EDGE, now=start + PROMPT_INTERVAL_S - 1),
                Outcome.QUIET,
            )
            self.assertEqual(len(recorder.asked), 1)
            self.assertEqual(
                _run(path, recorder, handlers=EDGE, now=start + PROMPT_INTERVAL_S),
                Outcome.ASKED_LATER,
            )
            self.assertEqual(len(recorder.asked), 2)

    def test_a_restart_after_an_alert_does_not_postpone_the_reminder(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder(Choice.LATER)
            start = 5_000_000.0
            _run(path, recorder, handlers=EDGE, now=start)
            # A restart 23 hours later checks once without the due gate.
            restart = start + PROMPT_INTERVAL_S - 3600
            self.assertEqual(
                _run(path, recorder, handlers=EDGE, now=restart), Outcome.QUIET
            )
            # The hourly poll at hour 24 is due and asks again.
            self.assertEqual(
                run_check(
                    readable=lambda: True,
                    installed=True,
                    ask=recorder.ask,
                    open_settings=recorder.open_settings,
                    enabled=lambda: True,
                    handlers=lambda: EDGE,
                    rules_configured=lambda: False,
                    stop_checking=recorder.stop,
                    state_path=path,
                    now=start + PROMPT_INTERVAL_S,
                    only_if_due=True,
                ),
                Outcome.ASKED_LATER,
            )
            self.assertEqual(len(recorder.asked), 2)

    def test_an_unreadable_handler_file_is_not_a_takeover(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder()
            outcome = run_check(
                installed=True,
                ask=recorder.ask,
                open_settings=recorder.open_settings,
                enabled=lambda: True,
                handlers=lambda: Handlers(http=None, https=None),
                readable=lambda: False,
                rules_configured=lambda: False,
                state_path=path,
                now=1_000_000.0,
            )
            self.assertEqual(outcome, Outcome.UNREADABLE)
            self.assertEqual(recorder.asked, [])
            self.assertIsNone(read_state(path).last_prompted)

    def test_restore_opens_settings_and_switches_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder(Choice.RESTORE)
            self.assertEqual(_run(path, recorder, handlers=EDGE), Outcome.ASKED_RESTORE)
            self.assertEqual(recorder.settings_opened, 1)
            self.assertEqual(recorder.stopped, 0)

    def test_a_config_that_cannot_be_written_is_reported_not_raised(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))

            def refuse() -> None:
                raise OSError("read-only")

            outcome = run_check(
                readable=lambda: True,
                installed=True,
                ask=lambda _handlers: Choice.CHANGED_ON_PURPOSE,
                open_settings=lambda: None,
                enabled=lambda: True,
                handlers=lambda: EDGE,
                rules_configured=lambda: False,
                stop_checking=refuse,
                state_path=path,
                now=1_000_000.0,
            )
            self.assertEqual(outcome, Outcome.ASKED_STOP_FAILED)
            # It still counts as asked, so the person is not asked again for a day.
            self.assertEqual(read_state(path).last_prompted, 1_000_000.0)

    def test_changed_on_purpose_stops_checking_on_this_host(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder(Choice.CHANGED_ON_PURPOSE)
            self.assertEqual(_run(path, recorder, handlers=EDGE), Outcome.ASKED_STOPPED)
            self.assertEqual(recorder.stopped, 1)
            self.assertEqual(recorder.settings_opened, 0)

    def test_the_app_environment_decides_the_setting_and_where_the_opt_out_goes(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            environ = {"BUNNIFY_HOST": "box", "XDG_CONFIG_HOME": tmp}
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder(Choice.CHANGED_ON_PURPOSE)
            outcome = run_check(
                readable=lambda: True,
                installed=True,
                ask=recorder.ask,
                open_settings=recorder.open_settings,
                handlers=lambda: EDGE,
                state_path=path,
                now=1_000_000.0,
                environ=environ,
            )
            self.assertEqual(outcome, Outcome.ASKED_STOPPED)
            self.assertFalse(check_enabled(environ=environ))
            self.assertIn(
                "[hosts.box]", (Path(tmp) / "bunnify" / "config.toml").read_text()
            )
            again = run_check(
                readable=lambda: True,
                installed=True,
                ask=recorder.ask,
                open_settings=recorder.open_settings,
                handlers=lambda: EDGE,
                state_path=path,
                now=2_000_000.0,
                environ=environ,
            )
            self.assertEqual(again, Outcome.DISABLED)

    def test_later_asks_again_only_after_the_interval(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True))
            recorder = _Recorder(Choice.LATER)
            self.assertEqual(_run(path, recorder, handlers=EDGE), Outcome.ASKED_LATER)
            self.assertEqual(recorder.settings_opened, 0)
            self.assertEqual(recorder.stopped, 0)

    def test_regaining_the_default_keeps_the_prompt_time(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_state(path, GuardState(was_default=True, last_prompted=42.0))
            _run(path, _Recorder(), handlers=OURS)
            self.assertEqual(read_state(path).last_prompted, 42.0)


class QuestionTests(TestCase):
    def test_question_names_the_browser_that_took_over(self) -> None:
        both = Handlers(http="com.microsoft.edgemac", https="com.microsoft.edgemac")
        title, text = question(both)
        self.assertIn("no longer your default web browser", title)
        self.assertIn("Links now go to Edge, so clicked links skip", text)
        self.assertNotIn("com.microsoft.edgemac", text)
        self.assertIn("on purpose", text)
        self.assertIn("Desktop & Dock > Default web browser", text)

    def test_question_names_each_scheme_when_they_differ(self) -> None:
        _title, text = question(EDGE)
        self.assertIn("http goes to the system default and https to Edge", text)
        self.assertNotIn("no handler", text)

    def test_a_split_default_names_our_own_app_in_plain_words(self) -> None:
        _title, text = question(Handlers(http=BUNDLE_ID, https="com.apple.safari"))
        self.assertIn(
            "Links are split between apps: "
            "http goes to Bunnify Links and https to Safari",
            text,
        )
        self.assertNotIn(BUNDLE_ID, text)

    def test_the_same_browser_in_a_different_case_is_one_browser(self) -> None:
        _title, text = question(
            Handlers(http="com.microsoft.EdgeMac", https="com.microsoft.edgemac")
        )
        self.assertIn("Links now go to Edge, so", text)

    def test_an_unknown_browser_in_a_different_case_is_one_app(self) -> None:
        _title, text = question(
            Handlers(http="com.Example.Browser", https="com.example.browser")
        )
        self.assertIn("Links now go to com.Example.Browser, so", text)
        self.assertNotIn("split", text)

    def test_unknown_browsers_keep_their_bundle_id(self) -> None:
        self.assertEqual(
            browser_name("com.example.newbrowser"), "com.example.newbrowser"
        )
        self.assertEqual(browser_name("COM.GOOGLE.CHROME"), "Chrome")
        self.assertEqual(browser_name(None), "the system default")


class ButtonTests(TestCase):
    def test_buttons_answer_restore_then_on_purpose_then_later(self) -> None:
        self.assertEqual(
            [choice for _title, choice in BUTTONS_IN_ORDER],
            [Choice.RESTORE, Choice.CHANGED_ON_PURPOSE, Choice.LATER],
        )
        self.assertEqual(choice_for_button(0), Choice.RESTORE)
        self.assertEqual(choice_for_button(1), Choice.CHANGED_ON_PURPOSE)
        self.assertEqual(choice_for_button(2), Choice.LATER)

    def test_a_dismissed_or_unknown_button_means_later(self) -> None:
        self.assertEqual(choice_for_button(-1), Choice.LATER)
        self.assertEqual(choice_for_button(3), Choice.LATER)

    def test_the_first_button_restores_and_names_the_app(self) -> None:
        self.assertEqual(BUTTONS_IN_ORDER[0][0], "Restore Bunnify Links")


class StatusLinesTests(TestCase):
    def test_ok_and_mismatch_lines(self) -> None:
        self.assertEqual(
            status_lines(OURS, enabled=True),
            [
                "default_browser: Bunnify Links (http and https)",
                "default_browser_check: on",
            ],
        )
        self.assertEqual(
            status_lines(EDGE, enabled=False),
            [
                "default_browser: not Bunnify Links "
                "(http -> the system default, https -> com.microsoft.edgemac)",
                "default_browser_check: off",
            ],
        )
