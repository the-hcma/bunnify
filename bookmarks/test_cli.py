"""Tests for the Bunnify CLI client and resolve/keys APIs."""

from __future__ import annotations

import importlib
import sys
from io import StringIO
from types import MappingProxyType
from unittest.mock import ANY, MagicMock, patch

from click.testing import CliRunner
from django.test import Client, SimpleTestCase, TestCase, override_settings

from app import interactive
from app.cli import _run, matching_keys
from app.client import ClientError, KeyEntry, ResolvedShortcut, parse_keys_payload
from app.completion_spec import ParamCompleteSpec
from app.onboard import InstallState
from app.server_agent import ServerOrigin

from .models import Bookmark

_github_release_patcher = patch(
    "app.cli._github_latest_release_version", return_value=None
)
_no_links_app_patcher = patch(
    "app.url_handler_app.handler_status",
    return_value=MagicMock(installed=False),
)


def setUpModule() -> None:
    # `bunnify upgrade` asks GitHub for the latest release; never reach the network.
    _github_release_patcher.start()
    # `bunnify status` also reads the Links app; never the developer's real one.
    _no_links_app_patcher.start()


def tearDownModule() -> None:
    _no_links_app_patcher.stop()
    _github_release_patcher.stop()


def _healthy_status(
    *,
    version: str = "0.3.0",
    commit: str = "abc123456789",
    ok: bool = True,
):
    from app.client import HealthStatus

    return HealthStatus(
        ok=ok,
        version=version if ok else None,
        commit=commit if ok else None,
    )


class ClientHealthTests(TestCase):
    def test_check_health_accepts_exact_ok_body_case_insensitively(self) -> None:
        from app.client import check_health

        class Response:
            status = 200
            headers = {"Content-Type": "text/plain"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b" OK \n"

        with patch("urllib.request.urlopen", return_value=Response()) as urlopen:
            self.assertTrue(check_health("https://bunnify.example/"))

        self.assertEqual(
            urlopen.call_args.args[0].full_url, "https://bunnify.example/health"
        )
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 2.0)
        self.assertIn(
            "application/json",
            urlopen.call_args.args[0].headers.get("Accept", ""),
        )

    def test_fetch_health_parses_json_version_and_commit(self) -> None:
        import json

        from app.client import fetch_health

        class Response:
            status = 200
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "status": "ok",
                        "version": "0.3.0",
                        "commit": "abcdef123456",
                    }
                ).encode()

        with patch("urllib.request.urlopen", return_value=Response()):
            health = fetch_health("https://bunnify.example/")

        self.assertTrue(health.ok)
        self.assertEqual(health.version, "0.3.0")
        self.assertEqual(health.commit, "abcdef123456")

    def test_check_health_returns_false_for_network_errors(self) -> None:
        import urllib.error

        from app.client import check_health

        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("offline"),
        ):
            self.assertFalse(check_health("https://bunnify.example"))


class ResolveApiTests(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        Bookmark.objects.create(
            key="gh", description="GitHub", url="https://github.com"
        )
        Bookmark.objects.create(
            key="pr",
            description="Pull Request",
            url="https://github.com/#{repo}/pull/#{pr_number}",
            defaults={"repo": "default-org/default-repo"},
        )

    def test_resolve_bookmark(self) -> None:
        response = self.client.get("/api/resolve/", {"q": "gh", "strict": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["url"], "https://github.com")
        self.assertEqual(data["kind"], "bookmark")
        self.assertEqual(data["key"], "gh")

    def test_resolve_strict_unknown(self) -> None:
        response = self.client.get("/api/resolve/", {"q": "nope", "strict": "1"})
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertIn("Unknown shortcut", data["error"])

    def test_resolve_strict_rejects_htt_prefix_without_scheme(self) -> None:
        response = self.client.get("/api/resolve/", {"q": "htt", "strict": "1"})
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertIn("Unknown shortcut", data["error"])

    def test_resolve_direct_https_url(self) -> None:
        response = self.client.get(
            "/api/resolve/", {"q": "https://example.com/x", "strict": "1"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["url"], "https://example.com/x")
        self.assertEqual(data["kind"], "direct_url")

    def test_resolve_direct_url_normalizes_uppercase_scheme(self) -> None:
        response = self.client.get(
            "/api/resolve/", {"q": "HTTP://Example.COM/Path", "strict": "1"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["url"], "http://Example.COM/Path")
        self.assertEqual(data["kind"], "direct_url")

    def test_resolve_bookmark_preserves_absolute_non_http_scheme(self) -> None:
        Bookmark.objects.create(
            key="ftp",
            description="FTP example",
            url="ftp://example.com/file.txt",
        )
        response = self.client.get("/api/resolve/", {"q": "ftp", "strict": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["url"], "ftp://example.com/file.txt")
        self.assertEqual(data["kind"], "bookmark")
        self.assertEqual(data["key"], "ftp")

    def test_resolve_special_absolute(self) -> None:
        response = self.client.get("/api/resolve/", {"q": "h", "strict": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["url"].endswith("/list/"))
        self.assertEqual(data["kind"], "special")

    @override_settings(FORCE_SCRIPT_NAME="/bunnify")
    def test_resolve_special_preserves_script_prefix(self) -> None:
        response = self.client.get(
            "/api/resolve/",
            {"q": "h", "strict": "1"},
            SCRIPT_NAME="/bunnify",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["url"], "http://testserver/bunnify/list/")

    def test_keys_endpoint(self) -> None:
        response = self.client.get("/api/keys/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("h", data["keys"])
        self.assertIn("cmd", data["keys"])
        self.assertIn("gh", data["keys"])
        self.assertIn("pr", data["keys"])
        entries = {item["key"]: item for item in data["entries"]}
        self.assertEqual(entries["gh"]["description"], "GitHub")
        self.assertEqual(entries["gh"]["url"], "https://github.com")
        self.assertEqual(entries["gh"]["params"], [])
        self.assertEqual(entries["pr"]["params"], ["repo", "pr_number"])
        self.assertEqual(entries["pr"]["optional_params"], ["repo"])
        self.assertNotIn("defaults", entries["pr"])
        self.assertEqual(entries["h"]["url"], "/list/")
        self.assertEqual(entries["cmd"]["description"], "Command palette")

    def test_keys_endpoint_includes_complete(self) -> None:
        Bookmark.objects.create(
            key="repoh",
            description="the-hcma GitHub repo",
            url="https://github.com/the-hcma/#{repo}",
            complete={
                "repo": {"kind": "github_repo", "org": "the-hcma"},
            },
        )
        response = self.client.get("/api/keys/")
        self.assertEqual(response.status_code, 200)
        entries = {item["key"]: item for item in response.json()["entries"]}
        self.assertEqual(
            entries["repoh"]["complete"],
            {"repo": {"kind": "github_repo", "org": "the-hcma"}},
        )


class CliUnitTests(TestCase):
    def test_matching_keys(self) -> None:
        keys = ["g", "gh", "pr", "printer"]
        self.assertEqual(matching_keys(keys, "g"), ["g", "gh"])
        self.assertEqual(matching_keys(keys, "pr"), ["pr", "printer"])
        self.assertEqual(matching_keys(keys, "PR"), ["pr", "printer"])

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_keys")
    def test_direct_open(
        self,
        mock_fetch_keys,
        mock_resolve,
    ) -> None:
        mock_fetch_keys.return_value = ["gh", "pr"]
        mock_resolve.return_value = ResolvedShortcut(
            url="https://github.com", kind="bookmark", key="gh"
        )
        opened: list[str] = []

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=("gh",),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                )

        self.assertEqual(opened, ["https://github.com"])
        mock_resolve.assert_called_once_with(
            "gh", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_key_entries")
    def test_interactive_open(
        self,
        mock_fetch_entries,
        mock_resolve,
    ) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="gh")]
        mock_resolve.return_value = ResolvedShortcut(
            url="https://github.com", kind="bookmark", key="gh"
        )
        opened: list[str] = []
        responses = iter(["gh", "quit"])

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    input_fn=lambda _prompt: next(responses),
                )

        self.assertEqual(opened, ["https://github.com"])
        mock_resolve.assert_called_once_with(
            "gh", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.fetch_key_entries")
    def test_repl_starts_spotty_bunny_on_macos(self, mock_fetch_entries) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="gh")]
        captured = StringIO()
        mock_session = MagicMock()
        mock_session.prompt.side_effect = EOFError()
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch(
                "app.spotty_bunny_launch.ensure_spotty_bunny_running",
                return_value=True,
            ) as ensure,
            patch("sys.stdout", captured),
            patch("app.cli.ensure_github_authenticated", return_value=None),
            patch(
                "app.cli.create_repl_session",
                return_value=(mock_session, MagicMock()),
            ),
        ):
            _run(
                shortcut_args=(),
                base_url="http://127.0.0.1:8000",
                list_keys=False,
                use_fzf=False,
                fzf_query="",
                print_url=False,
                open_browser=False,
                input_fn=None,
            )
        ensure.assert_called_once()
        self.assertIn("Spotty Bunny overlay ready", captured.getvalue())

    @patch("app.cli.fetch_key_entries")
    def test_repl_banner_includes_version(self, mock_fetch_entries) -> None:
        from app.version import build_version

        mock_fetch_entries.return_value = [KeyEntry(key="gh")]
        captured = StringIO()
        with patch("sys.stdout", captured):
            _run(
                shortcut_args=(),
                base_url="http://127.0.0.1:8000",
                list_keys=False,
                use_fzf=False,
                fzf_query="",
                print_url=False,
                open_browser=False,
                input_fn=lambda _prompt: "quit",
            )
        output = captured.getvalue()
        self.assertIn(build_version(), output)
        self.assertIn("interactive", output)

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_key_entries")
    def test_interactive_loop_runs_multiple_commands(
        self,
        mock_fetch_entries,
        mock_resolve,
    ) -> None:
        mock_fetch_entries.return_value = [
            KeyEntry(key="gh"),
            KeyEntry(key="pr"),
        ]
        mock_resolve.side_effect = [
            ResolvedShortcut(url="https://github.com", kind="bookmark", key="gh"),
            ResolvedShortcut(
                url="https://github.com/org/repo/pull/1",
                kind="bookmark",
                key="pr",
            ),
        ]
        opened: list[str] = []
        responses = iter(["gh", "pr 1", "quit"])

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    input_fn=lambda _prompt: next(responses),
                )

        self.assertEqual(
            opened,
            ["https://github.com", "https://github.com/org/repo/pull/1"],
        )
        self.assertEqual(mock_resolve.call_count, 2)

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_key_entries")
    def test_interactive_error_continues_loop(
        self,
        mock_fetch_entries,
        mock_resolve,
    ) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="gh")]
        mock_resolve.side_effect = [
            ClientError("Unknown shortcut"),
            ResolvedShortcut(url="https://github.com", kind="bookmark", key="gh"),
        ]
        opened: list[str] = []
        responses = iter(["nope", "gh", "quit"])

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        stderr = StringIO()
        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", stderr):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    input_fn=lambda _prompt: next(responses),
                )

        self.assertEqual(opened, ["https://github.com"])
        self.assertIn("Unknown shortcut", stderr.getvalue())

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_keys")
    def test_ambiguous_prefix_uses_fzf(
        self,
        mock_fetch_keys,
        mock_resolve,
    ) -> None:
        mock_fetch_keys.return_value = ["pr", "printer"]
        mock_resolve.return_value = ResolvedShortcut(
            url="http://printer.example", kind="bookmark", key="printer"
        )
        opened: list[str] = []

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        def fake_fzf(keys: list[str], query: str = "") -> str | None:
            self.assertEqual(keys, ["pr", "printer"])
            self.assertEqual(query, "p")
            return "printer"

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=("p",),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    fzf_picker=fake_fzf,
                )

        self.assertEqual(opened, ["http://printer.example"])
        mock_resolve.assert_called_once_with(
            "printer", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_keys")
    def test_unique_prefix_expands(
        self,
        mock_fetch_keys,
        mock_resolve,
    ) -> None:
        mock_fetch_keys.return_value = ["pr", "printer"]
        mock_resolve.return_value = ResolvedShortcut(
            url="http://printer.example", kind="bookmark", key="printer"
        )
        opened: list[str] = []

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=("pri",),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    fzf_picker=lambda *_a, **_k: self.fail("fzf should not run"),
                )

        self.assertEqual(opened, ["http://printer.example"])
        mock_resolve.assert_called_once_with(
            "printer", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.fetch_keys")
    def test_list_keys(self, mock_fetch_keys) -> None:
        mock_fetch_keys.return_value = ["h", "gh"]
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            _run(
                shortcut_args=(),
                base_url="http://127.0.0.1:8000",
                list_keys=True,
                use_fzf=False,
                fzf_query="",
                print_url=False,
                open_browser=False,
            )
        self.assertEqual(stdout.getvalue().splitlines(), ["h", "gh"])

    @patch("app.cli.bootstrap_github_completion_cache")
    @patch("app.cli.suggest_param_values")
    @patch("app.cli.ensure_github_authenticated")
    @patch("app.cli.fetch_key_entries")
    def test_complete_param_emits_candidates(
        self,
        mock_fetch_key_entries,
        mock_ensure_github,
        mock_suggest,
        mock_bootstrap,
    ) -> None:
        from app.cli import _run

        mock_fetch_key_entries.return_value = [
            KeyEntry(
                key="repoh",
                description="the-hcma GitHub repo",
                url="https://github.com/the-hcma/#{repo}",
                params=("repo",),
                complete=MappingProxyType(
                    {
                        "repo": ParamCompleteSpec(
                            kind="github_repo",
                            org="the-hcma",
                        ),
                    }
                ),
            )
        ]
        mock_ensure_github.return_value = "test-token"
        mock_suggest.return_value = ["bunnify", "domesti-bot"]

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            _run(
                shortcut_args=(),
                base_url="http://127.0.0.1:8000",
                list_keys=False,
                complete_param_key="repoh",
                complete_prefix="bun",
                use_fzf=False,
                fzf_query="",
                print_url=False,
                open_browser=False,
            )
        self.assertEqual(
            stdout.getvalue().splitlines(),
            ["bunnify", "domesti-bot"],
        )
        mock_suggest.assert_called_once()
        call_kwargs = mock_suggest.call_args.kwargs
        self.assertEqual(call_kwargs["param_name"], "repo")
        self.assertEqual(call_kwargs["prefix"], "bun")
        self.assertEqual(call_kwargs["filled_args"], [])

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_keys")
    def test_fzf_mode_preserves_params(
        self,
        mock_fetch_keys,
        mock_resolve,
    ) -> None:
        mock_fetch_keys.return_value = ["gh", "pr"]
        mock_resolve.return_value = ResolvedShortcut(
            url="https://github.com/org/repo/pull/12345",
            kind="bookmark",
            key="pr",
        )

        def fake_fzf(keys: list[str], query: str = "") -> str | None:
            self.assertEqual(keys, ["gh", "pr"])
            self.assertEqual(query, "")
            return "pr"

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=("12345",),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=True,
                    fzf_query="",
                    print_url=True,
                    open_browser=False,
                    fzf_picker=fake_fzf,
                )

        mock_resolve.assert_called_once_with(
            "pr 12345", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_keys")
    def test_fzf_mode_uses_explicit_query_seed(
        self,
        mock_fetch_keys,
        mock_resolve,
    ) -> None:
        mock_fetch_keys.return_value = ["gh", "pr"]
        mock_resolve.return_value = ResolvedShortcut(
            url="https://github.com", kind="bookmark", key="gh"
        )

        def fake_fzf(keys: list[str], query: str = "") -> str | None:
            self.assertEqual(keys, ["gh", "pr"])
            self.assertEqual(query, "g")
            return "gh"

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=True,
                    fzf_query="g",
                    print_url=True,
                    open_browser=False,
                    fzf_picker=fake_fzf,
                )

        mock_resolve.assert_called_once_with(
            "gh", base_url="http://127.0.0.1:8000", strict=True
        )

    @patch("app.cli.fetch_key_entries")
    def test_cancel_interactive(self, mock_fetch_entries) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="gh")]

        def eof(_prompt: str) -> str:
            raise EOFError

        # EOF leaves the REPL; empty lines are skipped (same as real REPL).
        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    input_fn=eof,
                )

    @patch("app.cli.fetch_key_entries")
    def test_interactive_skips_empty_lines(self, mock_fetch_entries) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="gh")]
        responses = iter(["", "   ", "quit"])

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    input_fn=lambda _prompt: next(responses),
                )

    def test_read_shortcut_query_falls_back_without_readline(self) -> None:
        with patch("app.interactive.readline_module", None):
            with patch("builtins.input", return_value="gh"):
                self.assertEqual(
                    interactive.read_shortcut_query(keys=["gh"]),
                    "gh",
                )

    def test_cli_imports_without_readline(self) -> None:
        original_import = __import__

        def fake_import(
            name: str,
            globals=None,
            locals=None,
            fromlist=(),
            level: int = 0,
        ):
            if name == "readline":
                raise ModuleNotFoundError(name)
            return original_import(name, globals, locals, fromlist, level)

        original_modules = {
            name: sys.modules.get(name) for name in ("app.cli", "app.interactive")
        }
        try:
            for name in original_modules:
                sys.modules.pop(name, None)
            with patch("builtins.__import__", side_effect=fake_import):
                cli_module = importlib.import_module("app.cli")
            self.assertTrue(hasattr(cli_module, "_run"))
        finally:
            for name in ("app.cli", "app.interactive"):
                sys.modules.pop(name, None)
            for name, module in original_modules.items():
                if module is not None:
                    sys.modules[name] = module


class EnsureSpottyAfterSetupTests(SimpleTestCase):
    def test_ensure_spotty_after_setup_warns_when_still_mismatched(self) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=True),
            patch("app.spotty_bunny_launch.spotty_bunny_is_running", return_value=True),
            patch("app.cli.ensure_local_spotty_aligned"),
            patch("app.cli.running_spotty_commit", return_value=(True, "oldspotty1")),
            patch("app.cli.get_build_info", return_value=("0.10.0", "newnewnewnew")),
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "n",
                theme=Theme(enabled=False),
            )
        joined = "\n".join(messages)
        self.assertIn("still running an older build", joined)
        self.assertNotIn("✓ Spotty Bunny is running", joined)

    def test_ensure_spotty_after_setup_ok_when_aligned(self) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=True),
            patch("app.spotty_bunny_launch.spotty_bunny_is_running", return_value=True),
            patch("app.cli.ensure_local_spotty_aligned"),
            patch(
                "app.cli.running_spotty_commit",
                return_value=(True, "newnewnewnew"),
            ),
            patch("app.cli.get_build_info", return_value=("0.10.0", "newnewnewnew")),
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "y",
                theme=Theme(enabled=False),
            )
        self.assertIn("✓ Spotty Bunny is running", "\n".join(messages))

    def test_ensure_spotty_after_setup_offers_install_when_missing_accepted(
        self,
    ) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=False),
            patch(
                "app.spotty_bunny_launch.spotty_bunny_is_running", return_value=False
            ),
            patch("app.spotty_bunny_agent.install_agent", return_value=0) as install,
        ):
            prompt_fn = lambda _message: "y"  # noqa: E731
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=prompt_fn,
                theme=Theme(enabled=False),
            )
        # Pins the macOS branch's contractual prompt_fn forwarding (TCC
        # re-verification) -- a plain assert_called_once() would stay green
        # even if this were silently dropped.
        install.assert_called_once_with(print_err=messages.append, prompt_fn=prompt_fn)
        self.assertIn("✓ Spotty Bunny installed", "\n".join(messages))

    def test_ensure_spotty_after_setup_offers_install_when_missing_declined(
        self,
    ) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=False),
            patch(
                "app.spotty_bunny_launch.spotty_bunny_is_running", return_value=False
            ),
            patch("app.spotty_bunny_agent.install_agent") as install,
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "n",
                theme=Theme(enabled=False),
            )
        install.assert_not_called()
        self.assertIn("bunnify spotty-bunny install", "\n".join(messages))

    def test_ensure_spotty_after_setup_install_failure_warns(self) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=False),
            patch(
                "app.spotty_bunny_launch.spotty_bunny_is_running", return_value=False
            ),
            patch("app.spotty_bunny_agent.install_agent", return_value=1),
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "y",
                theme=Theme(enabled=False),
            )
        joined = "\n".join(messages)
        self.assertIn("install failed", joined)
        self.assertIn("bunnify spotty-bunny install", joined)

    def test_ensure_spotty_after_setup_offers_install_on_windows(self) -> None:
        """Regression (#467): this used to bail unconditionally on any
        non-darwin platform, so Windows never got the install hint at all."""
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "win32"),
            patch(
                "app.spotty_bunny_agent_win32.is_agent_installed", return_value=False
            ),
            patch(
                "app.spotty_bunny_launch.spotty_bunny_is_running", return_value=False
            ),
            patch(
                "app.spotty_bunny_agent_win32.install_agent", return_value=0
            ) as install,
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "y",
                theme=Theme(enabled=False),
            )
        # Pins the win32 branch's call shape -- app.spotty_bunny_agent_win32.
        # install_agent() has no prompt_fn parameter (no TCC equivalent), so
        # a plain assert_called_once() would stay green even if the macOS
        # kwargs were ever unified into this branch, which would crash
        # `bunnify setup` on Windows with an unexpected-keyword-argument
        # TypeError right after the config was saved.
        install.assert_called_once_with(print_err=messages.append)
        self.assertIn("✓ Spotty Bunny installed", "\n".join(messages))

    def test_ensure_spotty_after_setup_windows_installed_skips_macos_realign(
        self,
    ) -> None:
        """Windows has no equivalent to ensure_local_spotty_aligned() (macOS
        LaunchAgent-bounce logic) yet -- it must not be reached at all."""
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "win32"),
            patch("app.spotty_bunny_agent_win32.is_agent_installed", return_value=True),
            patch("app.spotty_bunny_launch.spotty_bunny_is_running", return_value=True),
            patch("app.cli.ensure_local_spotty_aligned") as aligned,
        ):
            _ensure_spotty_after_setup(
                print_fn=messages.append,
                prompt_fn=lambda _message: "y",
                theme=Theme(enabled=False),
            )
        aligned.assert_not_called()
        self.assertEqual(messages, [])

    def test_ensure_spotty_after_setup_noop_off_macos_and_windows(self) -> None:
        from unittest.mock import patch

        from app.cli import _ensure_spotty_after_setup
        from app.theme import Theme

        def boom(_message: str) -> str:
            raise AssertionError("prompt_fn must not be called on this platform")

        with patch("app.cli.sys.platform", "linux"):
            _ensure_spotty_after_setup(
                print_fn=lambda _message: None,
                prompt_fn=boom,
                theme=Theme(enabled=False),
            )


class ConfigUnitTests(TestCase):
    def setUp(self) -> None:
        import os
        import tempfile

        import app.config as config_mod

        # _ensure_spotty_after_setup() runs after every successful run_setup()
        # (local/remote, fresh/kept) and, when Spotty Bunny isn't installed,
        # blocks on an "Install Spotty Bunny now? [Y/n]:" prompt -- almost
        # none of the many run_setup tests in this class script a response
        # for that. On this dev/CI box (not darwin/win32) it's a no-op
        # anyway, but the many tests here that fake sys.platform, and every
        # test on real Windows CI (sys.platform is genuinely "win32", no
        # faking needed), would otherwise exhaust their `responses` iterator.
        # Tests that care about this behavior grab the mock via this attribute
        # (or override the patch locally with their own).
        self._ensure_spotty_mock = self.enterContext(
            patch("app.cli._ensure_spotty_after_setup")
        )
        # The upgrade tests below expect the PyPI path: never read this machine's
        # real pipx install, which may be a git install. Tests that want one
        # patch their own spec.
        self.enterContext(patch("app.cli._pipx_vcs_install_spec", return_value=None))
        # Isolate config/data dirs for the whole class so environ=None or partial
        # environ dicts cannot resolve persist_local_port to the real home.
        self._xdg_tmpdir = tempfile.TemporaryDirectory()
        root = self._xdg_tmpdir.name
        self._xdg_defaults = {
            "XDG_CONFIG_HOME": root,
            "XDG_DATA_HOME": root,
        }
        self._environ_patch = patch.dict(os.environ, self._xdg_defaults, clear=False)
        self._environ_patch.start()
        # Tests assert legacy-migration values read from config.env; a
        # BUNNIFY_MODE/BASE_URL/LOCAL_PORT left in the real shell environment
        # (e.g. an old per-invocation override in .zshrc) would otherwise
        # take precedence and make those assertions machine-dependent.
        for _legacy_env_key in (
            "BUNNIFY_MODE",
            "BUNNIFY_BASE_URL",
            "BUNNIFY_LOCAL_PORT",
        ):
            os.environ.pop(_legacy_env_key, None)
        real_persist = config_mod.persist_local_port

        def _persist_local_port_isolated(
            port: int, *, environ: dict[str, str] | None = None
        ) -> None:
            merged = dict(self._xdg_defaults)
            if environ is not None:
                merged.update(environ)
            if not (merged.get("XDG_CONFIG_HOME") or "").strip():
                merged["XDG_CONFIG_HOME"] = self._xdg_defaults["XDG_CONFIG_HOME"]
            if not (merged.get("XDG_DATA_HOME") or "").strip():
                merged["XDG_DATA_HOME"] = self._xdg_defaults["XDG_DATA_HOME"]
            real_persist(port, environ=merged)

        self._persist_patch = patch.object(
            config_mod, "persist_local_port", _persist_local_port_isolated
        )
        self._persist_patch.start()
        self._spotty_installed_patch = patch(
            "app.spotty_bunny_agent.is_agent_installed",
            return_value=False,
        )
        self._spotty_running_patch = patch(
            "app.spotty_bunny_launch.spotty_bunny_is_running",
            return_value=False,
        )
        self._spotty_installed_patch.start()
        self._spotty_running_patch.start()

    def tearDown(self) -> None:
        self._spotty_running_patch.stop()
        self._spotty_installed_patch.stop()
        self._persist_patch.stop()
        self._environ_patch.stop()
        self._xdg_tmpdir.cleanup()

    def test_config_dir_respects_xdg_config_home(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import config_dir

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                config_dir(environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}),
                Path(tmp) / "bunnify",
            )

    def test_default_config_file_under_xdg_resolves_base_url(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import env_file_path, resolve_base_url, set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            environ = {"XDG_CONFIG_HOME": tmp}
            path = Path(tmp) / "bunnify" / "config.toml"
            self.assertEqual(env_file_path(environ=environ), path)
            set_config_value(
                "base_url", "http://from-xdg:9000", env_path=path, environ=environ
            )
            self.assertEqual(
                resolve_base_url(environ=environ, persist=False),
                "http://from-xdg:9000",
            )

    def test_preferences_round_trip_under_xdg(self) -> None:
        import tempfile

        from app.config import (
            ServerPreferences,
            env_file_path,
            load_preferences,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            path = env_file_path(environ=environ)
            expected = ServerPreferences(
                mode="local",
                base_url="http://127.0.0.1:8765",
                local_port=8765,
            )
            save_preferences(expected, env_path=path, environ=environ)

            self.assertEqual(
                load_preferences(environ=environ, env_path=path),
                expected,
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn('mode = "local"', text)
            self.assertIn('base_url = "http://127.0.0.1:8765"', text)
            self.assertIn("local_port = 8765", text)

    def test_spotty_bunny_hotkey_defaults_to_auto(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import load_spotty_bunny_hotkey

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            self.assertEqual(load_spotty_bunny_hotkey(env_path=path), "auto")

    def test_spotty_bunny_hotkey_round_trip(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import load_spotty_bunny_hotkey, save_spotty_bunny_hotkey

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_spotty_bunny_hotkey("Option", env_path=path)
            self.assertEqual(load_spotty_bunny_hotkey(env_path=path), "option")
            text = path.read_text(encoding="utf-8")
            self.assertIn('spotty_bunny_hotkey = "option"', text)

    def test_spotty_bunny_hotkey_save_rejects_unknown_choice(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import save_spotty_bunny_hotkey

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            with self.assertRaises(ValueError):
                save_spotty_bunny_hotkey("shift", env_path=path)

    def test_spotty_bunny_hotkey_load_rejects_unknown_choice(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            set_config_value("spotty_bunny_hotkey", "shift", env_path=path)
            from app.config import load_spotty_bunny_hotkey

            with self.assertRaises(ValueError):
                load_spotty_bunny_hotkey(env_path=path)

    def test_spotty_bunny_hotkey_preserved_when_saving_server_preferences(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.config import (
            ServerPreferences,
            load_spotty_bunny_hotkey,
            save_preferences,
            save_spotty_bunny_hotkey,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_spotty_bunny_hotkey("command", env_path=path)
            save_preferences(
                ServerPreferences(
                    mode="local", base_url="http://127.0.0.1:8765", local_port=8765
                ),
                env_path=path,
            )
            self.assertEqual(load_spotty_bunny_hotkey(env_path=path), "command")

    def test_save_preferences_drops_local_port_when_switching_to_remote(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local", base_url="http://127.0.0.1:8123", local_port=8123
                ),
                env_path=path,
            )
            save_preferences(
                ServerPreferences(
                    mode="remote", base_url="https://remote.example", local_port=None
                ),
                env_path=path,
            )

            self.assertNotIn("local_port", path.read_text(encoding="utf-8"))
            preferences = load_preferences(env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertIsNone(preferences.local_port)

    def test_load_preferences_migrates_legacy_config_env(self) -> None:
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(
            "BUNNIFY_MODE=local\n"
            "BUNNIFY_BASE_URL=http://127.0.0.1:8765\n"
            "BUNNIFY_LOCAL_PORT=8765\n",
            encoding="utf-8",
        )

        preferences = config_mod.load_preferences()

        self.assertIsNotNone(preferences)
        assert preferences is not None
        self.assertEqual(preferences.mode, "local")
        self.assertEqual(preferences.base_url, "http://127.0.0.1:8765")
        self.assertEqual(preferences.local_port, 8765)

        toml_path = config_mod.env_file_path()
        self.assertTrue(toml_path.is_file())
        text = toml_path.read_text(encoding="utf-8")
        self.assertIn('mode = "local"', text)
        self.assertIn('base_url = "http://127.0.0.1:8765"', text)
        self.assertIn("local_port = 8765", text)

    def test_load_preferences_raises_on_out_of_range_legacy_local_port(
        self,
    ) -> None:
        # Mirrors the non-integer case: an out-of-range legacy port must be
        # reported during migration, not silently written to config.toml
        # where load_preferences would then immediately reject it with no
        # path back to fixing the (no-longer-consulted) config.env.
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(
            "BUNNIFY_MODE=local\nBUNNIFY_LOCAL_PORT=70000\n", encoding="utf-8"
        )

        with self.assertRaises(config_mod.ConfigParseError):
            config_mod.load_preferences()

        self.assertFalse(config_mod.env_file_path().is_file())

    def test_load_preferences_raises_on_invalid_legacy_mode(self) -> None:
        # Mirrors the local_port cases: an invalid legacy BUNNIFY_MODE must
        # be reported during migration rather than silently written to
        # config.toml, where load_preferences would then immediately reject
        # it with no path back to fixing the (no-longer-consulted)
        # config.env.
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text("BUNNIFY_MODE=remte\n", encoding="utf-8")

        with self.assertRaises(config_mod.ConfigParseError):
            config_mod.load_preferences()

        self.assertFalse(config_mod.env_file_path().is_file())

    def test_load_preferences_raises_on_non_integer_legacy_local_port(self) -> None:
        # config.env is never read again once config.toml exists, so a
        # non-integer BUNNIFY_LOCAL_PORT must be reported during migration
        # rather than silently dropped -- a silent skip would permanently
        # lose the user's saved port with no diagnostic.
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(
            "BUNNIFY_MODE=local\nBUNNIFY_LOCAL_PORT=abc\n", encoding="utf-8"
        )

        with self.assertRaises(config_mod.ConfigParseError):
            config_mod.load_preferences()

        # And the failed migration must not have left a partial config.toml
        # that would then be treated as "already migrated" on retry.
        self.assertFalse(config_mod.env_file_path().is_file())

    def test_load_preferences_migrates_when_caller_passes_resolved_default_path(
        self,
    ) -> None:
        # app/cli.py's run_setup/run_stop resolve the default config path
        # themselves (`path = env_path if env_path is not None else
        # env_file_path(...)`) and pass that concrete path to
        # load_preferences, rather than leaving env_path=None. Migration
        # must still fire in that case (matching the resolved path against
        # the canonical default), or an upgraded install that only has
        # config.env never gets migrated by `bunnify setup` / `bunnify stop`.
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(
            "BUNNIFY_MODE=remote\nBUNNIFY_BASE_URL=http://127.0.0.1:9\n",
            encoding="utf-8",
        )

        resolved_path = config_mod.env_file_path()
        preferences = config_mod.load_preferences(env_path=resolved_path)

        self.assertIsNotNone(preferences)
        assert preferences is not None
        self.assertEqual(preferences.mode, "remote")
        self.assertEqual(preferences.base_url, "http://127.0.0.1:9")
        self.assertTrue(resolved_path.is_file())

    def test_load_preferences_does_not_reimport_over_existing_config_toml(
        self,
    ) -> None:
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text("BUNNIFY_MODE=remote\n", encoding="utf-8")

        toml_path = config_mod.env_file_path()
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        config_mod.set_config_value("mode", "local", env_path=toml_path)
        config_mod.set_config_value("local_port", 9999, env_path=toml_path)

        preferences = config_mod.load_preferences()

        self.assertIsNotNone(preferences)
        assert preferences is not None
        self.assertEqual(preferences.mode, "local")
        self.assertEqual(preferences.local_port, 9999)

    def test_save_spotty_bunny_hotkey_migrates_legacy_config_env_first(
        self,
    ) -> None:
        """A pinned hotkey choice must not create config.toml ahead of migration."""
        import app.config as config_mod

        legacy_path = config_mod.legacy_config_env_file_path()
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text("BUNNIFY_MODE=remote\n", encoding="utf-8")

        config_mod.save_spotty_bunny_hotkey("option")

        self.assertEqual(config_mod.load_spotty_bunny_hotkey(), "option")
        preferences = config_mod.load_preferences()
        self.assertIsNotNone(preferences)
        assert preferences is not None
        self.assertEqual(preferences.mode, "remote")

    def test_read_toml_document_raises_on_corrupt_file(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, read_toml_document

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("mode = local\n", encoding="utf-8")  # unquoted: invalid
            with self.assertRaises(ConfigParseError):
                read_toml_document(path)

    def test_read_toml_document_raises_on_unreadable_file(self) -> None:
        # A file that exists but can't be read (e.g. permissions left by a
        # stray `sudo bunnify`) must be treated the same as a corrupt one --
        # not silently returned as an empty document, which would both hide
        # the saved settings and let the next write clobber them.
        import pathlib
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, read_toml_document

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('mode = "local"\n', encoding="utf-8")
            original_read_text = pathlib.Path.read_text

            def fake_read_text(self: pathlib.Path, *args: object, **kwargs: object):
                if self == path:
                    raise PermissionError("Permission denied")
                return original_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

            with patch.object(pathlib.Path, "read_text", fake_read_text):
                with self.assertRaises(ConfigParseError):
                    read_toml_document(path)

    def test_read_toml_document_raises_on_invalid_utf8(self) -> None:
        # A file that isn't valid UTF-8 (e.g. truncated mid-multibyte
        # character by an interrupted, non-atomic write_toml_document, or
        # saved as Latin-1) raises UnicodeDecodeError from read_text, which
        # is a ValueError -- not an OSError. It must still be treated as a
        # corrupt config, not silently swallowed by a bare `except OSError`.
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, read_toml_document

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_bytes(b'mode = "local\xff"\n')
            with self.assertRaises(ConfigParseError):
                read_toml_document(path)

    def test_set_config_value_does_not_clobber_unreadable_config_toml(self) -> None:
        # Mirrors test_set_config_value_does_not_clobber_corrupt_config_toml
        # but for a read failure rather than a parse failure -- the write
        # path must refuse rather than treat the unreadable file as empty.
        import pathlib
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('mode = "local"\n', encoding="utf-8")
            original_read_text = pathlib.Path.read_text

            def fake_read_text(self: pathlib.Path, *args: object, **kwargs: object):
                if self == path:
                    raise PermissionError("Permission denied")
                return original_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

            with patch.object(pathlib.Path, "read_text", fake_read_text):
                with self.assertRaises(ConfigParseError):
                    set_config_value("spotty_bunny_hotkey", "option", env_path=path)
            self.assertEqual(path.read_text(encoding="utf-8"), 'mode = "local"\n')

    def test_set_config_value_does_not_clobber_corrupt_config_toml(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("mode = local\n", encoding="utf-8")  # unquoted: invalid
            with self.assertRaises(ConfigParseError):
                set_config_value("spotty_bunny_hotkey", "option", env_path=path)
            # The corrupt file must survive untouched for the user to fix.
            self.assertEqual(path.read_text(encoding="utf-8"), "mode = local\n")

    def test_config_parse_error_is_a_value_error(self) -> None:
        # app/spotty_bunny_app.py's _resolve_configured_chord and
        # app/spotty_bunny_agent.py's hotkey_command only catch ValueError
        # around load_spotty_bunny_hotkey(); ConfigParseError must be a
        # ValueError (in addition to RuntimeError, for app/cli.py's catch)
        # or a corrupt config.toml crashes the tap-health timer / CLI
        # instead of falling back / printing a clean error.
        from app.config import ConfigParseError

        self.assertTrue(issubclass(ConfigParseError, ValueError))
        self.assertTrue(issubclass(ConfigParseError, RuntimeError))

    def test_load_spotty_bunny_hotkey_raises_config_parse_error_on_corrupt_file(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ConfigParseError, load_spotty_bunny_hotkey

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("mode = local\n", encoding="utf-8")  # unquoted: invalid
            with self.assertRaises(ConfigParseError):
                load_spotty_bunny_hotkey(env_path=path)
            # And since ConfigParseError is-a ValueError, a bare `except
            # ValueError:` (as used by both non-CLI callers) catches it too.
            try:
                load_spotty_bunny_hotkey(env_path=path)
                self.fail("expected ConfigParseError")
            except ValueError:
                pass

    def test_ensure_ready_base_url_ensures_local_bookmarks(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch(
                    "app.cli.ensure_user_bookmarks",
                    return_value=bookmarks,
                ) as ensure_bookmarks,
                patch(
                    "app.cli.ensure_local_server",
                    return_value=("http://127.0.0.1:8123", 8123),
                ),
                patch("app.cli.check_health", return_value=True),
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    allow_prompt=False,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            ensure_bookmarks.assert_called_once_with(
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                prompt_fn=input,
                allow_prompt=False,
                print_fn=ANY,
            )

    def test_ensure_ready_base_url_offers_restart_on_commit_mismatch(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.config import ServerPreferences, save_preferences

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        health_ok = {"value": True}
        messages: list[str] = []

        def check_health(_url: str) -> bool:
            return health_ok["value"]

        def stop_server(_pid_dir: object, **_kwargs: object) -> None:
            health_ok["value"] = False

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch(
                    "app.cli.ensure_user_bookmarks",
                    return_value=bookmarks,
                ),
                patch(
                    "app.cli.ensure_local_server",
                    return_value=("http://127.0.0.1:8123", 8123),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", side_effect=check_health),
                patch("app.cli.stop_local_server", side_effect=stop_server),
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    allow_prompt=True,
                    prompt_fn=lambda _message: "y",
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            self.assertEqual(ensure_server.call_count, 2)
            joined = "\n".join(messages)
            self.assertIn("already serving Bunnify 0.2.0 (oldoldoldold)", joined)
            self.assertIn("older than this CLI", joined)

    def test_ensure_ready_base_url_retries_when_restart_start_fails(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.client import ClientError
        from app.config import ServerPreferences, save_preferences

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        responses = iter(["y", "n"])
        starts = {"count": 0}

        def ensure_server(**_kwargs: object) -> tuple[str, int]:
            starts["count"] += 1
            if starts["count"] == 1:
                return ("http://127.0.0.1:8123", 8123)
            raise RuntimeError("failed to start")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch(
                    "app.cli.ensure_user_bookmarks",
                    return_value=bookmarks,
                ),
                patch("app.cli.ensure_local_server", side_effect=ensure_server),
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.stop_local_server"),
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                with self.assertRaises(ClientError) as raised:
                    ensure_ready_base_url(
                        environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                        env_path=path,
                        allow_prompt=True,
                        prompt_fn=lambda _message: next(responses),
                        print_fn=lambda _message: None,
                    )

            self.assertIn("failed to start", str(raised.exception))

    def test_ensure_ready_base_url_reuses_server_when_restart_declined(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.config import ServerPreferences, save_preferences

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch(
                    "app.cli.ensure_user_bookmarks",
                    return_value=bookmarks,
                ),
                patch(
                    "app.cli.ensure_local_server",
                    return_value=("http://127.0.0.1:8123", 8123),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    allow_prompt=True,
                    prompt_fn=lambda _message: "",
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            self.assertEqual(ensure_server.call_count, 1)
            stop_server.assert_not_called()
            self.assertIn("Reusing the running server", "\n".join(messages))

    def test_ensure_ready_base_url_reuses_when_stop_fails_and_server_healthy(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.config import ServerPreferences, save_preferences

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch(
                    "app.cli.ensure_user_bookmarks",
                    return_value=bookmarks,
                ),
                patch(
                    "app.cli.ensure_local_server",
                    return_value=("http://127.0.0.1:8123", 8123),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=RuntimeError("Port 8123 is still busy after stop"),
                ),
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    allow_prompt=True,
                    prompt_fn=lambda _message: "y",
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            self.assertEqual(ensure_server.call_count, 1)

    def test_ensure_ready_base_url_remote_unreachable_raises(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.client import ClientError
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://unavailable.example",
                    local_port=None,
                ),
                env_path=path,
            )
            with (
                patch("app.cli.check_health", return_value=False),
                patch("app.cli.ensure_local_server") as ensure_server,
            ):
                with self.assertRaises(ClientError) as raised:
                    ensure_ready_base_url(
                        environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                        env_path=path,
                        allow_prompt=False,
                        print_fn=lambda _message: None,
                    )

            self.assertIn("unavailable.example", str(raised.exception))
            ensure_server.assert_not_called()

    def test_ensure_ready_base_url_remote_aborts_on_declined_mismatch(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.client import ClientError, HealthStatus
        from app.config import ServerPreferences, save_preferences

        remote = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://remote.example/",
                    local_port=None,
                ),
                env_path=path,
            )
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
                patch("app.cli.stdout_color_enabled", return_value=False),
                patch("app.cli.ensure_local_server") as ensure_server,
            ):
                with self.assertRaises(ClientError) as raised:
                    ensure_ready_base_url(
                        environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                        env_path=path,
                        allow_prompt=True,
                        print_fn=lambda _message: None,
                        prompt_fn=lambda _message: "",
                    )
            self.assertIn("Remote server version mismatch", str(raised.exception))
            ensure_server.assert_not_called()

    def test_ensure_ready_base_url_remote_retry_then_abort(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.client import ClientError
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://unavailable.example",
                    local_port=None,
                ),
                env_path=path,
            )
            responses = iter(["n"])
            with (
                patch("app.cli.check_health", return_value=False),
                patch("app.cli.ensure_local_server") as ensure_server,
            ):
                with self.assertRaises(ClientError) as raised:
                    ensure_ready_base_url(
                        environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                        env_path=path,
                        prompt_fn=lambda _message: next(responses),
                        allow_prompt=True,
                        print_fn=lambda _message: None,
                    )

            self.assertEqual(str(raised.exception), "Connection aborted")
            ensure_server.assert_not_called()

    def test_ensure_ready_base_url_retries_with_ephemeral_port(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url
        from app.config import (
            ServerPreferences,
            load_preferences,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli.ensure_local_server",
                    side_effect=[
                        RuntimeError("port unavailable"),
                        ("http://127.0.0.1:9123", 9123),
                    ],
                ) as ensure_server,
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    prompt_fn=lambda _message: "",
                    allow_prompt=True,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:9123")
            self.assertEqual(
                [call.kwargs["port"] for call in ensure_server.call_args_list],
                [8123, None],
            )
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 9123)

    def test_ensure_ready_base_url_uses_legacy_remote_url(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import ensure_ready_base_url

        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "bunnify.env"
            legacy.write_text(
                "BUNNIFY_BASE_URL=legacy.example:9000\n",
                encoding="utf-8",
            )
            with (
                patch("app.cli.legacy_env_file_path", return_value=legacy),
                patch("app.cli.check_health", return_value=True),
            ):
                result = ensure_ready_base_url(
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    allow_prompt=False,
                )

            self.assertEqual(result, "http://legacy.example:9000")

    def test_ensure_user_bookmarks_returns_existing(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "config" / "bookmarks.json"
            target.parent.mkdir(parents=True)
            target.write_text('{"existing": true}\n', encoding="utf-8")

            result = ensure_user_bookmarks(dest=target, allow_prompt=False)

            self.assertEqual(result, target)

    def test_ensure_user_bookmarks_raises_when_missing(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            with self.assertRaises(FileNotFoundError) as context:
                ensure_user_bookmarks(dest=target, allow_prompt=False)

            self.assertIn("Create it manually", str(context.exception))
            self.assertIn("bunnify setup", str(context.exception))

    def test_ensure_user_bookmarks_seeds_when_prompt_accepted(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from app.config import ensure_user_bookmarks

        messages: list[str] = []

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            result = ensure_user_bookmarks(
                dest=target,
                allow_prompt=True,
                prompt_fn=lambda _prompt: "y",
                print_fn=messages.append,
            )

            self.assertEqual(result, target)
            self.assertTrue(target.is_file())
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("bun", payload)
            self.assertIn("gh", payload)
            self.assertIn("ih", payload)
            self.assertIn("ihh", payload)
            self.assertIn("mqh", payload)
            self.assertIn("repoh", payload)
            self.assertIn("yt", payload)
            self.assertTrue(
                any("No bookmarks found" in message for message in messages)
            )
            self.assertTrue(
                any("Installed example bookmarks" in message for message in messages)
            )
            self.assertTrue(
                any("personalize" in message.lower() for message in messages)
            )

    def test_ensure_user_bookmarks_falls_back_when_example_missing(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            with patch("app.config.example_bookmarks_bytes", return_value=None):
                with self.assertRaises(FileNotFoundError) as context:
                    ensure_user_bookmarks(
                        dest=target,
                        allow_prompt=True,
                        prompt_fn=lambda _prompt: "y",
                        print_fn=lambda _message: None,
                    )
            self.assertIn("Create it manually", str(context.exception))
            self.assertNotIn("No bookmarks example found", str(context.exception))
            self.assertFalse(target.exists())

    def test_completion_script_bytes_reads_packaged_resource(self) -> None:
        from unittest.mock import patch

        from app.config import completion_script_bytes

        with patch("app.config.resources.files") as mock_files:
            mock_files.return_value.joinpath.return_value.read_bytes.return_value = (
                b"packaged script"
            )
            script = completion_script_bytes()

        self.assertEqual(script, b"packaged script")
        mock_files.assert_called_once_with("app")

    def test_completion_script_bytes_falls_back_to_repo_etc(self) -> None:
        from unittest.mock import patch

        from app.config import completion_script_bytes

        with patch(
            "app.config.resources.files", side_effect=ModuleNotFoundError("app")
        ):
            script = completion_script_bytes()

        self.assertIsNotNone(script)
        self.assertIn(b"_bunnify_completion", script)

    def test_ensure_user_bookmarks_returns_existing_on_seed_race(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"

            def create_then_raise(_dest: Path) -> Path:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('{"raced": true}\n', encoding="utf-8")
                raise FileExistsError(str(target))

            with patch(
                "app.config.seed_bookmarks_from_example",
                side_effect=create_then_raise,
            ):
                result = ensure_user_bookmarks(
                    dest=target,
                    allow_prompt=True,
                    prompt_fn=lambda _prompt: "y",
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, target)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"raced": true}\n')

    def test_ensure_user_bookmarks_declines_seed_when_prompt_rejected(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            with self.assertRaises(FileNotFoundError):
                ensure_user_bookmarks(
                    dest=target,
                    allow_prompt=True,
                    prompt_fn=lambda _prompt: "n",
                    print_fn=lambda _message: None,
                )
            self.assertFalse(target.exists())

    def test_ensure_user_bookmarks_empty_enter_seeds_only_on_tty(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            with patch("app.config.sys.stdin") as stdin:
                stdin.isatty.return_value = True
                result = ensure_user_bookmarks(
                    dest=target,
                    allow_prompt=True,
                    prompt_fn=lambda _prompt: "",
                    print_fn=lambda _message: None,
                )
            self.assertEqual(result, target)
            self.assertTrue(target.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"
            with patch("app.config.sys.stdin") as stdin:
                stdin.isatty.return_value = False
                with self.assertRaises(FileNotFoundError):
                    ensure_user_bookmarks(
                        dest=target,
                        allow_prompt=True,
                        prompt_fn=lambda _prompt: "",
                        print_fn=lambda _message: None,
                    )
            self.assertFalse(target.exists())

    def test_ensure_user_bookmarks_declines_seed_on_click_abort(self) -> None:
        import tempfile
        from pathlib import Path

        import click

        from app.config import ensure_user_bookmarks

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config" / "bookmarks.json"

            def abort_prompt(_prompt: str) -> str:
                raise click.Abort()

            with self.assertRaises(FileNotFoundError):
                ensure_user_bookmarks(
                    dest=target,
                    allow_prompt=True,
                    prompt_fn=abort_prompt,
                    print_fn=lambda _message: None,
                )
            self.assertFalse(target.exists())

    def test_seed_bookmarks_does_not_overwrite(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import seed_bookmarks_from_example

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "bookmarks.json"
            target.write_text('{"personal": true}\n', encoding="utf-8")

            with self.assertRaises(FileExistsError):
                seed_bookmarks_from_example(target)

            self.assertEqual(
                target.read_text(encoding="utf-8"),
                '{"personal": true}\n',
            )

    def test_seed_config_does_not_overwrite(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import seed_config_from_example

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.toml"
            target.write_text('mode = "remote"\n', encoding="utf-8")

            with self.assertRaises(FileExistsError):
                seed_config_from_example(target)

            self.assertEqual(
                target.read_text(encoding="utf-8"),
                'mode = "remote"\n',
            )

    def test_seed_config_from_example_writes_packaged_content(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import example_config_bytes, seed_config_from_example

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "config.toml"

            result = seed_config_from_example(target)

            self.assertEqual(result, target)
            self.assertEqual(target.read_bytes(), example_config_bytes())

    def test_seed_config_from_example_raises_when_example_missing(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.config import seed_config_from_example

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.toml"
            with patch("app.config.example_config_bytes", return_value=None):
                with self.assertRaises(FileNotFoundError) as context:
                    seed_config_from_example(target)

            self.assertIn("No config example found", str(context.exception))
            self.assertFalse(target.exists())

    def test_offer_and_seed_example_config_accepts(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import _offer_and_seed_example_config
        from app.config import example_config_bytes

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            messages: list[str] = []

            seeded = _offer_and_seed_example_config(
                path, ask=lambda _message: "y", print_fn=messages.append
            )

            self.assertTrue(seeded)
            self.assertEqual(path.read_bytes(), example_config_bytes())
            joined = "\n".join(messages)
            self.assertIn("No config.toml found", joined)
            self.assertIn("Installed the annotated example config", joined)

    def test_offer_and_seed_example_config_declines(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import _offer_and_seed_example_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"

            seeded = _offer_and_seed_example_config(
                path, ask=lambda _message: "n", print_fn=lambda _message: None
            )

            self.assertFalse(seeded)
            self.assertFalse(path.exists())

    def test_offer_and_seed_example_config_declines_on_abort(self) -> None:
        import tempfile
        from pathlib import Path

        import click

        from app.cli import _offer_and_seed_example_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"

            def abort_prompt(_message: str) -> str:
                raise click.Abort()

            seeded = _offer_and_seed_example_config(
                path, ask=abort_prompt, print_fn=lambda _message: None
            )

            self.assertFalse(seeded)
            self.assertFalse(path.exists())

    def test_offer_and_seed_example_config_falls_back_when_example_missing(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _offer_and_seed_example_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            with patch("app.config.example_config_bytes", return_value=None):
                seeded = _offer_and_seed_example_config(
                    path, ask=lambda _message: "y", print_fn=lambda _message: None
                )

            self.assertFalse(seeded)
            self.assertFalse(path.exists())

    def test_backup_unreadable_config_renames_aside(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import _backup_unreadable_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("not = valid = toml\n", encoding="utf-8")

            backup = _backup_unreadable_config(path)

            self.assertFalse(path.exists())
            self.assertTrue(backup.is_file())
            self.assertTrue(backup.name.startswith("config.toml.bak-"))
            self.assertEqual(backup.read_text(encoding="utf-8"), "not = valid = toml\n")

    def test_resolve_prefers_cli_then_file(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import resolve_base_url, set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            set_config_value("base_url", "http://from-file:9000", env_path=path)
            self.assertEqual(
                resolve_base_url(
                    cli_value="http://from-cli:1",
                    environ={},
                    env_path=path,
                    persist=False,
                ),
                "http://from-cli:1",
            )
            self.assertEqual(
                resolve_base_url(
                    cli_value=None,
                    environ={},
                    env_path=path,
                    persist=False,
                ),
                "http://from-file:9000",
            )

    def test_resolve_uses_legacy_env_when_xdg_file_is_missing(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import resolve_base_url, write_base_url_to_env_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "checkout" / "bunnify.env"
            write_base_url_to_env_file(legacy, "http://from-legacy:9000")

            with patch(
                "app.config.legacy_env_file_path",
                return_value=legacy,
            ):
                self.assertEqual(
                    resolve_base_url(
                        environ={"XDG_CONFIG_HOME": str(root / "xdg")},
                        persist=False,
                    ),
                    "http://from-legacy:9000",
                )

    def test_prompt_persists_config_file(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import get_config_value, resolve_base_url

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            url = resolve_base_url(
                cli_value=None,
                environ={},
                env_path=path,
                persist=True,
                allow_prompt=True,
                prompt_fn=lambda _msg: "http://prompted:8000/",
            )
            self.assertEqual(url, "http://prompted:8000")
            self.assertEqual(
                get_config_value("base_url", env_path=path),
                "http://prompted:8000",
            )

    def test_process_env_vars_do_not_override_config_file(self) -> None:
        """Process environment variables must never override config.toml."""
        import tempfile
        from pathlib import Path

        from app.config import resolve_base_url, set_config_value

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            set_config_value("base_url", "http://from-file:9000", env_path=path)
            self.assertEqual(
                resolve_base_url(
                    cli_value=None,
                    environ={"BUNNIFY_BASE_URL": "http://from-env:2"},
                    env_path=path,
                    persist=False,
                ),
                "http://from-file:9000",
            )

    def test_env_file_strips_inline_comments(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import read_base_url_from_env_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bunnify.env"
            path.write_text(
                "BUNNIFY_BASE_URL=http://127.0.0.1:8000  # local\n",
                encoding="utf-8",
            )
            self.assertEqual(
                read_base_url_from_env_file(path),
                "http://127.0.0.1:8000",
            )

    def test_setup_failure_does_not_overwrite_preferences(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.client import ClientError
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = ServerPreferences(
                mode="remote",
                base_url="https://working.example",
                local_port=None,
            )
            save_preferences(original, env_path=path)
            responses = iter(["n", "remote", "https://broken.example", "n", "n"])
            with patch("app.cli.check_health", return_value=False):
                with self.assertRaises(ClientError):
                    run_setup(
                        prompt_fn=lambda _message: next(responses),
                        env_path=path,
                        print_fn=lambda _message: None,
                    )

            self.assertEqual(load_preferences(environ={}, env_path=path), original)

    def test_setup_keeps_existing_remote_when_confirmed(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import ServerPreferences, load_preferences, save_preferences

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = ServerPreferences(
                mode="remote",
                base_url="https://working.example",
                local_port=None,
            )
            save_preferences(original, env_path=path)
            messages: list[str] = []
            responses = iter([""])  # Keep this configuration? [Y/n]
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://working.example")
            joined = "\n".join(messages)
            self.assertIn("Configured mode: remote", joined)
            self.assertIn("Current configuration", joined)
            self.assertIn("Kept remote Bunnify server", joined)
            self.assertEqual(load_preferences(environ={}, env_path=path), original)

    def test_setup_keeps_remote_aborts_when_mismatch_declined(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import ClientError, HealthStatus
        from app.config import ServerPreferences, load_preferences, save_preferences

        mismatched = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = ServerPreferences(
                mode="remote",
                base_url="https://working.example",
                local_port=None,
            )
            save_preferences(original, env_path=path)
            responses = iter([""])  # Keep this configuration?
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=mismatched),
                patch("app.cli.offer_remote_build_mismatch", return_value=False),
            ):
                with self.assertRaises(ClientError) as ctx:
                    run_setup(
                        prompt_fn=lambda _message: next(responses),
                        env_path=path,
                        print_fn=lambda _message: None,
                    )
            self.assertIn("Setup aborted", str(ctx.exception))
            self.assertEqual(load_preferences(environ={}, env_path=path), original)

    def test_setup_defaults_mode_to_existing_when_reconfiguring(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import ServerPreferences, load_preferences, save_preferences

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://old.example",
                    local_port=None,
                ),
                env_path=path,
            )
            # Decline keep; accept default mode [remote]; new URL
            responses = iter(["n", "", "https://new.example/"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "https://new.example")
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            self.assertEqual(preferences.base_url, "https://new.example")

    def test_setup_keeps_existing_local_port(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8123", 8123),
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: "",
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8123)
            joined = "\n".join(messages)
            self.assertIn("Current configuration", joined)
            self.assertIn("Kept local Bunnify server", joined)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 8123)

    def test_setup_keeps_existing_local_port_retries_ephemeral(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            # Keep configuration; then retry after local server failure
            responses = iter(["", ""])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    side_effect=[
                        RuntimeError("port unavailable"),
                        ("http://127.0.0.1:9123", 9123),
                    ],
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:9123")
            self.assertEqual(
                [call.kwargs["port"] for call in ensure_server.call_args_list],
                [8123, None],
            )
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 9123)

    def test_setup_keeps_unreachable_remote_when_confirmed(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = ServerPreferences(
                mode="remote",
                base_url="https://broken.example",
                local_port=None,
            )
            save_preferences(original, env_path=path)
            messages: list[str] = []
            # Keep configuration; then yes to keep unreachable URL
            responses = iter(["", "y"])
            with patch("app.cli.check_health", return_value=False):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://broken.example")
            joined = "\n".join(messages)
            self.assertIn("Kept remote Bunnify server", joined)
            self.assertIn("unreachable", joined)
            self.assertEqual(load_preferences(environ={}, env_path=path), original)

    def test_setup_aborts_unreachable_remote_keep_when_declined(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import ClientError
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = ServerPreferences(
                mode="remote",
                base_url="https://broken.example",
                local_port=None,
            )
            save_preferences(original, env_path=path)
            responses = iter(["", "n"])
            with patch("app.cli.check_health", return_value=False):
                with self.assertRaises(ClientError):
                    run_setup(
                        prompt_fn=lambda _message: next(responses),
                        env_path=path,
                        print_fn=lambda _message: None,
                    )
            self.assertEqual(load_preferences(environ={}, env_path=path), original)

    def test_run_upgrade_keep_and_reconfigure_paths(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import run_upgrade
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://working.example",
                    local_port=None,
                ),
                env_path=path,
            )
            environ = {"XDG_CONFIG_HOME": tmp}
            messages: list[str] = []
            parent = MagicMock()
            runner = parent.runner
            runner.return_value = MagicMock(returncode=0)
            setup = parent.setup
            setup.return_value = "https://new.example"
            pipx_upgrade = ["/usr/bin/pipx", "upgrade", "bunnify"]

            with (
                patch("app.cli.load_preferences") as load_prefs,
                patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
                patch("app.cli._pypi_latest_version", return_value="0.11.2"),
                patch("app.cli._pipx_bunnify_path", return_value=None),
                patch("app.cli.macos_extra_installed", return_value=False),
                patch("app.cli._refresh_macos_launch_agents"),
                patch("app.cli._report_post_upgrade_coherence"),
                patch("app.cli.run_setup", setup),
                patch("app.cli.sys.stdin") as stdin,
                patch("app.cli.sys.stdout") as stdout,
            ):
                load_prefs.return_value = ServerPreferences(
                    mode="remote",
                    base_url="https://working.example",
                    local_port=None,
                )
                stdin.isatty.return_value = True
                stdout.isatty.return_value = True
                # Keep configuration
                run_upgrade(
                    print_fn=messages.append,
                    prompt_fn=lambda _m: "",
                    run_fn=runner,
                    refresh_launch_agents=False,
                )
                setup.assert_not_called()
                runner.assert_called_once()
                self.assertEqual(runner.call_args.args[0], pipx_upgrade)
                joined = "\n".join(messages)
                self.assertIn("Current configuration", joined)
                self.assertIn("Configured mode: remote", joined)

                parent.reset_mock()
                runner.return_value = MagicMock(returncode=0)
                setup.return_value = "https://new.example"
                messages.clear()
                # Decline keep → reconfigure after pipx upgrade
                run_upgrade(
                    print_fn=messages.append,
                    prompt_fn=lambda _m: "n",
                    run_fn=runner,
                    refresh_launch_agents=False,
                )
                self.assertEqual(
                    [c[0] for c in parent.mock_calls if c[0] in {"runner", "setup"}],
                    ["runner", "setup"],
                )
                self.assertEqual(runner.call_args.args[0], pipx_upgrade)
                self.assertTrue(setup.call_args.kwargs.get("skip_keep_confirmation"))

                parent.reset_mock()
                runner.return_value = MagicMock(returncode=0)
                # Non-interactive: no prompt_fn, stdin not a tty → no keep prompt
                stdin.isatty.return_value = False
                stdout.isatty.return_value = False
                run_upgrade(
                    print_fn=messages.append,
                    run_fn=runner,
                    refresh_launch_agents=False,
                )
                setup.assert_not_called()
                runner.assert_called_once()
                self.assertEqual(runner.call_args.args[0], pipx_upgrade)

            _ = environ  # prefs path isolation via load_preferences patch

    def test_run_upgrade_reads_and_reconfigures_the_selected_config(self) -> None:
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import run_upgrade
        from app.config import ServerPreferences

        path = Path("/tmp/custom-config.toml")
        runner = MagicMock(return_value=MagicMock(returncode=0))
        setup = MagicMock(return_value="https://new.example")
        with (
            patch(
                "app.cli.load_preferences",
                return_value=ServerPreferences(
                    mode="remote", base_url="https://working.example", local_port=None
                ),
            ) as load_prefs,
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli._pypi_latest_version", return_value="0.11.2"),
            patch("app.cli._pipx_bunnify_path", return_value=None),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._refresh_macos_launch_agents") as refresh,
            # On Windows run_upgrade would query (and possibly rewrite) the real
            # Scheduled Task, so patch that refresh next to the macOS one.
            patch("app.cli._refresh_windows_spotty_bunny_task"),
            patch("app.cli._report_post_upgrade_coherence") as coherence,
            patch("app.cli.run_setup", setup),
            patch("app.cli.sys.stdin") as stdin,
            patch("app.cli.sys.stdout") as stdout,
        ):
            stdin.isatty.return_value = True
            stdout.isatty.return_value = True
            run_upgrade(
                print_fn=lambda _m: None,
                prompt_fn=lambda _m: "n",
                run_fn=runner,
                refresh_launch_agents=True,
                env_path=path,
            )
        self.assertEqual(coherence.call_args.kwargs["env_path"], path)
        self.assertEqual(load_prefs.call_args.kwargs["env_path"], path)
        self.assertEqual(setup.call_args.kwargs["env_path"], path)
        # The LaunchAgents keep using the default file: their refresh takes no path.
        # (It only runs on macOS, so there is nothing to check elsewhere.)
        if refresh.call_args is not None:
            self.assertNotIn("env_path", refresh.call_args.kwargs)

    def test_post_upgrade_coherence_reads_the_selected_config(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.theme import Theme

        path = Path("/tmp/custom-config.toml")
        with patch("app.cli.load_preferences", return_value=None) as load_prefs:
            _report_post_upgrade_coherence(
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
                refresh_launch_agents=False,
                upgraded_build="0.10.0 (abcdef123456)",
                env_path=path,
            )
        self.assertEqual(load_prefs.call_args.kwargs["env_path"], path)

    def test_upgrade_command_passes_the_env_file(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from click.testing import CliRunner

        from app.cli import main

        with patch("app.cli.run_upgrade") as upgrade:
            result = CliRunner().invoke(
                main, ["--env-file", "/tmp/custom.toml", "upgrade"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(upgrade.call_args.kwargs["env_path"], Path("/tmp/custom.toml"))

    def test_run_upgrade_setup_abort_does_not_fail_upgrade(self) -> None:
        from unittest.mock import MagicMock, patch

        from app.cli import run_upgrade
        from app.config import ServerPreferences

        messages: list[str] = []
        runner = MagicMock(return_value=MagicMock(returncode=0))
        setup = MagicMock(side_effect=ClientError("Setup aborted"))

        with (
            patch("app.cli.load_preferences") as load_prefs,
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli._pypi_latest_version", return_value="0.11.2"),
            patch("app.cli._pipx_bunnify_path", return_value=None),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._refresh_macos_launch_agents"),
            patch("app.cli._report_post_upgrade_coherence"),
            patch("app.cli.run_setup", setup),
            patch("app.cli.sys.stdin") as stdin,
            patch("app.cli.sys.stdout") as stdout,
        ):
            load_prefs.return_value = ServerPreferences(
                mode="remote",
                base_url="https://working.example",
                local_port=None,
            )
            stdin.isatty.return_value = True
            stdout.isatty.return_value = True
            run_upgrade(
                print_fn=messages.append,
                prompt_fn=lambda _m: "n",
                run_fn=runner,
                refresh_launch_agents=False,
            )
            runner.assert_called_once()
            self.assertEqual(
                runner.call_args.args[0],
                ["/usr/bin/pipx", "upgrade", "bunnify"],
            )
            setup.assert_called_once()
            joined = "\n".join(messages)
            self.assertIn("Setup after upgrade did not finish", joined)
            self.assertIn("bunnify setup", joined)

    def test_setup_keep_local_renormalizes_privileged_port(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:700",
                    local_port=700,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            responses = iter(["", ""])
            messages: list[str] = []
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            joined = "\n".join(messages)
            self.assertIn("Kept local Bunnify server", joined)
            self.assertIn("outside 1024-65535", joined)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 8000)

    def test_setup_skip_keep_confirmation_reconfigures_directly(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import ServerPreferences, load_preferences, save_preferences

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://old.example",
                    local_port=None,
                ),
                env_path=path,
            )
            messages: list[str] = []
            responses = iter(["", "https://new.example/"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=messages.append,
                    skip_keep_confirmation=True,
                )

            self.assertEqual(result, "https://new.example")
            joined = "\n".join(messages)
            self.assertIn("Reconfigure from here", joined)
            self.assertNotIn("Kept remote", joined)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.base_url, "https://new.example")

    def test_setup_seeds_example_config_when_accepted(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import example_config_bytes, load_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            responses = iter(["y", "", "9999"])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:9999", 9999),
                ),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:9999")
            joined = "\n".join(messages)
            self.assertIn("No config.toml found", joined)
            self.assertIn("Installed the annotated example config", joined)
            self.assertNotIn("Current configuration", joined)
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "local")
            # The seeded example's annotations must survive the in-place update.
            self.assertNotEqual(path.read_bytes(), example_config_bytes())
            self.assertIn(b"#", path.read_bytes())

    def test_setup_declines_seeding_example_config_and_proceeds_blank(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import load_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            responses = iter(["n", "local", ""])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            joined = "\n".join(messages)
            self.assertIn("No config.toml found", joined)
            self.assertNotIn("Installed the annotated example config", joined)
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "local")

    def test_setup_recreates_corrupt_config_when_confirmed(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import load_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("mode = = broken\n", encoding="utf-8")
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            responses = iter(["y", "n", "local", ""])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            joined = "\n".join(messages)
            self.assertIn("could not be loaded", joined)
            self.assertIn("Backed up the unreadable file", joined)
            backups = list(Path(tmp).glob("config.toml.bak-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(
                backups[0].read_text(encoding="utf-8"), "mode = = broken\n"
            )
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "local")

    def test_setup_aborts_when_corrupt_config_recreate_declined(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.client import ClientError

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("mode = = broken\n", encoding="utf-8")
            responses = iter(["n"])

            with self.assertRaises(ClientError) as ctx:
                run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertIn("Setup aborted", str(ctx.exception))
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_text(encoding="utf-8"), "mode = = broken\n")

    def test_setup_recovers_when_legacy_migration_fails_before_config_exists(
        self,
    ) -> None:
        # A bad legacy config.env value makes _migrate_legacy_config_if_needed
        # raise ConfigParseError before config.toml is ever written, so there
        # is no file for the corrupt-config recovery branch to back up.
        # Accepting the "recreate" prompt must not crash trying to rename a
        # nonexistent config.toml -- it should fall straight through to the
        # seed-example offer instead.
        import tempfile
        from pathlib import Path

        import app.config as config_mod
        from app.cli import run_setup

        with tempfile.TemporaryDirectory() as tmp:
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            legacy_path = config_mod.legacy_config_env_file_path(environ=environ)
            legacy_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_path.write_text("BUNNIFY_MODE=remte\n", encoding="utf-8")
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            responses = iter(["y", "n", "remote", "https://remote.example/"])

            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch("app.cli.check_health", return_value=True),
                patch(
                    "app.cli.fetch_health",
                    return_value=_healthy_status(),
                ),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.3.0", "abc123456789"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://remote.example")
            joined = "\n".join(messages)
            self.assertIn("could not be loaded", joined)
            self.assertIn("Backed up the unreadable legacy file", joined)
            legacy_backups = list(legacy_path.parent.glob("config.env.bak-*"))
            self.assertEqual(len(legacy_backups), 1)
            path = config_mod.env_file_path(environ=environ)
            preferences = config_mod.load_preferences(environ=environ, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")

    def test_setup_remote_unreachable_continues_when_confirmed(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import load_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            responses = iter(["n", "remote", "https://broken.example", "y"])
            with patch("app.cli.check_health", return_value=False):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "https://broken.example")
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            self.assertEqual(preferences.base_url, "https://broken.example")

    def test_setup_switch_to_remote_stops_previous_local_server(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            run_dir,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8123\n", encoding="utf-8")
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch("app.cli.stop_local_server") as stop_server,
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://bunnify.example")
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Stopped the previous local Bunnify server", joined)

    def test_setup_switch_to_remote_falls_back_to_configured_port(self) -> None:
        """No `.bunnify.port` file in the run dir (e.g. it was deleted, or the
        CLI never wrote one this run) must still stop the still-running
        server on the port recorded in `config.toml`, mirroring the fallback
        `run_stop` applies via `preferences.local_port`.
        """
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            run_dir,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            # save_preferences() persists local_port to the run-dir port file
            # too; delete it so this test actually exercises the
            # `preferences.local_port` fallback branch instead of passing
            # via the run-dir file (which is what round-6 review flagged).
            (run_dir(environ=environ) / LOCAL_PORT_FILE_NAME).unlink()
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch("app.cli.stop_local_server") as stop_server,
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://bunnify.example")
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Stopped the previous local Bunnify server", joined)

    def test_setup_switch_to_remote_stops_launchagent(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            # Deliberately different from local_port=8123 above: the CLI
            # run-dir lookup (or its config fallback) resolves the port
            # before the LaunchAgent's own pid_dir is ever consulted, so
            # 9123 here must never reach stop_local_server.
            agent_pid_dir = Path(tmp) / "launchd"
            agent_pid_dir.mkdir(parents=True, exist_ok=True)
            (agent_pid_dir / LOCAL_PORT_FILE_NAME).write_text(
                "9123\n", encoding="utf-8"
            )
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch("app.cli.stop_local_server") as stop_server,
                patch("app.cli.sys") as fake_sys,
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=agent_pid_dir,
                ) as launchd_pid_dir,
                patch("app.server_agent.bootout_loaded_agent") as bootout,
            ):
                fake_sys.platform = "darwin"
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://bunnify.example")
            bootout.assert_called_once()
            launchd_pid_dir.assert_called_once()
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.args[0], agent_pid_dir)
            # The config's local_port (8123) already resolved the port
            # before the LaunchAgent branch runs, so its own port file
            # (9123) is correctly ignored -- mirrors run_stop's precedence.
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Stopped the local Bunnify LaunchAgent", joined)

    def test_setup_switch_to_remote_uses_agent_port_when_no_fallback(self) -> None:
        """When neither the CLI run-dir port file nor config `local_port`
        resolve a port, the LaunchAgent's own port file must be consulted --
        this is the branch `if port is None:` (app/cli.py) guards, which the
        other LaunchAgent test above cannot exercise once a fallback port is
        already available.
        """
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:0",
                    local_port=None,
                ),
                env_path=path,
                environ=environ,
            )
            agent_pid_dir = Path(tmp) / "launchd"
            agent_pid_dir.mkdir(parents=True, exist_ok=True)
            (agent_pid_dir / LOCAL_PORT_FILE_NAME).write_text(
                "9123\n", encoding="utf-8"
            )
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch("app.cli.stop_local_server") as stop_server,
                patch("app.cli.sys") as fake_sys,
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=agent_pid_dir,
                ),
                patch("app.server_agent.bootout_loaded_agent") as bootout,
            ):
                fake_sys.platform = "darwin"
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://bunnify.example")
            bootout.assert_called_once()
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.args[0], agent_pid_dir)
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 9123)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Stopped the local Bunnify LaunchAgent", joined)

    def test_setup_switch_to_remote_reports_stop_failure(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            run_dir,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8123\n", encoding="utf-8")
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=RuntimeError("stuck process"),
                ),
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            # The remote switch still completes even though the stale local
            # server could not be stopped; the operator is warned instead,
            # with a command that actually works (`bunnify stop` itself
            # refuses once config.toml records remote mode).
            self.assertEqual(result, "https://bunnify.example")
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Could not stop the previous local Bunnify server", joined)
            self.assertIn("stuck process", joined)
            self.assertIn(f"--stop --pid-dir {managed}", joined)

    def test_setup_switch_to_remote_reports_launchagent_stop_failure(self) -> None:
        """The stop-failure warning must reference the LaunchAgent's own
        pid_dir (where its pid/port files actually live), not the CLI run
        dir, or the printed recovery command would find nothing to stop.
        """
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            save_preferences,
        )

        remote = _healthy_status()
        responses = iter(["n", "remote", "https://bunnify.example"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            agent_pid_dir = Path(tmp) / "launchd"
            agent_pid_dir.mkdir(parents=True, exist_ok=True)
            (agent_pid_dir / LOCAL_PORT_FILE_NAME).write_text(
                "8123\n", encoding="utf-8"
            )
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.cli.offer_remote_build_mismatch",
                    return_value=True,
                ),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=RuntimeError("stuck process"),
                ),
                patch("app.cli.sys") as fake_sys,
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=agent_pid_dir,
                ),
                patch("app.server_agent.bootout_loaded_agent") as bootout,
            ):
                fake_sys.platform = "darwin"
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://bunnify.example")
            bootout.assert_called_once()
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Could not stop the previous local Bunnify server", joined)
            self.assertIn("stuck process", joined)
            self.assertIn(f"--stop --pid-dir {agent_pid_dir}", joined)

    def test_setup_switch_to_unreachable_remote_still_stops_local_server(
        self,
    ) -> None:
        """Confirming an unverified remote URL still tears down the old local
        server: the config is saved regardless of reachability, so leaving
        the previous local process running would still violate the "exactly
        one mode active" guarantee from #417.
        """
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            run_dir,
            save_preferences,
        )

        responses = iter(["n", "remote", "https://broken.example", "y"])
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8123\n", encoding="utf-8")
            with (
                patch("app.cli.check_health", return_value=False),
                patch("app.cli.stop_local_server") as stop_server,
                patch("app.server_agent.is_agent_installed", return_value=False),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "https://broken.example")
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            joined = "\n".join(messages)
            self.assertIn("Stopped the previous local Bunnify server", joined)

    def test_setup_remote_to_remote_reconfigure_does_not_stop_local_server(
        self,
    ) -> None:
        """Reconfiguring remote -> remote must not touch any local server:
        the switch-cleanup guard is `existing.mode == "local"` only, and no
        other existing test exercises this false branch with a populated
        managed-port file, so a regression that drops or inverts the guard
        would otherwise pass the rest of the suite while `bunnify setup`
        started killing servers on ordinary remote reconfiguration.
        """
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            load_preferences,
            run_dir,
            save_preferences,
        )

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        responses = iter(["n", "", "https://new.example/"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://old.example",
                    local_port=None,
                ),
                env_path=path,
                environ=environ,
            )
            # A leftover port file would make the switch-cleanup helper stop
            # something if its guard were ever dropped or inverted.
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8123\n", encoding="utf-8")
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
                patch("app.cli.stop_local_server") as stop_server,
                # Defensive isolation: if the `existing.mode == "local"`
                # guard this test targets were ever dropped or inverted, the
                # helper would fall through to the *real* is_agent_installed
                # / bootout_loaded_agent on a macOS dev machine or runner
                # rather than a mock, which is exactly the isolation #417
                # requires the test harness to never risk.
                patch(
                    "app.server_agent.is_agent_installed", return_value=False
                ) as is_agent_installed,
                patch("app.server_agent.bootout_loaded_agent") as bootout,
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "https://new.example")
            stop_server.assert_not_called()
            is_agent_installed.assert_not_called()
            bootout.assert_not_called()
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            self.assertEqual(preferences.base_url, "https://new.example")

    def test_setup_local_persists_only_after_health(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import load_preferences

        healthy = HealthStatus(ok=True, version="0.3.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8123", 8123),
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=healthy),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: "",
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8123")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            joined = "\n".join(messages)
            self.assertIn("Bunnify version", joined)
            self.assertIn("- setup", joined)
            self.assertIn("running from", joined)
            self.assertIn("Port 8000 is free", joined)
            self.assertIn("Local Bunnify is healthy", joined)
            self.assertIn("Configured local Bunnify server", joined)
            self.assertIn("http://127.0.0.1:8123/search/?q=%s", joined)
            self.assertIn("chrome://settings/searchEngines", joined)
            self.assertIn("edge://settings/searchEngines", joined)
            self.assertIn("Shortcut / keyword: b", joined)
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "local")
            self.assertEqual(preferences.local_port, 8123)

    def test_setup_local_retry_uses_ephemeral_port(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import (
            ServerPreferences,
            load_preferences,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            responses = iter(["n", "local", "", ""])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    side_effect=[
                        RuntimeError("port unavailable"),
                        ("http://127.0.0.1:9123", 9123),
                    ],
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:9123")
            self.assertEqual(
                [call.kwargs["port"] for call in ensure_server.call_args_list],
                [8123, None],
            )
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 9123)

    def test_setup_local_prompts_for_selected_port(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import load_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            responses = iter(["n", "local", "8765"])
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8765", 8765),
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:8765")
            ensure_server.assert_called_once()
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8765)
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 8765)

    def test_setup_local_finds_next_free_port_when_busy(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            responses = iter(["n", "local", ""])
            messages: list[str] = []

            def port_free(port: int) -> bool:
                return port != 8000

            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8001", 8001),
                ) as ensure_server,
                patch(
                    "app.cli.fetch_health",
                    side_effect=lambda url: (
                        _healthy_status()
                        if ":8001" in url
                        else _healthy_status(ok=False)
                    ),
                ),
                patch("app.cli.check_health", side_effect=lambda url: ":8001" in url),
                patch("app.cli.port_is_free", side_effect=port_free),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8001")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8001)
            joined = "\n".join(messages)
            self.assertIn("already in use", joined)
            self.assertIn("Found free port 8001", joined)
            self.assertIn("http://127.0.0.1:8001/search/?q=%s", joined)
            self.assertIn("chrome://settings/searchEngines", joined)
            self.assertIn("edge://settings/searchEngines", joined)
            self.assertIn("Shortcut / keyword: b", joined)

    def test_setup_local_scan_reuses_healthy_bunnify(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            responses = iter(["n", "local", ""])
            messages: list[str] = []

            def port_free(port: int) -> bool:
                return port not in {8000, 8001}

            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8001", 8001),
                ) as ensure_server,
                patch(
                    "app.cli.fetch_health",
                    side_effect=lambda url: (
                        _healthy_status()
                        if ":8001" in url
                        else _healthy_status(ok=False)
                    ),
                ),
                patch("app.cli.check_health", side_effect=lambda url: ":8001" in url),
                patch("app.cli.port_is_free", side_effect=port_free),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8001")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8001)
            joined = "\n".join(messages)
            self.assertIn("Found healthy Bunnify on port 8001", joined)

    def test_setup_local_accepts_port_with_healthy_server(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import load_preferences

        healthy = _healthy_status()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            messages: list[str] = []
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=healthy),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=False),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = run_setup(
                    prompt_fn=lambda _message: "",
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            stop_server.assert_not_called()
            joined = "\n".join(messages)
            self.assertIn("already serving Bunnify 0.3.0 (abc123456789)", joined)
            self.assertNotIn("differs from this CLI", joined)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 8000)

    def test_setup_local_offers_restart_on_version_mismatch(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import LOCAL_PORT_FILE_NAME, run_dir

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        responses = iter(["n", "local", "", "y"])  # explicit y to restart
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8000\n", encoding="utf-8")
            port_state = {"free": False}

            def port_free(_port: int) -> bool:
                return port_state["free"]

            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", side_effect=port_free),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=lambda _pid_dir, **_kwargs: port_state.__setitem__(
                        "free", True
                    ),
                ) as stop_server,
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8000)
            self.assertTrue(stop_server.call_args.kwargs.get("replace_foreign_bunnify"))
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            joined = "\n".join(messages)
            self.assertIn("already serving Bunnify 0.2.0 (oldoldoldold)", joined)
            self.assertIn("older than this CLI", joined)
            self.assertIn("Stopped previous server", joined)

    def test_setup_local_reports_stop_failure_when_port_stays_busy(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import LOCAL_PORT_FILE_NAME, run_dir

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        responses = iter(["n", "local", "", "y"])
        messages: list[str] = []

        def prompt(_message: str) -> str:
            try:
                return next(responses)
            except StopIteration as exc:
                raise EOFError from exc

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8000\n", encoding="utf-8")

            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=False),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=RuntimeError("Port 8000 is still busy after stop"),
                ),
                self.assertRaises(ClientError),
            ):
                run_setup(
                    prompt_fn=prompt,
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            joined = "\n".join(messages)
            self.assertIn("Could not stop the managed server", joined)
            self.assertIn("still busy after stop", joined)

    def test_setup_local_reuses_unmanaged_mismatched_server_when_declined(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        messages: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=False),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = run_setup(
                    prompt_fn=lambda _message: "",
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            stop_server.assert_not_called()
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            joined = "\n".join(messages)
            self.assertIn("older than this CLI", joined)
            self.assertIn("Not recorded in this CLI run directory", joined)
            self.assertIn("Reusing the running server", joined)

    def test_setup_local_replaces_older_unmanaged_server_on_confirm(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        responses = iter(["n", "local", "", "y"])
        messages: list[str] = []
        port_state = {"free": False}

        def port_free(_port: int) -> bool:
            return port_state["free"]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", side_effect=port_free),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=lambda _pid_dir, **_kwargs: port_state.__setitem__(
                        "free", True
                    ),
                ) as stop_server,
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            stop_server.assert_called_once()
            self.assertEqual(stop_server.call_args.kwargs.get("port"), 8000)
            self.assertTrue(stop_server.call_args.kwargs.get("replace_foreign_bunnify"))
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            joined = "\n".join(messages)
            self.assertIn("older than this CLI", joined)
            self.assertIn("Stopped previous server", joined)

    def test_setup_local_discloses_stopping_managed_server_on_other_port(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import LOCAL_PORT_FILE_NAME, run_dir

        remote = _healthy_status(version="0.2.0", commit="oldoldoldold")
        responses = iter(["n", "local", "", "y"])
        messages: list[str] = []
        port_state = {"free": False}

        def port_free(_port: int) -> bool:
            return port_state["free"]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            managed = run_dir(environ=environ)
            managed.mkdir(parents=True, exist_ok=True)
            (managed / LOCAL_PORT_FILE_NAME).write_text("8123\n", encoding="utf-8")
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ),
                patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
                patch("app.cli.fetch_health", return_value=remote),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", side_effect=port_free),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=lambda _pid_dir, **_kwargs: port_state.__setitem__(
                        "free", True
                    ),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ=environ,
                    env_path=path,
                    print_fn=messages.append,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            joined = "\n".join(messages)
            self.assertIn("managed server on port 8123 will also be stopped", joined)

    def test_setup_local_normalizes_privileged_saved_port_default(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_setup
        from app.config import ServerPreferences, load_preferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            bookmarks = Path(tmp) / "bookmarks.json"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:700",
                    local_port=700,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            responses = iter(["n", "", ""])  # decline keep; local mode; port default
            with (
                patch("app.cli.ensure_user_bookmarks", return_value=bookmarks),
                patch(
                    "app.cli._ensure_local_server_for_setup",
                    return_value=("http://127.0.0.1:8000", 8000),
                ) as ensure_server,
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.port_is_free", return_value=True),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "http://127.0.0.1:8000")
            self.assertEqual(ensure_server.call_args.kwargs["port"], 8000)
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.local_port, 8000)

    def test_read_persisted_local_port_from_config_and_run_file(self) -> None:
        import tempfile
        from pathlib import Path

        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            read_persisted_local_port,
            run_dir,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            environ = {"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp}
            path = Path(tmp) / "bunnify" / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ=environ,
            )
            self.assertEqual(read_persisted_local_port(environ=environ), 8123)

            path.unlink()
            port_file = run_dir(environ=environ) / LOCAL_PORT_FILE_NAME
            self.assertEqual(port_file.read_text(encoding="utf-8"), "8123\n")
            self.assertEqual(read_persisted_local_port(environ=environ), 8123)

    def test_setup_remote_persists_verified_url(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import load_preferences

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            responses = iter(["n", "remote", "https://remote.example/"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )

            self.assertEqual(result, "https://remote.example")
            preferences = load_preferences(environ={}, env_path=path)
            self.assertIsNotNone(preferences)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")
            self.assertEqual(preferences.base_url, "https://remote.example")

    def test_setup_fresh_remote_offers_spotty_bunny(self) -> None:
        """Regression (#467): a fresh remote-mode setup never offered to
        install Spotty Bunny at all -- only local-mode setup did."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            responses = iter(["n", "remote", "https://remote.example/"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
                patch("app.cli._ensure_spotty_after_setup") as ensure_spotty,
            ):
                run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )
            ensure_spotty.assert_called_once()

    def test_setup_kept_remote_offers_spotty_bunny(self) -> None:
        """Regression (#467): re-confirming ('Keep this configuration?')
        an existing remote setup also skipped the Spotty Bunny hint."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import ServerPreferences, save_preferences

        matching = HealthStatus(ok=True, version="0.10.0", commit="abc123456789")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://remote.example",
                    local_port=None,
                ),
                env_path=path,
                environ={},
            )
            responses = iter(["y"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=matching),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "abc123456789"),
                ),
                patch("app.cli._ensure_spotty_after_setup") as ensure_spotty,
            ):
                run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )
            ensure_spotty.assert_called_once()

    def test_setup_remote_aborts_when_mismatch_declined(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import ClientError, HealthStatus

        remote = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            responses = iter(["n", "remote", "https://remote.example/", ""])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
            ):
                with self.assertRaises(ClientError) as ctx:
                    run_setup(
                        prompt_fn=lambda _message: next(responses),
                        env_path=path,
                        print_fn=lambda _message: None,
                    )
            self.assertIn("Setup aborted", str(ctx.exception))
            self.assertFalse(path.exists())

    def test_setup_remote_allows_mismatch_bypass(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import run_setup
        from app.client import HealthStatus
        from app.config import load_preferences

        remote = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            responses = iter(["n", "remote", "https://remote.example/", "y"])
            with (
                patch("app.cli.check_health", return_value=True),
                patch("app.cli.fetch_health", return_value=remote),
                patch(
                    "app.coherence.get_build_info",
                    return_value=("0.10.0", "newnewnewnew"),
                ),
            ):
                result = run_setup(
                    prompt_fn=lambda _message: next(responses),
                    env_path=path,
                    print_fn=lambda _message: None,
                )
            self.assertEqual(result, "https://remote.example")
            preferences = load_preferences(environ={}, env_path=path)
            assert preferences is not None
            self.assertEqual(preferences.mode, "remote")

    @patch("app.cli.resolve_shortcut")
    @patch("app.cli.fetch_key_entries")
    def test_repl_quit_key_collision_opens_shortcut(
        self,
        mock_fetch_entries,
        mock_resolve,
    ) -> None:
        mock_fetch_entries.return_value = [KeyEntry(key="quit")]
        mock_resolve.return_value = ResolvedShortcut(
            url="https://example.com/quit", kind="bookmark", key="quit"
        )
        opened: list[str] = []
        calls = {"n": 0}

        def input_fn(_prompt: str) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                return "quit"
            raise EOFError

        def opener(url: str) -> bool:
            opened.append(url)
            return True

        with patch("sys.stdout", new_callable=StringIO):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=True,
                    opener=opener,
                    input_fn=input_fn,
                )

        self.assertEqual(opened, ["https://example.com/quit"])
        mock_resolve.assert_called_once_with(
            "quit", base_url="http://127.0.0.1:8000", strict=True
        )

    def test_noninteractive_falls_back_to_default(self) -> None:
        import tempfile
        from pathlib import Path

        from app.client import DEFAULT_BASE_URL
        from app.config import read_base_url_from_env_file, resolve_base_url

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bunnify.env"
            url = resolve_base_url(
                cli_value=None,
                environ={},
                env_path=path,
                persist=True,
                allow_prompt=False,
            )
            self.assertEqual(url, DEFAULT_BASE_URL)
            self.assertIsNone(read_base_url_from_env_file(path))

    def test_setup_shortcut_invokes_setup(self) -> None:
        from app.cli import main

        with patch("app.cli.run_setup", return_value="http://127.0.0.1:8000") as setup:
            result = CliRunner().invoke(main, ["setup"])

        self.assertEqual(result.exit_code, 0, result.output)
        setup.assert_called_once()

    def test_onboard_prints_next_steps(self) -> None:
        from app.cli import main

        mock_state = InstallState(
            bookmarks_ready=False,
            command_path="/Users/me/.local/bin/bunnify",
            macos_extra=False,
            macos_platform=False,
            pipx_app_path="/Users/me/.local/bin/bunnify",
            pipx_version_label="0.8.3 (abc12345)",
            preferences_ready=False,
            pypi_latest="0.8.3",
            server_agent_installed=False,
            source_checkout=False,
            spotty_agent_installed=False,
            upgrade_available=False,
            version_label="0.8.3 (abc12345)",
        )
        with (
            patch("app.onboard.detect_install_state", return_value=mock_state),
            patch("app.onboard.sys.stdin") as stdin,
            patch("app.onboard.sys.stdout") as stdout_tty,
        ):
            stdin.isatty.return_value = False
            stdout_tty.isatty.return_value = False
            result = CliRunner().invoke(main, ["onboard"])
            self.assertEqual(result.exit_code, 0)
            self.assertIn("Already installed:", result.output)
            self.assertIn("bookmarks.json", result.output)
            self.assertIn("bunnify setup", result.output)
            self.assertIn("CHROME_SETUP.md", result.output)
            self.assertIn("bunnify upgrade", result.output)
            self.assertIn("preferred", result.output.lower())

            flagged = CliRunner().invoke(main, ["--onboard"])
            self.assertEqual(flagged.exit_code, 0)
            self.assertIn("bunnify setup", flagged.output)

    def test_completion_bash_prints_script(self) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--completion", "bash"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("_bunnify_completion", result.output)
        self.assertIn("complete -F _bunnify_completion bunnify", result.output)

    def test_completion_unsupported_shell_exits_two(self) -> None:
        from app.cli import main

        for shell in ("zsh", "fish"):
            with self.subTest(shell=shell):
                result = CliRunner().invoke(main, ["--completion", shell])
                self.assertEqual(result.exit_code, 2)
                self.assertIn("not yet supported", result.output)

    def test_completion_invalid_shell_is_usage_error(self) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--completion", "powershell"])

        self.assertEqual(result.exit_code, 2)
        self.assertIn("Invalid value", result.output)

    def test_completion_missing_value_is_usage_error(self) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--completion"])

        self.assertEqual(result.exit_code, 2)

    def test_completion_missing_script_errors(self) -> None:
        from app.cli import main

        with patch("app.cli.completion_script_bytes", return_value=None):
            result = CliRunner().invoke(main, ["--completion", "bash"])

        self.assertEqual(result.exit_code, 1)
        self.assertIn("unable to locate", result.output)

    def test_upgrade_runs_pipx_and_explains_checkout(self) -> None:
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        completed = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"],
            0,
            "",
            "",
        )
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.is_source_checkout", return_value=True),
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch(
                "app.cli._pipx_bunnify_path",
                return_value=Path("/Users/me/.local/bin/bunnify"),
            ),
            patch(
                "app.cli._read_executable_build",
                side_effect=["0.4.0 (oldoldoldold)", "0.5.0 (newnewnewnew)"],
            ),
            patch("app.cli.subprocess.run", return_value=completed) as run,
            patch("app.cli._refresh_macos_launch_agents") as refresh_agents,
        ):
            result = CliRunner().invoke(main, ["upgrade"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Bunnify version", result.output)
        self.assertIn("- upgrade", result.output)
        self.assertIn("From: ", result.output)
        self.assertIn("To:   0.5.0 (PyPI latest", result.output)
        self.assertIn("To:   0.5.0 (newnewnewnew)", result.output)
        self.assertIn("git checkout", result.output)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/pipx", "upgrade", "bunnify"])
        refresh_agents.assert_called_once()
        self.assertTrue(refresh_agents.call_args.kwargs["include_spotty"])

    def test_upgrade_warns_when_pypi_lags_the_github_release(self) -> None:
        import subprocess
        from pathlib import Path

        from app.cli import main

        completed = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"], 0, "", ""
        )
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.is_source_checkout", return_value=True),
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch("app.cli._github_latest_release_version", return_value="0.5.1"),
            patch(
                "app.cli._pipx_bunnify_path",
                return_value=Path("/Users/me/.local/bin/bunnify"),
            ),
            patch(
                "app.cli._read_executable_build",
                side_effect=["0.5.0 (oldoldoldold)", "0.5.0 (oldoldoldold)"],
            ),
            patch("app.cli.subprocess.run", return_value=completed),
            patch("app.cli._refresh_macos_launch_agents"),
        ):
            result = CliRunner().invoke(main, ["upgrade"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(
            "GitHub has release 0.5.1, but PyPI still lists 0.5.0", result.output
        )
        self.assertIn("not published to PyPI yet", result.output)

    def test_upgrade_refreshes_the_agents_in_the_upgraded_binary(self) -> None:
        """The refresh runs in the new install, not with modules loaded pre-upgrade."""
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        pipx_done = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"], 0, "", ""
        )
        refreshed = subprocess.CompletedProcess(
            [], 0, "Refreshing Bunnify server LaunchAgent…\n", ""
        )
        calls: list[list[str]] = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            return pipx_done if argv[0] == "/usr/bin/pipx" else refreshed

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                patch("app.cli.sys.platform", "darwin"),
                patch("app.cli.is_source_checkout", return_value=False),
                patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
                patch("app.cli.macos_extra_installed", return_value=False),
                patch("app.cli._pypi_latest_version", return_value="0.5.0"),
                patch("app.cli._pipx_bunnify_path", return_value=app),
                patch(
                    "app.cli._read_executable_build",
                    side_effect=["0.4.0 (old)", "0.5.0 (new)"],
                ),
                patch("app.cli.subprocess.run", side_effect=fake_run),
                patch("app.cli._refresh_macos_launch_agents") as in_process,
            ):
                result = CliRunner().invoke(main, ["upgrade"])
        self.assertEqual(result.exit_code, 0, result.output)
        in_process.assert_not_called()
        self.assertIn([str(app), "--refresh-agents", "all"], calls)
        self.assertIn("Refreshing Bunnify server LaunchAgent", result.output)

    def test_refresh_hand_off_modes_and_failures(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import _refresh_agents_after_upgrade
        from app.theme import Theme

        theme = Theme(enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            lines: list[str] = []
            runner = MagicMock(
                return_value=subprocess.CompletedProcess([], 0, "out\n", "warn\n")
            )
            _refresh_agents_after_upgrade(
                pipx_app=app,
                include_spotty=False,
                runner=runner,
                print_fn=lines.append,
                theme=theme,
            )
            self.assertEqual(
                runner.call_args.args[0], [str(app), "--refresh-agents", "server"]
            )
            self.assertEqual(lines, ["out", "warn"])

            lines.clear()
            runner.return_value = subprocess.CompletedProcess([], 1, "", "")
            _refresh_agents_after_upgrade(
                pipx_app=app,
                include_spotty=True,
                runner=runner,
                print_fn=lines.append,
                theme=theme,
            )
            self.assertTrue(any("did not finish" in line for line in lines))

            lines.clear()
            runner.side_effect = OSError("exec format error")
            with patch("app.cli._refresh_agents_in_process") as in_process:
                _refresh_agents_after_upgrade(
                    pipx_app=app,
                    include_spotty=True,
                    runner=runner,
                    print_fn=lines.append,
                    theme=theme,
                )
            in_process.assert_not_called()
            self.assertTrue(
                any("Could not run the upgraded bunnify" in line for line in lines)
            )

    def test_refresh_falls_back_when_the_upgraded_bunnify_lacks_the_option(
        self,
    ) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import _refresh_agents_after_upgrade
        from app.theme import Theme

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            lines: list[str] = []
            runner = MagicMock(
                return_value=subprocess.CompletedProcess(
                    [], 2, "", "Error: No such option: --refresh-agents\n"
                )
            )
            with patch("app.cli._refresh_agents_in_process") as in_process:
                _refresh_agents_after_upgrade(
                    pipx_app=app,
                    include_spotty=True,
                    runner=runner,
                    print_fn=lines.append,
                    theme=Theme(enabled=False),
                )
        in_process.assert_called_once()
        self.assertEqual(lines, [])

    def test_windows_refresh_failure_is_propagated(self) -> None:
        from unittest.mock import patch

        from app.cli import _refresh_agents_in_process
        from app.theme import Theme

        for refreshed in (True, False):
            with self.subTest(refreshed=refreshed):
                with (
                    patch("app.cli.sys.platform", "win32"),
                    patch(
                        "app.cli._refresh_windows_spotty_bunny_task",
                        return_value=refreshed,
                    ),
                ):
                    self.assertIs(
                        _refresh_agents_in_process(
                            include_spotty=True,
                            print_fn=lambda _m: None,
                            theme=Theme(enabled=False),
                        ),
                        refreshed,
                    )

    def test_interactive_refresh_inherits_all_streams(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import _refresh_agents_after_upgrade
        from app.theme import Theme

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            runner = MagicMock(
                return_value=subprocess.CompletedProcess([], 0, None, "")
            )
            for tty in (True, False):
                with (
                    self.subTest(tty=tty),
                    patch("app.cli.sys.stdin.isatty", return_value=tty),
                    patch("app.cli.sys.stdout.isatty", return_value=tty),
                ):
                    runner.reset_mock()
                    _refresh_agents_after_upgrade(
                        pipx_app=app,
                        include_spotty=True,
                        runner=runner,
                        print_fn=lambda _m: None,
                        theme=Theme(enabled=False),
                    )
                    kwargs = runner.call_args.kwargs
                    if tty:
                        self.assertNotIn("stderr", kwargs)
                        self.assertNotIn("stdout", kwargs)
                        self.assertNotIn("capture_output", kwargs)
                    else:
                        self.assertTrue(kwargs["capture_output"])

    def test_delegated_refresh_skips_the_parent_coherence_check(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        done = subprocess.CompletedProcess(["pipx"], 0, "", "")
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                patch("app.cli.sys.platform", "darwin"),
                patch("app.cli.is_source_checkout", return_value=False),
                patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
                patch("app.cli.macos_extra_installed", return_value=False),
                patch("app.cli._pypi_latest_version", return_value="0.5.0"),
                patch("app.cli._pipx_bunnify_path", return_value=app),
                patch("app.cli._read_executable_build", return_value="0.5.0 (new)"),
                patch("app.cli.subprocess.run", return_value=done),
                patch("app.cli._report_post_upgrade_coherence") as coherence,
            ):
                result = CliRunner().invoke(main, ["upgrade"])
        self.assertEqual(result.exit_code, 0, result.output)
        coherence.assert_not_called()

    def test_hand_off_passes_the_env_file(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock

        from app.cli import _refresh_agents_after_upgrade
        from app.theme import Theme

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
            status = _refresh_agents_after_upgrade(
                pipx_app=app,
                include_spotty=True,
                runner=runner,
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
                env_path=Path("/cfg/config.toml"),
            )
        self.assertEqual(status, "delegated")
        self.assertEqual(
            runner.call_args.args[0],
            [
                str(app),
                "--env-file",
                str(Path("/cfg/config.toml")),
                "--refresh-agents",
                "all",
            ],
        )

    def test_failed_refresh_fails_the_upgrade_and_skips_recovery(self) -> None:
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        done = subprocess.CompletedProcess(["pipx"], 0, "", "")
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch("app.cli._pipx_bunnify_path", return_value=Path("/nope/bunnify")),
            patch("app.cli._read_executable_build", return_value="0.5.0 (new)"),
            patch("app.cli.subprocess.run", return_value=done),
            patch("app.cli._refresh_macos_launch_agents", return_value=False),
            patch("app.cli._report_post_upgrade_coherence") as coherence,
        ):
            result = CliRunner().invoke(main, ["upgrade"])
        self.assertNotEqual(result.exit_code, 0, result.output)
        self.assertIn("agent refresh failed", result.output)
        coherence.assert_not_called()

    def test_setup_after_upgrade_option_runs_setup_and_the_parent_delegates(
        self,
    ) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import _run_setup_in_upgraded_binary, main
        from app.client import ClientError

        with patch("app.cli.run_setup") as setup:
            result = CliRunner().invoke(main, ["--setup-after-upgrade"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(setup.call_args.kwargs["skip_keep_confirmation"])

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "bunnify"
            app.write_text("#!/bin/sh\n", encoding="utf-8")
            runner = MagicMock(return_value=subprocess.CompletedProcess([], 0))
            _run_setup_in_upgraded_binary(pipx_app=app, env_path=None, runner=runner)
            self.assertEqual(
                runner.call_args.args[0], [str(app), "--setup-after-upgrade"]
            )
            runner.return_value = subprocess.CompletedProcess([], 3)
            with self.assertRaises(ClientError):
                _run_setup_in_upgraded_binary(
                    pipx_app=app, env_path=None, runner=runner
                )
            runner.side_effect = OSError("boom")
            with self.assertRaises(ClientError):
                _run_setup_in_upgraded_binary(
                    pipx_app=app, env_path=None, runner=runner
                )

    def test_failed_refresh_stops_before_the_reconfigure_setup(self) -> None:
        import subprocess
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import run_upgrade
        from app.client import ClientError
        from app.theme import Theme

        done = subprocess.CompletedProcess(["pipx"], 0, "", "")
        prefs = MagicMock(base_url="http://localhost:8000")
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch("app.cli._pipx_bunnify_path", return_value=Path("/nope/bunnify")),
            patch("app.cli._read_executable_build", return_value="0.5.0 (new)"),
            patch("app.cli.load_preferences", return_value=prefs),
            patch("app.cli.format_server_preferences_summary", return_value=[]),
            patch("app.cli._refresh_macos_launch_agents", return_value=False),
            patch("app.cli._report_post_upgrade_coherence"),
            patch("app.cli.run_setup") as setup,
        ):
            with self.assertRaises(ClientError):
                run_upgrade(
                    print_fn=lambda _m: None,
                    pipx_bin="/usr/bin/pipx",
                    prompt_fn=lambda _p: "n",  # decline "Keep this configuration?"
                    run_fn=lambda *_a, **_k: done,
                    theme=Theme(enabled=False),
                )
        setup.assert_not_called()

    def test_usage_error_from_a_terminal_run_falls_back_in_process(self) -> None:
        import subprocess

        from app.cli import _lacks_refresh_option

        self.assertTrue(
            _lacks_refresh_option(subprocess.CompletedProcess([], 2, None, None))
        )
        self.assertFalse(
            _lacks_refresh_option(subprocess.CompletedProcess([], 1, None, None))
        )
        self.assertFalse(
            _lacks_refresh_option(
                subprocess.CompletedProcess([], 2, "", "Error: other problem")
            )
        )

    def test_refresh_falls_back_in_process_without_an_upgraded_binary(self) -> None:
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        from app.cli import _refresh_agents_after_upgrade
        from app.theme import Theme

        runner = MagicMock()
        with patch("app.cli._refresh_agents_in_process") as in_process:
            _refresh_agents_after_upgrade(
                pipx_app=Path("/does/not/exist/bunnify"),
                include_spotty=True,
                runner=runner,
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
            )
        runner.assert_not_called()
        in_process.assert_called_once()

    def test_the_hidden_refresh_agents_option_runs_the_refresh_and_exits(self) -> None:
        from unittest.mock import patch

        from app.cli import main

        for refreshed, code in ((True, 0), (False, 1)):
            with self.subTest(refreshed=refreshed):
                with (
                    patch(
                        "app.cli._refresh_agents_in_process", return_value=refreshed
                    ) as refresh,
                    patch("app.cli._report_post_upgrade_coherence") as coherence,
                ):
                    result = CliRunner().invoke(main, ["--refresh-agents", "server"])
                self.assertEqual(result.exit_code, code, result.output)
                self.assertFalse(refresh.call_args.kwargs["include_spotty"])
                # The upgraded process also runs the coherence check, but
                # only after a refresh that worked.
                self.assertEqual(coherence.called, refreshed)
        with (
            patch("app.cli._refresh_agents_in_process", return_value=True) as refresh,
            patch("app.cli._report_post_upgrade_coherence"),
        ):
            CliRunner().invoke(main, ["--refresh-agents", "all"])
        self.assertTrue(refresh.call_args.kwargs["include_spotty"])

    def test_upgrade_of_a_git_install_does_not_promise_a_pypi_version(self) -> None:
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        completed = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"], 0, "", ""
        )
        spec = "git+https://github.com/the-hcma/bunnify@main"
        with (
            patch("app.cli.sys.platform", "linux"),
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli._pipx_vcs_install_spec", return_value=spec),
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch("app.cli.macos_extra_installed", return_value=False),
            patch("app.cli._pypi_latest_version", return_value="9.9.9") as pypi,
            patch(
                "app.cli._pipx_bunnify_path",
                return_value=Path("/Users/me/.local/bin/bunnify"),
            ),
            patch(
                "app.cli._read_executable_build",
                side_effect=["0.15.0 (aaaaaaaaaaaa)", "0.15.0 (bbbbbbbbbbbb)"],
            ),
            patch("app.cli.subprocess.run", return_value=completed),
        ):
            result = CliRunner().invoke(main, ["upgrade"])

        self.assertEqual(result.exit_code, 0, result.output)
        pypi.assert_not_called()
        self.assertIn(f"To:   re-install from {spec}", result.output)
        self.assertNotIn("PyPI latest", result.output)
        self.assertNotIn("9.9.9", result.output)
        self.assertIn("To:   0.15.0 (bbbbbbbbbbbb)", result.output)

    def test_help_examples_use_the_installed_command_not_checkout_scripts(
        self,
    ) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("./scripts/", result.output)
        for example in (
            "bunnify vault",
            "bunnify setup",
            "bunnify --version",
            "bunnify --fzf",
            "bunnify --list-keys | fzf",
        ):
            self.assertIn(example, result.output)

    def test_help_describes_spotty_bunny_for_every_platform(self) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Windows Scheduled Task", result.output)
        self.assertIn("macOS LaunchAgent", result.output)
        self.assertNotIn("macOS Spotty Bunny", result.output)
        # The installed entry point, not a checkout-relative script.
        self.assertNotIn("./scripts/spotty-bunny", result.output)
        self.assertIn("spotty-bunny --verbose", result.output)

    def test_upgrade_restores_macos_extra_after_pipx_upgrade(self) -> None:
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        completed = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"], 0, "", ""
        )
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli.shutil.which", return_value="/usr/bin/pipx"),
            patch(
                "app.cli.macos_extra_installed",
                side_effect=[True, False],
            ),
            patch("app.cli.install_macos_extra", return_value=True) as restore,
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch(
                "app.cli._pipx_bunnify_path",
                return_value=Path("/Users/me/.local/bin/bunnify"),
            ),
            patch(
                "app.cli._read_executable_build",
                side_effect=["0.4.0 (oldoldoldold)", "0.5.0 (newnewnewnew)"],
            ),
            patch("app.cli.subprocess.run", return_value=completed),
            patch("app.cli._refresh_macos_launch_agents"),
        ):
            result = CliRunner().invoke(main, ["upgrade"])

        self.assertEqual(result.exit_code, 0, result.output)
        restore.assert_called_once()
        self.assertEqual(restore.call_args.args[0], "/usr/bin/pipx")

    def test_upgrade_refreshes_installed_launch_agents(self) -> None:
        from unittest.mock import patch

        from app.cli import _refresh_macos_launch_agents
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.server_agent.is_agent_installed", return_value=True),
            patch("app.server_agent.upgrade_agent", return_value=0) as server,
            patch("app.spotty_bunny_agent.is_agent_installed", return_value=True),
            patch("app.spotty_bunny_agent.upgrade_agent", return_value=0) as spotty,
        ):
            _refresh_macos_launch_agents(
                include_spotty=True,
                print_fn=messages.append,
                theme=Theme(enabled=False),
            )
        server.assert_called_once()
        spotty.assert_called_once()
        self.assertTrue(spotty.call_args.kwargs.get("skip_chord_confirm"))
        joined = "\n".join(messages)
        self.assertIn("server LaunchAgent refreshed", joined)
        self.assertIn("Spotty Bunny LaunchAgent refreshed", joined)

        messages.clear()
        with (
            patch("app.server_agent.is_agent_installed", return_value=True),
            patch("app.server_agent.upgrade_agent", return_value=0) as server_only,
            patch("app.spotty_bunny_agent.is_agent_installed") as spotty_installed,
            patch("app.spotty_bunny_agent.upgrade_agent") as spotty_upgrade,
        ):
            _refresh_macos_launch_agents(
                include_spotty=False,
                print_fn=messages.append,
                theme=Theme(enabled=False),
            )
        server_only.assert_called_once()
        spotty_installed.assert_not_called()
        spotty_upgrade.assert_not_called()

    def test_refresh_windows_spotty_bunny_task_when_installed(self) -> None:
        from unittest.mock import patch

        from app.cli import _refresh_windows_spotty_bunny_task
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.spotty_bunny_agent_win32.is_agent_installed", return_value=True),
            patch(
                "app.spotty_bunny_agent_win32.upgrade_agent", return_value=0
            ) as spotty,
        ):
            _refresh_windows_spotty_bunny_task(
                print_fn=messages.append,
                theme=Theme(enabled=False),
            )
        spotty.assert_called_once()
        self.assertIn("Spotty Bunny Scheduled Task refreshed", "\n".join(messages))

    def test_refresh_windows_spotty_bunny_task_skips_when_not_installed(self) -> None:
        from unittest.mock import patch

        from app.cli import _refresh_windows_spotty_bunny_task
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch(
                "app.spotty_bunny_agent_win32.is_agent_installed", return_value=False
            ),
            patch("app.spotty_bunny_agent_win32.upgrade_agent") as spotty,
        ):
            _refresh_windows_spotty_bunny_task(
                print_fn=messages.append,
                theme=Theme(enabled=False),
            )
        spotty.assert_not_called()
        self.assertEqual(messages, [])

    def test_refresh_windows_spotty_bunny_task_warns_on_failure(self) -> None:
        from unittest.mock import patch

        from app.cli import _refresh_windows_spotty_bunny_task
        from app.theme import Theme

        messages: list[str] = []
        with (
            patch("app.spotty_bunny_agent_win32.is_agent_installed", return_value=True),
            patch("app.spotty_bunny_agent_win32.upgrade_agent", return_value=1),
        ):
            _refresh_windows_spotty_bunny_task(
                print_fn=messages.append,
                theme=Theme(enabled=False),
            )
        joined = "\n".join(messages)
        self.assertIn("Scheduled Task refresh failed", joined)
        self.assertIn("bunnify spotty-bunny upgrade", joined)

    def test_upgrade_refreshes_windows_spotty_bunny_task(self) -> None:
        """Regression (#467): `bunnify upgrade` rewrote the macOS LaunchAgent
        after a pipx upgrade but left the Windows Scheduled Task untouched."""
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main

        completed = subprocess.CompletedProcess(
            ["pipx", "upgrade", "bunnify"], 0, "", ""
        )
        with (
            patch("app.cli.sys.platform", "win32"),
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli.shutil.which", return_value="C:\\pipx\\pipx.exe"),
            patch("app.cli._pypi_latest_version", return_value="0.5.0"),
            patch(
                "app.cli._pipx_bunnify_path",
                return_value=Path("C:/Users/me/.local/bin/bunnify.exe"),
            ),
            patch(
                "app.cli._read_executable_build",
                side_effect=["0.4.0 (oldoldoldold)", "0.5.0 (newnewnewnew)"],
            ),
            patch("app.cli.subprocess.run", return_value=completed),
            patch(
                "app.cli._refresh_windows_spotty_bunny_task"
            ) as refresh_windows_spotty,
            patch("app.cli._refresh_macos_launch_agents") as refresh_macos,
            # Not under test here -- avoids a real network call through
            # ssl's Windows-cert-store code path, which this Linux test
            # box can't satisfy once sys.platform is faked to "win32".
            patch("app.cli._report_post_upgrade_coherence"),
        ):
            result = CliRunner().invoke(main, ["upgrade"])

        self.assertEqual(result.exit_code, 0, result.output)
        refresh_windows_spotty.assert_called_once()
        refresh_macos.assert_not_called()

    def test_report_post_upgrade_coherence_uses_upgraded_build_label(self) -> None:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.client import HealthStatus
        from app.coherence import LocalCoherenceReport
        from app.theme import Theme

        server = HealthStatus(ok=True, version="0.10.0", commit="newnewnewnew")
        report = LocalCoherenceReport(
            local_commit="oldoldoldold",
            local_version="0.9.0",
            server=server,
            spotty_commit="oldspotty1",
            spotty_running=True,
        )
        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.load_preferences", return_value=None),
            patch("app.cli.resolve_base_url", return_value="http://127.0.0.1:8000"),
            patch("app.cli.assess_local_coherence", return_value=report),
            patch("app.cli.get_build_info", return_value=("0.9.0", "oldoldoldold")),
            patch("app.cli.ensure_local_spotty_aligned", return_value=True) as spotty,
            patch(
                "app.cli.running_spotty_commit",
                return_value=(True, "newnewnewnew"),
            ),
        ):
            _report_post_upgrade_coherence(
                print_fn=messages.append,
                theme=Theme(enabled=False),
                refresh_launch_agents=True,
                upgraded_build="0.10.0 (newnewnewnew)",
            )
        joined = "\n".join(messages)
        self.assertNotIn("Local server is", joined)
        spotty.assert_called_once_with(
            cli_commit="newnewnewnew",
            force_restart=True,
            print_fn=messages.append,
        )
        self.assertIn("Spotty Bunny restarted", joined)

    def _post_upgrade_local_output(
        self,
        server_version: str,
        origin: ServerOrigin | None = None,
        platform: str = "linux",
    ) -> str:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.client import HealthStatus
        from app.coherence import LocalCoherenceReport
        from app.theme import Theme

        report = LocalCoherenceReport(
            local_commit="oldoldoldold",
            local_version="0.9.0",
            server=HealthStatus(ok=True, version=server_version, commit="srvsrvsrvsrv"),
            spotty_commit="newnewnewnew",
            spotty_running=False,
        )
        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", platform),
            patch("app.cli.load_preferences", return_value=None),
            patch("app.cli.resolve_base_url", return_value="http://127.0.0.1:8000"),
            patch("app.cli.assess_local_coherence", return_value=report),
            # Never read the real LaunchAgent plist of whoever runs the tests.
            patch("app.server_agent.describe_server_origin", return_value=origin),
            patch("app.server_agent._port_served_by_pid_dir", return_value=True),
        ):
            _report_post_upgrade_coherence(
                print_fn=messages.append,
                theme=Theme(enabled=False),
                refresh_launch_agents=False,
                upgraded_build="0.10.0 (newnewnewnew)",
            )
        return "\n".join(messages)

    def test_post_upgrade_coherence_ignores_an_agent_on_another_port(self) -> None:
        from app.server_agent import ServerOrigin

        # The configured server is on 8000; the plist's checkout serves 8765.
        output = self._post_upgrade_local_output(
            "0.9.0",
            ServerOrigin("checkout", "/s/b/scripts/bunnify-server", "/p", "/s/b", 8765),
            platform="darwin",
        )
        self.assertIn("Run: bunnify-server upgrade", output)
        self.assertNotIn("The server runs from", output)
        self.assertNotIn("source checkout", output)

    def test_post_upgrade_coherence_hint_names_a_source_checkout(self) -> None:
        from app.server_agent import ServerOrigin

        output = self._post_upgrade_local_output(
            "0.9.0",
            ServerOrigin("checkout", "/s/b/scripts/bunnify-server", "/p", "/s/b"),
            platform="darwin",
        )
        self.assertIn("The server runs from: source checkout /s/b", output)
        self.assertIn("source checkout (/s/b)", output)
        self.assertNotIn("Run: bunnify-server upgrade", output)

    def test_post_upgrade_coherence_suggests_server_upgrade_only_when_behind(
        self,
    ) -> None:
        self.assertIn(
            "bunnify-server upgrade", self._post_upgrade_local_output("0.9.0")
        )

    def test_post_upgrade_warning_has_no_origin_off_macos(self) -> None:
        from app.server_agent import ServerOrigin

        output = self._post_upgrade_local_output(
            "0.9.0",
            ServerOrigin("checkout", "/s/b/scripts/bunnify-server", "/p", "/s/b"),
        )
        self.assertNotIn("The server runs from", output)
        self.assertIn("Run: bunnify-server upgrade", output)

    def test_post_upgrade_coherence_no_upgrade_hint_when_server_ahead(self) -> None:
        output = self._post_upgrade_local_output("0.11.0")
        self.assertIn("Local server is", output)
        self.assertNotIn("bunnify-server upgrade", output)

    def test_report_post_upgrade_coherence_skips_when_build_unreadable(self) -> None:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.theme import Theme

        messages: list[str] = []
        with patch("app.cli.assess_local_coherence") as assess:
            _report_post_upgrade_coherence(
                print_fn=messages.append,
                theme=Theme(enabled=False),
                refresh_launch_agents=True,
                upgraded_build=None,
            )
        assess.assert_not_called()
        self.assertIn("skipping version coherence checks", "\n".join(messages))

    def test_report_post_upgrade_coherence_uses_preferences_base_url(self) -> None:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.client import HealthStatus
        from app.coherence import LocalCoherenceReport
        from app.config import ServerPreferences
        from app.theme import Theme

        server = HealthStatus(ok=True, version="0.10.0", commit="newnewnewnew")
        report = LocalCoherenceReport(
            local_commit="oldoldoldold",
            local_version="0.9.0",
            server=server,
            spotty_commit="newnewnewnew",
            spotty_running=False,
        )
        preferences = ServerPreferences(
            mode="local",
            base_url="http://127.0.0.1:8765",
            local_port=8765,
        )
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.load_preferences", return_value=preferences),
            patch("app.cli.resolve_base_url") as resolve,
            patch("app.cli.assess_local_coherence", return_value=report) as assess,
        ):
            _report_post_upgrade_coherence(
                print_fn=lambda _line: None,
                theme=Theme(enabled=False),
                refresh_launch_agents=False,
                upgraded_build="0.10.0 (newnewnewnew)",
            )
        resolve.assert_not_called()
        assess.assert_called_once_with(base_url="http://127.0.0.1:8765")

    def test_report_post_upgrade_coherence_remote_mismatch(self) -> None:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.client import HealthStatus
        from app.config import ServerPreferences
        from app.theme import Theme

        remote = HealthStatus(ok=True, version="0.9.0", commit="oldoldoldold")
        preferences = ServerPreferences(
            mode="remote",
            base_url="https://remote.example/",
            local_port=None,
        )
        messages: list[str] = []
        with (
            patch("app.cli.load_preferences", return_value=preferences),
            patch("app.cli.fetch_health", return_value=remote),
            patch("app.cli.assess_local_coherence") as assess,
        ):
            _report_post_upgrade_coherence(
                print_fn=messages.append,
                theme=Theme(enabled=False),
                refresh_launch_agents=True,
                upgraded_build="0.10.0 (newnewnewnew)",
            )
        assess.assert_not_called()
        joined = "\n".join(messages)
        self.assertIn("Remote server is 0.9.0 (oldoldoldold)", joined)
        self.assertIn("this install is 0.10.0 (newnewnewnew)", joined)

    def test_report_post_upgrade_coherence_skips_malformed_build_label(self) -> None:
        from unittest.mock import patch

        from app.cli import _report_post_upgrade_coherence
        from app.theme import Theme

        messages: list[str] = []
        with patch("app.cli.assess_local_coherence") as assess:
            _report_post_upgrade_coherence(
                print_fn=messages.append,
                theme=Theme(enabled=False),
                refresh_launch_agents=True,
                upgraded_build="0.10.0 without parens",
            )
        assess.assert_not_called()
        self.assertIn("skipping version coherence checks", "\n".join(messages))

    def test_ensure_local_server_for_setup_reuses_matching_build(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _ensure_local_server_for_setup
        from app.client import HealthStatus
        from app.theme import Theme

        matching = HealthStatus(ok=True, version="0.3.0", commit="abc123456789")
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.fetch_health", return_value=matching),
            patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
            patch("app.cli.builds_match", return_value=True),
            patch("app.server_agent.is_agent_installed", return_value=True),
            patch("app.server_agent.install_agent") as install,
        ):
            url, port = _ensure_local_server_for_setup(
                port=8123,
                pid_dir=Path("/tmp/bunnify-run"),
                bookmarks=None,
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
            )
        self.assertEqual((url, port), ("http://127.0.0.1:8123", 8123))
        install.assert_not_called()

    def test_ensure_local_server_for_setup_installs_agent_when_server_up(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _ensure_local_server_for_setup
        from app.client import HealthStatus
        from app.theme import Theme

        matching = HealthStatus(ok=True, version="0.3.0", commit="abc123456789")
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.fetch_health", return_value=matching),
            patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
            patch("app.cli.builds_match", return_value=True),
            patch("app.server_agent.is_agent_installed", return_value=False),
            patch("app.server_agent.install_agent", return_value=0) as install,
            patch(
                "app.server_agent.launchd_pid_dir",
                return_value=Path("/tmp/bunnify-run-launchd"),
            ),
        ):
            url, port = _ensure_local_server_for_setup(
                port=8123,
                pid_dir=Path("/tmp/bunnify-run"),
                bookmarks=None,
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
            )
        self.assertEqual((url, port), ("http://127.0.0.1:8123", 8123))
        install.assert_called_once()
        self.assertEqual(install.call_args.kwargs["port"], 8123)
        # No mismatch was confirmed, so an existing pin is left to install_agent.
        self.assertIsNone(install.call_args.kwargs["program"])

    def test_ensure_local_server_for_setup_installs_when_port_free(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _ensure_local_server_for_setup
        from app.client import HealthStatus
        from app.theme import Theme

        unhealthy = HealthStatus(ok=False, version=None, commit=None)
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.fetch_health", return_value=unhealthy),
            patch("app.server_agent.install_agent", return_value=0) as install,
            patch(
                "app.server_agent.launchd_pid_dir",
                return_value=Path("/tmp/bunnify-run-launchd"),
            ),
        ):
            url, port = _ensure_local_server_for_setup(
                port=8123,
                pid_dir=Path("/tmp/bunnify-run"),
                bookmarks=Path("/tmp/bookmarks.json"),
                print_fn=lambda _m: None,
                theme=Theme(enabled=False),
            )
        self.assertEqual((url, port), ("http://127.0.0.1:8123", 8123))
        install.assert_called_once()
        self.assertEqual(install.call_args.kwargs["port"], 8123)
        self.assertEqual(
            install.call_args.kwargs["pid_dir"],
            Path("/tmp/bunnify-run-launchd"),
        )
        self.assertEqual(install.call_args.kwargs["timeout_s"], 60)

    def test_ensure_local_server_for_setup_offers_restart_on_mismatch(self) -> None:
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import _ensure_local_server_for_setup
        from app.client import HealthStatus
        from app.theme import Theme

        old = HealthStatus(ok=True, version="0.2.0", commit="oldoldoldold")
        messages: list[str] = []
        with (
            patch("app.cli.sys.platform", "darwin"),
            patch("app.cli.fetch_health", return_value=old),
            patch("app.cli.get_build_info", return_value=("0.3.0", "abc123456789")),
            patch("app.cli.builds_match", return_value=False),
            patch("app.cli.cli_is_newer_than", return_value=True),
            patch("app.server_agent.is_agent_installed", return_value=True),
            patch("app.server_agent.bootout_loaded_agent") as bootout,
            patch("app.cli.stop_local_server") as stop,
            patch("app.server_agent.install_agent", return_value=0) as install,
            patch(
                "app.server_agent.launchd_pid_dir",
                return_value=Path("/tmp/bunnify-run-launchd"),
            ),
        ):
            url, port = _ensure_local_server_for_setup(
                port=8123,
                pid_dir=Path("/tmp/bunnify-run"),
                bookmarks=None,
                print_fn=messages.append,
                prompt_fn=lambda _m: "y",
                theme=Theme(enabled=False),
            )
        self.assertEqual((url, port), ("http://127.0.0.1:8123", 8123))
        bootout.assert_called_once()
        stop.assert_called_once()
        install.assert_called_once()
        self.assertEqual(install.call_args.kwargs["port"], 8123)
        # A confirmed restart follows this CLI's install, not a pinned program.
        self.assertIsNotNone(install.call_args.kwargs["program"])
        self.assertTrue(any("older than this CLI" in line for line in messages))

    def test_upgrade_errors_when_pipx_missing(self) -> None:
        from unittest.mock import patch

        from app.cli import main

        with (
            patch("app.cli.is_source_checkout", return_value=False),
            patch("app.cli.shutil.which", return_value=None),
        ):
            result = CliRunner().invoke(main, ["--upgrade"])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("pipx not found", result.output)

    def test_stop_ignores_out_of_range_port_file(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            run_dir,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / "config"
            data_home = Path(tmp) / "data"
            env_path = config_home / "bunnify" / "config.toml"
            env_path.parent.mkdir(parents=True)
            isolated = {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_DATA_HOME": str(data_home),
            }
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=env_path,
                environ=isolated,
            )
            port_file = run_dir(environ=isolated) / LOCAL_PORT_FILE_NAME
            port_file.write_text("0\n", encoding="utf-8")
            with (
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = CliRunner().invoke(
                    main,
                    ["stop", "--env-file", str(env_path)],
                    env=isolated,
                )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)

    def test_stop_prefers_runtime_port_file_over_config(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main
        from app.config import (
            LOCAL_PORT_FILE_NAME,
            ServerPreferences,
            run_dir,
            save_preferences,
        )

        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / "config"
            data_home = Path(tmp) / "data"
            env_path = config_home / "bunnify" / "config.toml"
            env_path.parent.mkdir(parents=True)
            isolated = {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_DATA_HOME": str(data_home),
            }
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=env_path,
                environ=isolated,
            )
            port_file = run_dir(environ=isolated) / LOCAL_PORT_FILE_NAME
            port_file.write_text("9000\n", encoding="utf-8")
            with (
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = CliRunner().invoke(
                    main,
                    ["stop", "--env-file", str(env_path)],
                    env=isolated,
                )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("http://127.0.0.1:9000", result.output)
        self.assertEqual(stop_server.call_args.kwargs.get("port"), 9000)

    def test_stop_prints_url_and_stops_managed_server(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from app.cli import main
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / "config"
            data_home = Path(tmp) / "data"
            env_path = config_home / "bunnify" / "config.toml"
            env_path.parent.mkdir(parents=True)
            isolated = {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_DATA_HOME": str(data_home),
            }
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=env_path,
                environ=isolated,
            )
            healthy = _healthy_status(version="0.5.0", commit="abc123456789")
            with (
                patch("app.cli.fetch_health", return_value=healthy),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                result = CliRunner().invoke(
                    main,
                    ["stop", "--env-file", str(env_path)],
                    env=isolated,
                )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("http://127.0.0.1:8123", result.output)
        self.assertIn("0.5.0 (abc123456789)", result.output)
        self.assertIn("Stopped local Bunnify", result.output)
        stop_server.assert_called_once()
        self.assertEqual(stop_server.call_args.kwargs.get("port"), 8123)

    def test_stop_boots_out_launch_agent_on_darwin(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_stop
        from app.client import ClientError
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with (
                patch("app.cli.sys.platform", "darwin"),
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch("app.server_agent.bootout_loaded_agent") as bootout,
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=Path(tmp) / "run" / "launchd",
                ),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch("app.cli.stop_local_server") as stop_server,
            ):
                run_stop(
                    env_path=path,
                    print_fn=messages.append,
                )
            bootout.assert_called_once()
            stop_server.assert_called_once()
            self.assertTrue(any("LaunchAgent" in line for line in messages))

            with (
                patch("app.cli.sys.platform", "darwin"),
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch("app.server_agent.bootout_loaded_agent"),
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=Path(tmp) / "run" / "launchd",
                ),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
                patch(
                    "app.cli.stop_local_server",
                    side_effect=RuntimeError("still busy"),
                ),
            ):
                with self.assertRaises(ClientError):
                    run_stop(env_path=path, print_fn=lambda _m: None)

    def test_stop_refuses_remote_mode(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import main
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://bunnify.example",
                    local_port=None,
                ),
                env_path=env_path,
            )
            result = CliRunner().invoke(main, ["--stop", "--env-file", str(env_path)])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("remote", result.output.lower())

    def test_status_reports_unconfigured(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            messages: list[str] = []
            code = run_status(
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                print_fn=messages.append,
            )

        self.assertEqual(code, 1)
        self.assertIn("mode: unconfigured", messages)
        self.assertTrue(any("bunnify setup" in line for line in messages))

    def test_status_reports_healthy_remote(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://bunnify.example",
                    local_port=None,
                ),
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with patch("app.cli.fetch_health", return_value=_healthy_status()):
                code = run_status(
                    env_path=env_path,
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    print_fn=messages.append,
                )

        self.assertEqual(code, 0)
        self.assertIn("mode: remote", messages)
        self.assertIn("url: https://bunnify.example", messages)
        self.assertIn("healthy: yes", messages)

    def test_status_reports_unreachable_remote(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://bunnify.example",
                    local_port=None,
                ),
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with patch("app.cli.fetch_health", return_value=_healthy_status(ok=False)):
                code = run_status(
                    env_path=env_path,
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    print_fn=messages.append,
                )

        self.assertEqual(code, 1)
        self.assertIn("healthy: no", messages)
        self.assertTrue(any("not reachable" in line for line in messages))

    def test_status_reports_local_server(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with (
                patch("app.cli.sys.platform", "linux"),
                patch("app.cli.fetch_health", return_value=_healthy_status()),
            ):
                code = run_status(
                    env_path=env_path,
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    print_fn=messages.append,
                )

        self.assertEqual(code, 0)
        self.assertIn("mode: local", messages)
        self.assertIn("url: http://127.0.0.1:8123", messages)
        self.assertIn("healthy: yes", messages)

    def test_status_delegates_to_launch_agent_on_darwin(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=8123,
                ),
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with (
                patch("app.cli.sys.platform", "darwin"),
                patch("app.server_agent.is_agent_installed", return_value=True),
                patch(
                    "app.server_agent.launchd_pid_dir",
                    return_value=Path(tmp) / "run" / "launchd",
                ),
                patch("app.server_agent.status_agent", return_value=1) as status_agent,
            ):
                code = run_status(
                    env_path=env_path,
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    print_fn=messages.append,
                )

        # The delegate's return code must be forwarded verbatim (not a fixed
        # 0/1), and its print_fn/print_err must route through run_status's
        # own log/warn wrapper rather than being silently dropped.
        self.assertEqual(code, 1)
        status_agent.assert_called_once()
        _, kwargs = status_agent.call_args
        self.assertEqual(kwargs["print_fn"], messages.append)
        kwargs["print_err"]("boom")
        self.assertIn("boom", messages)

    def test_status_reports_no_local_server_recorded(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import run_status
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url="http://127.0.0.1:8123",
                    local_port=None,
                ),
                env_path=env_path,
                environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
            )
            messages: list[str] = []
            with patch("app.cli.sys.platform", "linux"):
                code = run_status(
                    env_path=env_path,
                    environ={"XDG_CONFIG_HOME": tmp, "XDG_DATA_HOME": tmp},
                    print_fn=messages.append,
                )

        self.assertEqual(code, 1)
        self.assertIn("url: none", messages)
        self.assertTrue(any("bunnify setup" in line for line in messages))

    def test_status_shortcut_and_flag_invoke_run_status(self) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import main
        from app.config import ServerPreferences, save_preferences

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "config.toml"
            save_preferences(
                ServerPreferences(
                    mode="remote",
                    base_url="https://bunnify.example",
                    local_port=None,
                ),
                env_path=env_path,
            )
            with patch("app.cli.fetch_health", return_value=_healthy_status()):
                for args in (
                    ["status", "--env-file", str(env_path)],
                    ["--status", "--env-file", str(env_path)],
                ):
                    result = CliRunner().invoke(main, args)
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertIn("mode: remote", result.output)

    def test_status_reports_the_default_browser_when_the_links_app_is_installed(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import _log_default_browser_status
        from app.default_browser_guard import Handlers
        from app.url_handler_app import BUNDLE_ID

        edge = Handlers(http=None, https="com.microsoft.edgemac")
        ours = Handlers(http=BUNDLE_ID, https=BUNDLE_ID)
        cases = (
            (ours, None, "default_browser: Bunnify Links (http and https)", "on"),
            (
                edge,
                None,
                "default_browser: not Bunnify Links "
                "(http -> the system default, https -> Edge)",
                "on",
            ),
            (ours, "default_browser_check = false\n", None, "off"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for handlers, config, first, watching in cases:
                env_path = Path(tmp) / "config.toml"
                env_path.unlink(missing_ok=True)
                if config is not None:
                    env_path.write_text(config)
                lines: list[str] = []
                with (
                    patch("app.cli.sys.platform", "darwin"),
                    patch(
                        "app.url_handler_app.handler_status",
                        return_value=MagicMock(installed=True, route_env=None),
                    ),
                    patch(
                        "app.default_browser_guard.read_handlers",
                        return_value=handlers,
                    ),
                ):
                    _log_default_browser_status(
                        print_fn=lines.append, env_path=env_path
                    )
                self.assertEqual(len(lines), 2)
                if first is not None:
                    self.assertEqual(lines[0], first)
                self.assertEqual(lines[1], f"default_browser_check: {watching}")

    def test_status_reads_the_check_setting_with_the_links_apps_environment(
        self,
    ) -> None:
        import tempfile
        from pathlib import Path

        from app.cli import _log_default_browser_status
        from app.default_browser_guard import Handlers
        from app.url_handler_app import BUNDLE_ID

        ours = Handlers(http=BUNDLE_ID, https=BUNDLE_ID)
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bunnify" / "config.toml"
            config.parent.mkdir()
            config.write_text("[hosts.box]\ndefault_browser_check = false\n")
            # An --env-file that says the opposite must not win over the app's.
            env_path = Path(tmp) / "other.toml"
            env_path.write_text("default_browser_check = true\n")
            for host, watching in (("box", "off"), ("other", "on")):
                lines: list[str] = []
                recorded = {"BUNNIFY_HOST": host, "XDG_CONFIG_HOME": tmp}
                with (
                    patch("app.cli.sys.platform", "darwin"),
                    patch(
                        "app.url_handler_app.handler_status",
                        return_value=MagicMock(installed=True, route_env=recorded),
                    ),
                    patch(
                        "app.default_browser_guard.read_handlers",
                        return_value=ours,
                    ),
                ):
                    _log_default_browser_status(
                        print_fn=lines.append, env_path=env_path
                    )
                self.assertEqual(lines[1], f"default_browser_check: {watching}", host)

    def test_status_says_nothing_without_the_links_app_or_off_macos(self) -> None:
        from app.cli import _log_default_browser_status

        lines: list[str] = []
        with patch("app.cli.sys.platform", "darwin"):
            _log_default_browser_status(print_fn=lines.append)
        with (
            patch("app.cli.sys.platform", "linux"),
            patch(
                "app.url_handler_app.handler_status",
                return_value=MagicMock(installed=True),
            ),
        ):
            _log_default_browser_status(print_fn=lines.append)
        self.assertEqual(lines, [])

    def test_base_url_prepends_http_scheme(self) -> None:
        from app.config import resolve_base_url

        self.assertEqual(
            resolve_base_url(cli_value="localhost:8000", persist=False),
            "http://localhost:8000",
        )
        with self.assertRaises(ValueError):
            resolve_base_url(cli_value="ftp://example.com", persist=False)

    def test_theme_respects_never(self) -> None:
        from app.theme import Theme, stdout_color_enabled

        self.assertFalse(stdout_color_enabled("never"))
        theme = Theme(enabled=False)
        self.assertEqual(theme.ok("opened"), "opened")

    def test_normalize_edit_mode(self) -> None:
        from app.interactive import normalize_edit_mode_choice

        self.assertEqual(normalize_edit_mode_choice(None), "vim")
        self.assertEqual(normalize_edit_mode_choice("emacs"), "emacs")
        self.assertEqual(normalize_edit_mode_choice("E"), "emacs")
        self.assertEqual(normalize_edit_mode_choice("vi"), "vim")
        self.assertEqual(normalize_edit_mode_choice("weird"), "vim")

    def test_completer_styles_meta_vs_keys(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        theme = Theme(enabled=True)
        completer = ShortcutCompleter(["gh", "pr"], theme=theme)
        completions = list(
            completer.get_completions(Document("g"), complete_event=None)  # type: ignore[arg-type]
        )
        texts = [c.text for c in completions]
        self.assertIn("gh", texts)
        help_c = next((c for c in completions if c.text == "help"), None)
        # "help" does not start with "g"; meta still listed only on matching prefix.
        self.assertIsNone(help_c)
        # Broaden to empty prefix for meta + key style check.
        all_completions = list(
            completer.get_completions(Document(""), complete_event=None)  # type: ignore[arg-type]
        )
        help_c = next(c for c in all_completions if c.text == "help")
        gh_c = next(c for c in all_completions if c.text == "gh")
        self.assertIn("yellow", help_c.style)
        self.assertIn("cyan", gh_c.style)

    def test_completer_meta_includes_args_and_description(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme
        from app.usage import format_completion_meta

        self.assertEqual(
            format_completion_meta(
                params=("repo",),
                description="Open org pull requests",
            ),
            "<repo> — Open org pull requests",
        )
        self.assertEqual(
            format_completion_meta(description="Just help"),
            "Just help",
        )

        entry = KeyEntry(
            key="prh",
            description="Open org pull requests",
            url="https://github.com/the-hcma/#{repo}/pulls",
            params=("repo",),
        )
        completer = ShortcutCompleter(
            ["prh"],
            theme=Theme(enabled=False),
            entries=[entry],
        )
        metas = [
            c.display_meta_text
            for c in completer.get_completions(Document("pr"), complete_event=None)  # type: ignore[arg-type]
        ]
        self.assertEqual(metas, ["<repo> — Open org pull requests"])

    def test_fuzzy_completer_excludes_meta_blurbs(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import FirstTokenFuzzyCompleter, ShortcutCompleter
        from app.theme import Theme

        completer = FirstTokenFuzzyCompleter(
            ShortcutCompleter(
                ["gh"],
                theme=Theme(enabled=False),
                entries=[KeyEntry(key="gh", description="GitHub")],
            )
        )
        completions = list(
            completer.get_completions(Document("vim"), complete_event=None)  # type: ignore[arg-type]
        )
        self.assertNotIn("edit-mode", [completion.text for completion in completions])

    def test_fuzzy_completer_matches_description_shows_keys(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import FirstTokenFuzzyCompleter, ShortcutCompleter
        from app.theme import Theme

        entries = [
            KeyEntry(
                key="gtre",
                description="Google Translate - English to Portuguese",
                url="https://translate.google.com/?sl=en&tl=pt&text=#{phrase}",
                params=("phrase",),
            ),
            KeyEntry(
                key="gtrp",
                description="Google Translate - Portuguese to English",
                url="https://translate.google.com/?sl=pt&tl=en&text=#{phrase}",
                params=("phrase",),
            ),
            KeyEntry(
                key="gh",
                description="GitHub",
                url="https://github.com",
            ),
        ]
        completer = FirstTokenFuzzyCompleter(
            ShortcutCompleter(
                [entry.key for entry in entries],
                theme=Theme(enabled=False),
                include_meta=False,
                entries=entries,
            )
        )
        completions = list(
            completer.get_completions(Document("translate"), complete_event=None)  # type: ignore[arg-type]
        )
        texts = sorted(c.text for c in completions)
        self.assertEqual(texts, ["gtre", "gtrp"])
        # Alternatives must be command keys only (never description text).
        self.assertTrue(all(c.text in {"gtre", "gtrp"} for c in completions))

        for needle in ("Translate", "TRANSLATE", "TrAnSlAtE"):
            cased = list(
                completer.get_completions(Document(needle), complete_event=None)  # type: ignore[arg-type]
            )
            self.assertEqual(
                sorted(c.text for c in cased),
                ["gtre", "gtrp"],
                msg=f"expected case-insensitive match for {needle!r}",
            )

    def test_fuzzy_completer_prefers_key_matches(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import FirstTokenFuzzyCompleter, ShortcutCompleter
        from app.theme import Theme

        entries = [
            KeyEntry(
                key="tr",
                description="Something else",
                url="https://example.com/tr",
            ),
            KeyEntry(
                key="gtre",
                description="Google Translate",
                url="https://translate.google.com/",
            ),
        ]
        completer = FirstTokenFuzzyCompleter(
            ShortcutCompleter(
                [entry.key for entry in entries],
                theme=Theme(enabled=False),
                include_meta=False,
                entries=entries,
            )
        )
        completions = list(
            completer.get_completions(Document("tr"), complete_event=None)  # type: ignore[arg-type]
        )
        texts = [c.text for c in completions]
        self.assertEqual(texts[0], "tr")
        self.assertIn("gtre", texts)

    def test_fuzzy_completer_requires_contiguous_substring(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import FirstTokenFuzzyCompleter, ShortcutCompleter
        from app.theme import Theme

        entries = [
            KeyEntry(
                key="gtrp",
                description="Google Translate - Portuguese to English",
                url="https://translate.google.com/?sl=pt&tl=en&text=#{phrase}",
                params=("phrase",),
            ),
            KeyEntry(
                key="hpr",
                description=(
                    "GitHub PR for the-hcma org (Usage: hpr <repo> <pr_number>)"
                ),
                url="https://github.com/the-hcma/#{repo}/pull/#{pr_number}",
                params=("repo", "pr_number"),
            ),
        ]
        completer = FirstTokenFuzzyCompleter(
            ShortcutCompleter(
                [entry.key for entry in entries],
                theme=Theme(enabled=False),
                include_meta=False,
                entries=entries,
            )
        )
        completions = list(
            completer.get_completions(Document("portu"), complete_event=None)  # type: ignore[arg-type]
        )
        self.assertEqual([c.text for c in completions], ["gtrp"])

    def test_fuzzy_match_indices_use_original_haystack(self) -> None:
        from app.interactive import _best_fuzzy_match

        matched = _best_fuzzy_match("PORTU", "…Portuguese…")
        self.assertIsNotNone(matched)
        assert matched is not None
        match_length, start_pos = matched
        self.assertEqual(start_pos, 1)
        self.assertEqual(match_length, 5)
        self.assertEqual("…Portuguese…"[start_pos : start_pos + match_length], "Portu")

    @patch("app.cli.fetch_key_entries")
    def test_interactive_refresh_updates_keys(self, mock_fetch_entries) -> None:
        mock_fetch_entries.side_effect = [
            [KeyEntry(key="gh")],
            [KeyEntry(key="gh"), KeyEntry(key="pr")],
        ]
        responses = iter(["refresh", "quit"])
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=False,
                    input_fn=lambda _prompt: next(responses),
                )
        self.assertIn("refreshed", stdout.getvalue())
        self.assertEqual(mock_fetch_entries.call_count, 2)


class KeyUsageAndCompletionTests(TestCase):
    def test_parse_keys_payload_prefers_entries(self) -> None:
        entries = parse_keys_payload(
            {
                "keys": ["old"],
                "entries": [
                    {
                        "key": "pr",
                        "description": "Pull Request",
                        "url": "https://github.com/#{repo}/pull/#{pr_number}",
                        "params": ["repo", "pr_number"],
                    }
                ],
            }
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "pr")
        self.assertEqual(entries[0].params, ("repo", "pr_number"))

    def test_format_key_usage_lines(self) -> None:
        from app.usage import format_key_usage_lines

        lines = format_key_usage_lines(
            [
                KeyEntry(
                    key="pr",
                    description="Pull Request",
                    url="https://github.com/#{repo}/pull/#{pr_number}",
                    params=("repo", "pr_number"),
                    optional_params=frozenset({"repo"}),
                ),
                KeyEntry(key="gh", description="GitHub", url="https://github.com"),
            ]
        )
        self.assertEqual(len(lines), 2)
        self.assertIn("pr", lines[0])
        self.assertIn("[repo] <pr_number>", lines[0])
        self.assertIn("Pull Request", lines[0])
        self.assertIn("https://github.com/#{repo}/pull/#{pr_number}", lines[0])
        self.assertIn("gh", lines[1])

    @patch("app.cli.fetch_key_entries")
    def test_list_usage(self, mock_fetch_entries) -> None:
        mock_fetch_entries.return_value = [
            KeyEntry(
                key="prh",
                description="PRs",
                url="https://github.com/the-hcma/#{repo}/pulls",
                params=("repo",),
            )
        ]
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            _run(
                shortcut_args=(),
                base_url="http://127.0.0.1:8000",
                list_keys=False,
                list_usage=True,
                use_fzf=False,
                fzf_query="",
                print_url=False,
                open_browser=False,
            )
        text = stdout.getvalue()
        self.assertIn("prh", text)
        self.assertIn("repo", text)
        self.assertIn("PRs", text)

    @patch("app.cli.fetch_key_entries")
    def test_repl_keys_prints_usage(self, mock_fetch_entries) -> None:
        mock_fetch_entries.return_value = [
            KeyEntry(
                key="pr",
                description="Pull Request",
                url="https://github.com/#{repo}/pull/#{pr_number}",
                params=("repo", "pr_number"),
            )
        ]
        responses = iter(["keys", "quit"])
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            with patch("sys.stderr", new_callable=StringIO):
                _run(
                    shortcut_args=(),
                    base_url="http://127.0.0.1:8000",
                    list_keys=False,
                    use_fzf=False,
                    fzf_query="",
                    print_url=False,
                    open_browser=False,
                    input_fn=lambda _prompt: next(responses),
                )
        text = stdout.getvalue()
        self.assertIn("pr", text)
        self.assertIn("<repo> <pr_number>", text)
        self.assertIn("1 keys", text)

    def test_completion_token_state(self) -> None:
        from app.interactive import completion_token_state

        self.assertEqual(
            completion_token_state("pr "),
            ("pr", [], "", 0),
        )
        self.assertEqual(
            completion_token_state("pr the-hcma/bun"),
            ("pr", [], "the-hcma/bun", 0),
        )
        self.assertEqual(
            completion_token_state("pr the-hcma/bunnify "),
            ("pr", ["the-hcma/bunnify"], "", 1),
        )
        self.assertEqual(
            completion_token_state("pr the-hcma/bunnify 24"),
            ("pr", ["the-hcma/bunnify"], "24", 1),
        )

    def test_infer_fixed_github_org(self) -> None:
        from app.github_complete import infer_fixed_github_org

        self.assertEqual(
            infer_fixed_github_org("https://github.com/the-hcma/#{repo}/pulls"),
            "the-hcma",
        )
        self.assertIsNone(
            infer_fixed_github_org("https://github.com/#{repo}/pull/#{pr_number}")
        )

    def test_param_completer_repos_and_prs(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="pr",
            description="Pull Request",
            url="https://github.com/#{repo}/pull/#{pr_number}",
            params=("repo", "pr_number"),
        )

        def fake_suggest(*, param_name, url_template, filled_args, prefix):
            del url_template
            if param_name == "repo":
                return [
                    name
                    for name in ("the-hcma/bunnify", "the-hcma/other")
                    if name.startswith(prefix)
                ]
            if param_name == "pr_number":
                self.assertEqual(filled_args, ["the-hcma/bunnify"])
                return [num for num in ("242", "245") if num.startswith(prefix)]
            return []

        completer = ShortcutCompleter(
            ["pr"],
            theme=Theme(enabled=False),
            entries=[entry],
            param_suggest_fn=fake_suggest,
        )
        repos = [
            c.text
            for c in completer.get_completions(
                Document("pr the-hcma/bun"), complete_event=None
            )  # type: ignore[arg-type]
        ]
        self.assertEqual(repos, ["the-hcma/bunnify"])
        prs = [
            c.text
            for c in completer.get_completions(
                Document("pr the-hcma/bunnify 24"), complete_event=None
            )  # type: ignore[arg-type]
        ]
        self.assertEqual(prs, ["242", "245"])

    def test_param_completer_repos_and_issues(self) -> None:
        """Issue shortcuts complete repo + issue_number the same way as PRs."""
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="i",
            description="GitHub Issue",
            url="https://github.com/#{repo}/issues/#{issue_number}",
            params=("repo", "issue_number"),
        )

        def fake_suggest(*, param_name, url_template, filled_args, prefix):
            del url_template
            if param_name == "repo":
                return [
                    name
                    for name in ("the-hcma/bunnify", "the-hcma/other")
                    if name.startswith(prefix)
                ]
            if param_name == "issue_number":
                self.assertEqual(filled_args, ["the-hcma/bunnify"])
                return [num for num in ("42", "45") if num.startswith(prefix)]
            return []

        completer = ShortcutCompleter(
            ["i"],
            theme=Theme(enabled=False),
            entries=[entry],
            param_suggest_fn=fake_suggest,
        )
        repos = [
            c.text
            for c in completer.get_completions(
                Document("i the-hcma/bun"), complete_event=None
            )  # type: ignore[arg-type]
        ]
        self.assertEqual(repos, ["the-hcma/bunnify"])
        issues = [
            c.text
            for c in completer.get_completions(
                Document("i the-hcma/bunnify 4"), complete_event=None
            )  # type: ignore[arg-type]
        ]
        self.assertEqual(issues, ["42", "45"])

    def test_exact_key_tab_completes_first_param_for_issues_list(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="ih",
            description="Issues",
            url="https://github.com/the-hcma/#{repo}/issues",
            params=("repo",),
        )

        def fake_suggest(*, param_name, url_template, filled_args, prefix):
            del url_template, filled_args
            self.assertEqual(param_name, "repo")
            self.assertEqual(prefix, "")
            return ["bunnify", "fpdf"]

        completer = ShortcutCompleter(
            ["ih", "ihh"],
            theme=Theme(enabled=False),
            entries=[
                entry,
                KeyEntry(
                    key="ihh",
                    description="other",
                    url="https://github.com/x/#{repo}/issues",
                    params=("repo",),
                ),
            ],
            param_suggest_fn=fake_suggest,
        )
        texts = [
            c.text
            for c in completer.get_completions(Document("ih"), complete_event=None)  # type: ignore[arg-type]
        ]
        self.assertIn("ih bunnify", texts)
        self.assertIn("ih fpdf", texts)
        self.assertIn("ihh", texts)

    def test_exact_key_tab_completes_first_param(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="prh",
            description="PRs",
            url="https://github.com/the-hcma/#{repo}/pulls",
            params=("repo",),
        )

        def fake_suggest(*, param_name, url_template, filled_args, prefix):
            del url_template, filled_args
            self.assertEqual(param_name, "repo")
            self.assertEqual(prefix, "")
            return ["bunnify", "fpdf"]

        completer = ShortcutCompleter(
            ["prh", "prhh"],
            theme=Theme(enabled=False),
            entries=[
                entry,
                KeyEntry(
                    key="prhh",
                    description="other",
                    url="https://github.com/x/#{repo}/pulls",
                    params=("repo",),
                ),
            ],
            param_suggest_fn=fake_suggest,
            suggestions_fn=lambda _q: ["should-not-appear"],
        )
        texts = [
            c.text
            for c in completer.get_completions(Document("prh"), complete_event=None)  # type: ignore[arg-type]
        ]
        self.assertIn("prh bunnify", texts)
        self.assertIn("prh fpdf", texts)
        self.assertIn("prhh", texts)
        self.assertNotIn("should-not-appear", texts)

    def test_param_slot_does_not_fallback_to_key_suggestions(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="prh",
            description="PRs",
            url="https://github.com/the-hcma/#{repo}/pulls",
            params=("repo",),
        )
        completer = ShortcutCompleter(
            ["prh", "gh"],
            theme=Theme(enabled=False),
            entries=[entry, KeyEntry(key="gh")],
            param_suggest_fn=lambda **_kwargs: [],
            suggestions_fn=lambda _q: ["gh", "prh"],
        )
        texts = [
            c.text
            for c in completer.get_completions(Document("prh "), complete_event=None)  # type: ignore[arg-type]
        ]
        self.assertEqual(texts, [])

    def test_edit_mode_subarg_completion(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        completer = ShortcutCompleter(
            ["gh"],
            theme=Theme(enabled=False),
            entries=[KeyEntry(key="gh")],
        )
        texts = [
            c.text
            for c in completer.get_completions(
                Document("edit-mode e"), complete_event=None
            )  # type: ignore[arg-type]
        ]
        self.assertEqual(texts, ["emacs"])

    def test_suggestions_fallback_outside_param_slot(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        completer = ShortcutCompleter(
            ["gh"],
            theme=Theme(enabled=False),
            entries=[KeyEntry(key="gh")],
            suggestions_fn=lambda _q: ["foobar"],
        )
        texts = [
            c.text
            for c in completer.get_completions(Document("ggg foo"), complete_event=None)  # type: ignore[arg-type]
        ]
        self.assertEqual(texts, ["foobar"])

    def test_param_suggest_exceptions_are_logged(self) -> None:
        from prompt_toolkit.document import Document

        from app.interactive import ShortcutCompleter
        from app.theme import Theme

        entry = KeyEntry(
            key="prh",
            url="https://github.com/the-hcma/#{repo}/pulls",
            params=("repo",),
        )

        def boom(**_kwargs):
            raise OSError("network down")

        completer = ShortcutCompleter(
            ["prh"],
            theme=Theme(enabled=False),
            entries=[entry],
            param_suggest_fn=boom,
        )
        with self.assertLogs("app.interactive", level="DEBUG") as captured:
            texts = [
                c.text
                for c in completer.get_completions(
                    Document("prh "), complete_event=None
                )  # type: ignore[arg-type]
            ]
        self.assertEqual(texts, [])
        self.assertTrue(
            any("param suggestion failed" in line for line in captured.output)
        )

    def test_list_github_repos_uses_rest_api(self) -> None:
        from app.github_complete import clear_github_completion_cache, list_github_repos

        clear_github_completion_cache()
        seen: list[str] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"name":"bunnify"},{"name":"fpdf"}]'

        def opener(request, timeout=0):  # noqa: ARG001
            seen.append(request.full_url)
            return FakeResponse()

        names = list_github_repos(
            org="the-hcma",
            prefix="bun",
            token="test-token",
            opener=opener,
        )
        self.assertEqual(names, ["bunnify"])
        self.assertTrue(any("/orgs/the-hcma/repos" in url for url in seen))

    def test_list_github_repos_falls_back_to_user_repos(self) -> None:
        import urllib.error

        from app.github_complete import clear_github_completion_cache, list_github_repos

        clear_github_completion_cache()
        seen: list[str] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"name":"bunnify"}]'

        def opener(request, timeout=0):  # noqa: ARG001
            seen.append(request.full_url)
            if "/orgs/thehcma/repos" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url,
                    404,
                    "Not Found",
                    hdrs=None,
                    fp=None,
                )
            return FakeResponse()

        names = list_github_repos(
            org="thehcma",
            prefix="bun",
            token="test-token",
            opener=opener,
        )
        self.assertEqual(names, ["bunnify"])
        self.assertTrue(any("/orgs/thehcma/repos" in url for url in seen))
        self.assertTrue(any("/users/thehcma/repos" in url for url in seen))

    def test_filter_completion_names_substring_and_rank(self) -> None:
        from app.github_complete import filter_completion_names

        names = [
            "other",
            "domesti-bot",
            "the-hcma/domesti-bot",
            "domesday",
            "my-domesti-tools",
            "bunnify",
        ]
        matched = filter_completion_names(names, "domes")
        self.assertEqual(
            matched,
            ["domesti-bot", "domesday", "the-hcma/domesti-bot", "my-domesti-tools"],
        )
        # Prefix on the full name beats segment / substring hits.
        self.assertEqual(
            filter_completion_names(
                ["zzz-domesti", "domesti-bot", "x/domesti-bot"],
                "domesti",
            ),
            ["domesti-bot", "zzz-domesti", "x/domesti-bot"],
        )

    def test_suggest_pr_numbers_for_fixed_org(self) -> None:
        from app.github_complete import (
            clear_github_completion_cache,
            suggest_param_values,
        )

        clear_github_completion_cache()
        seen: list[str] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"number":242,"title":"cli"},{"number":100,"title":"other"}]'

        def opener(request, timeout=0):  # noqa: ARG001
            seen.append(request.full_url)
            return FakeResponse()

        values = suggest_param_values(
            param_name="pr_number",
            url_template="https://github.com/the-hcma/#{repo}/pull/#{pr_number}",
            filled_args=["bunnify"],
            prefix="24",
            token="test-token",
            opener=opener,
        )
        self.assertEqual(values, ["242"])
        self.assertTrue(any("/repos/the-hcma/bunnify/pulls" in url for url in seen))

    def test_suggest_issue_numbers_for_fixed_org(self) -> None:
        from app.github_complete import (
            clear_github_completion_cache,
            suggest_param_values,
        )

        clear_github_completion_cache()
        seen: list[str] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return (
                    b'[{"number":242,"title":"bug"},'
                    b'{"number":100,"title":"pr","pull_request":{}},'
                    b'{"number":99,"title":"docs"}]'
                )

        def opener(request, timeout=0):  # noqa: ARG001
            seen.append(request.full_url)
            return FakeResponse()

        values = suggest_param_values(
            param_name="issue_number",
            url_template="https://github.com/the-hcma/#{repo}/issues/#{issue_number}",
            filled_args=["bunnify"],
            prefix="2",
            token="test-token",
            opener=opener,
        )
        self.assertEqual(values, ["242"])
        self.assertTrue(any("/repos/the-hcma/bunnify/issues" in url for url in seen))

    def test_failed_api_fetch_does_not_poison_cache(self) -> None:
        import urllib.error

        from app.github_complete import clear_github_completion_cache, list_github_repos

        clear_github_completion_cache()
        calls = {"n": 0}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"name":"bunnify"}]'

        def opener(_request, timeout=0):  # noqa: ARG001
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError("boom")
            return FakeResponse()

        self.assertEqual(
            list_github_repos(org="the-hcma", token="t", opener=opener),
            [],
        )
        names = list_github_repos(
            org="the-hcma", prefix="bun", token="t", opener=opener
        )
        self.assertEqual(names, ["bunnify"])
        self.assertEqual(calls["n"], 2)

    def test_github_auth_failures_share_one_throttled_warning(self) -> None:
        import logging
        import urllib.error

        from app.github_complete import (
            clear_github_completion_cache,
            list_github_orgs,
            list_github_repos,
        )

        clear_github_completion_cache()

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.HTTPError(
                "https://api.github.com/user",
                401,
                "Unauthorized",
                hdrs={},
                fp=None,
            )

        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            list_github_repos(org=None, token="t", opener=opener)
            list_github_orgs(token="t", opener=opener)
        auth_lines = [line for line in logged.output if "GitHub token invalid" in line]
        self.assertEqual(len(auth_lines), 1)
        self.assertFalse(any("GitHub REST GET" in line for line in logged.output))

    def test_github_forbidden_failures_share_one_throttled_warning(self) -> None:
        import logging
        import urllib.error

        from app.github_complete import (
            clear_github_completion_cache,
            list_github_orgs,
            list_github_repos,
        )

        clear_github_completion_cache()

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.HTTPError(
                "https://api.github.com/user",
                403,
                "Forbidden",
                hdrs={},
                fp=None,
            )

        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            list_github_repos(org=None, token="t", opener=opener)
            list_github_orgs(token="t", opener=opener)
        forbidden = [
            line for line in logged.output if "GitHub request forbidden" in line
        ]
        self.assertEqual(len(forbidden), 1)
        self.assertFalse(any("GitHub token invalid" in line for line in logged.output))
        self.assertFalse(any("GitHub REST GET" in line for line in logged.output))

    def test_github_doctor_report_keeps_a_malformed_token_out_of_the_diagnostic(
        self,
    ) -> None:
        from app.github_complete import github_doctor_report

        dummy = "dummy-secret\nleak"
        calls = {"n": 0}

        def opener(_request, timeout=0):  # noqa: ARG001
            calls["n"] += 1
            raise AssertionError("malformed token must not be sent")

        lines, failed = github_doctor_report(token=dummy, opener=opener)
        self.assertTrue(failed)
        self.assertEqual(calls["n"], 0)
        self.assertIn("token: malformed", lines)
        self.assertTrue(any(line.startswith("problem:") for line in lines))
        self.assertFalse(any(dummy in line or "dummy-secret" in line for line in lines))

    def test_github_doctor_report_hides_a_value_error_that_quotes_the_token(
        self,
    ) -> None:
        from app.github_complete import github_doctor_report

        dummy = "dummy-secret"

        def opener(_request, timeout=0):  # noqa: ARG001
            raise ValueError(f"Invalid header value {dummy}")

        lines, failed = github_doctor_report(token="ok", opener=opener)
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: unknown (GitHub API request failed)"])
        self.assertFalse(any(dummy in line for line in lines))

    def test_github_completion_does_not_log_a_malformed_token(self) -> None:
        import logging

        from app import github_complete
        from app.github_complete import (
            clear_github_completion_cache,
            list_github_orgs,
        )

        clear_github_completion_cache()
        github_complete._warn_throttle.clear()
        dummy = "dummy-secret\nleak"

        def opener(_request, timeout=0):  # noqa: ARG001
            raise AssertionError("malformed token must not be sent")

        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            names = list_github_orgs(token=dummy, opener=opener, force_refresh=True)
        self.assertEqual(names, [])
        self.assertTrue(any("malformed" in line for line in logged.output))
        self.assertFalse(
            any(dummy in line or "dummy-secret" in line for line in logged.output)
        )

    def test_github_completion_does_not_call_a_bad_response_a_malformed_token(
        self,
    ) -> None:
        import logging

        from app import github_complete
        from app.github_complete import (
            clear_github_completion_cache,
            list_github_orgs,
        )

        clear_github_completion_cache()
        github_complete._warn_throttle.clear()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b"\xff"

        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            names = list_github_orgs(
                token="ok", opener=lambda *_a, **_k: FakeResponse(), force_refresh=True
            )
        self.assertEqual(names, [])
        self.assertTrue(any("GitHub REST GET" in line for line in logged.output))
        self.assertFalse(any("malformed" in line for line in logged.output))

    def test_github_doctor_report_flags_an_invalid_token(self) -> None:
        import urllib.error

        from app.github_complete import github_doctor_report

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.HTTPError(
                "https://api.github.com/user",
                401,
                "Unauthorized",
                hdrs={},
                fp=None,
            )

        lines, failed = github_doctor_report(token="expired", opener=opener)
        self.assertTrue(failed)
        self.assertIn("token: invalid", lines)
        self.assertTrue(any(line.startswith("problem:") for line in lines))

    def test_github_doctor_report_treats_403_as_forbidden_not_invalid(self) -> None:
        import urllib.error

        from app.github_complete import github_doctor_report

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.HTTPError(
                "https://api.github.com/user",
                403,
                "Forbidden",
                hdrs={},
                fp=None,
            )

        lines, failed = github_doctor_report(token="scoped", opener=opener)
        self.assertTrue(failed)
        self.assertIn("token: forbidden", lines)
        self.assertTrue(any("HTTP 403" in line for line in lines))
        self.assertFalse(any("gh auth login" in line for line in lines))

    def test_github_doctor_report_hints_when_the_token_is_missing(self) -> None:
        from app.github_complete import github_doctor_report

        lines, failed = github_doctor_report(token="", opener=lambda *_a, **_k: None)
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: missing (Tab completion needs gh auth login)"])

    def test_github_doctor_report_keeps_other_http_errors_unknown(self) -> None:
        import urllib.error

        from app.github_complete import github_doctor_report

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.HTTPError(
                "https://api.github.com/user",
                500,
                "Server Error",
                hdrs={},
                fp=None,
            )

        lines, failed = github_doctor_report(token="ok", opener=opener)
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: unknown (GitHub API HTTP 500)"])

    def test_github_doctor_report_keeps_http_protocol_errors_unknown(self) -> None:
        import http.client

        from app.github_complete import github_doctor_report

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"")

        lines, failed = github_doctor_report(
            token="ok", opener=lambda *_a, **_k: FakeResponse()
        )
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: unknown (GitHub API request failed)"])

    def test_github_doctor_report_keeps_network_errors_unknown(self) -> None:
        import urllib.error

        from app.github_complete import github_doctor_report

        def opener(_request, timeout=0):  # noqa: ARG001
            raise urllib.error.URLError("offline")

        lines, failed = github_doctor_report(token="ok", opener=opener)
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: unknown (GitHub API request failed)"])

    def test_github_doctor_report_flags_org_forbidden_after_user_ok(self) -> None:
        import urllib.error

        from app.github_complete import github_doctor_report

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b"{}"

        def opener(request, timeout=0):  # noqa: ARG001
            if request.full_url.endswith("/user/orgs"):
                raise urllib.error.HTTPError(
                    request.full_url,
                    403,
                    "Forbidden",
                    hdrs={},
                    fp=None,
                )
            return FakeResponse()

        lines, failed = github_doctor_report(token="ok", opener=opener)
        self.assertTrue(failed)
        self.assertIn("token: forbidden", lines)

    def test_github_doctor_report_is_quiet_when_the_token_is_missing(self) -> None:
        import logging
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            github_doctor_report,
        )

        clear_github_completion_cache()

        def gh_runner(*, args, **_kwargs):
            return subprocess.CompletedProcess(
                args=list(args), returncode=1, stdout="", stderr="logged out"
            )

        with patch.dict(
            "os.environ", {"GITHUB_TOKEN": "", "GH_TOKEN": ""}, clear=False
        ):
            with patch("app.github_complete.github_token_from_gh", return_value=None):
                with self.assertNoLogs("app.github_complete", level=logging.WARNING):
                    lines, failed = github_doctor_report(
                        runner=gh_runner, opener=lambda *_a, **_k: None
                    )
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: missing (Tab completion needs gh auth login)"])
        clear_github_completion_cache()

    def test_github_doctor_report_flags_a_shell_token_the_overlay_cannot_see(
        self,
    ) -> None:
        import subprocess

        from app import github_complete
        from app.github_complete import (
            clear_github_completion_cache,
            github_doctor_report,
        )

        clear_github_completion_cache()
        seen_env: dict[str, str] | None = None

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b"{}"

        def gh_runner(*, args, env=None, **_kwargs):
            nonlocal seen_env
            seen_env = {} if env is None else dict(env)
            return subprocess.CompletedProcess(
                args=list(args), returncode=1, stdout="", stderr="logged out"
            )

        with (
            patch.object(github_complete.sys, "platform", "darwin"),
            patch.dict(
                "os.environ",
                {
                    "GH_CONFIG_DIR": "/tmp/shell-gh",
                    "GITHUB_TOKEN": "shell-token",
                    "GH_TOKEN": "",
                    "PATH": "/custom/bin:/usr/bin",
                },
                clear=False,
            ),
        ):
            lines, failed = github_doctor_report(
                overlay_credentials=True,
                runner=gh_runner,
                opener=lambda *_a, **_k: FakeResponse(),
            )
        self.assertTrue(failed)
        self.assertIn("shell token: ok", lines)
        self.assertTrue(any("does not inherit" in line for line in lines))
        self.assertIsNotNone(seen_env)
        assert seen_env is not None
        self.assertNotIn("GH_CONFIG_DIR", seen_env)
        self.assertNotIn("GITHUB_TOKEN", seen_env)
        self.assertNotIn("GH_TOKEN", seen_env)
        from pathlib import Path

        from app.spotty_bunny_agent import launchd_path_for_home

        self.assertEqual(seen_env.get("PATH"), launchd_path_for_home(Path.home()))
        clear_github_completion_cache()

    def test_github_doctor_report_checks_the_shell_gh_login_in_overlay_mode(
        self,
    ) -> None:
        import subprocess

        from app import github_complete
        from app.github_complete import (
            clear_github_completion_cache,
            github_doctor_report,
        )

        clear_github_completion_cache()

        class FakeResponse:
            def __init__(self, status: int) -> None:
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b"{}"

        def gh_runner(*, args, env=None, **_kwargs):
            token = "overlay-token" if env is not None else "shell-token"
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout=f"{token}\n", stderr=""
            )

        import urllib.error

        def opener(request, **_kwargs):
            header = request.get_header("Authorization")
            if header == "Bearer shell-token":
                raise urllib.error.HTTPError(
                    request.full_url, 401, "Unauthorized", hdrs={}, fp=None
                )
            return FakeResponse(200)

        with (
            patch.object(github_complete.sys, "platform", "darwin"),
            patch.dict(
                "os.environ",
                {"GITHUB_TOKEN": "", "GH_TOKEN": "", "PATH": "/usr/bin"},
                clear=False,
            ),
        ):
            lines, failed = github_doctor_report(
                overlay_credentials=True,
                runner=gh_runner,
                opener=opener,
            )
        self.assertTrue(failed)
        self.assertTrue(any(line.startswith("shell token:") for line in lines))
        self.assertIn("overlay token: ok", lines)
        clear_github_completion_cache()

    def test_github_doctor_report_accepts_a_shell_token_without_the_overlay(
        self,
    ) -> None:
        from app import github_complete
        from app.github_complete import (
            clear_github_completion_cache,
            github_doctor_report,
        )

        clear_github_completion_cache()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b"{}"

        with (
            patch.object(github_complete.sys, "platform", "darwin"),
            patch.dict(
                "os.environ",
                {"GITHUB_TOKEN": "shell-token", "GH_TOKEN": ""},
                clear=False,
            ),
            patch(
                "app.github_complete.github_token_from_gh",
                side_effect=AssertionError("overlay gh lookup should not run"),
            ),
        ):
            lines, failed = github_doctor_report(
                overlay_credentials=False,
                opener=lambda *_a, **_k: FakeResponse(),
            )
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: ok"])
        clear_github_completion_cache()

    def test_invalid_github_token_clears_the_cached_gh_token(self) -> None:
        from app import github_complete
        from app.github_complete import clear_github_completion_cache

        clear_github_completion_cache()
        github_complete._token_cache = "cached-token"
        github_complete._token_cache_expires_at = 0.0
        github_complete._warn_github_rest_failure(
            "/user", 401, RuntimeError("unauthorized"), key_prefix="github-get"
        )
        self.assertIs(github_complete._token_cache, github_complete._UNSET)
        clear_github_completion_cache()

    def test_github_doctor_report_accepts_a_working_token(self) -> None:
        from app.github_complete import github_doctor_report

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'{"login":"the-hcma"}'

        lines, failed = github_doctor_report(
            token="ok", opener=lambda *_a, **_k: FakeResponse()
        )
        self.assertFalse(failed)
        self.assertEqual(lines, ["token: ok"])

    def test_resolve_gh_executable_falls_back_to_bare_name(self) -> None:
        import os
        from pathlib import Path

        from app.github_complete import resolve_gh_executable

        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            with patch("app.github_complete.shutil.which", return_value=None):
                with patch.object(Path, "is_file", return_value=False):
                    self.assertEqual(resolve_gh_executable(), "gh")

    def test_resolve_gh_executable_keeps_an_explicit_path(self) -> None:
        from pathlib import Path

        from app.github_complete import resolve_gh_executable

        with (
            patch("app.github_complete.shutil.which", return_value=None) as which,
            patch.object(Path, "is_file", return_value=True),
        ):
            self.assertEqual(resolve_gh_executable(path="/launchd/bin"), "gh")
        which.assert_called_once_with("gh", path="/launchd/bin")

    def test_resolve_gh_executable_finds_local_bin_off_path(self) -> None:
        import os
        import stat
        import tempfile
        from pathlib import Path

        from app.github_complete import resolve_gh_executable

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            local_gh = home / ".local" / "bin" / "gh"
            local_gh.parent.mkdir(parents=True)
            local_gh.write_text("#!/bin/sh\n", encoding="utf-8")
            local_gh.chmod(local_gh.stat().st_mode | stat.S_IXUSR)
            with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
                with patch("app.github_complete.shutil.which", return_value=None):
                    with patch("app.github_complete.Path.home", return_value=home):
                        with patch.object(
                            Path,
                            "is_file",
                            lambda self: os.fspath(self) == os.fspath(local_gh),
                        ):
                            with patch(
                                "app.github_complete.os.access", return_value=True
                            ):
                                resolved = resolve_gh_executable()
            self.assertEqual(resolved, str(local_gh))

    def test_resolve_github_token_prefers_env_over_gh(self) -> None:
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            resolve_github_token,
        )

        clear_github_completion_cache()

        def boom_runner(**_kwargs):
            raise AssertionError("gh should not be called when env token is set")

        token = resolve_github_token(
            environ={"GITHUB_TOKEN": "env-token", "PATH": "/usr/bin"},
            runner=boom_runner,
        )
        self.assertEqual(token, "env-token")

        clear_github_completion_cache()

        def gh_runner(*, args, **_kwargs):
            from app.github_complete import resolve_gh_executable

            self.assertEqual(args[0], resolve_gh_executable())
            self.assertEqual(list(args[1:3]), ["auth", "token"])
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="gh-token\n", stderr=""
            )

        token = resolve_github_token(
            environ={"PATH": "/usr/bin"},
            runner=gh_runner,
        )
        self.assertEqual(token, "gh-token")

    def test_resolve_github_token_retries_after_negative_ttl(self) -> None:
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            resolve_github_token,
        )

        clear_github_completion_cache()
        calls = {"n": 0}
        clock = {"t": 100.0}

        def gh_runner(*, args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return subprocess.CompletedProcess(
                    args=list(args), returncode=1, stdout="", stderr="not logged in"
                )
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="fresh-token\n", stderr=""
            )

        first = resolve_github_token(
            environ={"PATH": "/usr/bin"},
            runner=gh_runner,
            monotonic=lambda: clock["t"],
            negative_ttl_seconds=30.0,
        )
        self.assertIsNone(first)
        self.assertEqual(calls["n"], 1)

        cached = resolve_github_token(
            environ={"PATH": "/usr/bin"},
            runner=gh_runner,
            monotonic=lambda: clock["t"] + 10.0,
            negative_ttl_seconds=30.0,
        )
        self.assertIsNone(cached)
        self.assertEqual(calls["n"], 1)

        clock["t"] += 31.0
        second = resolve_github_token(
            environ={"PATH": "/usr/bin"},
            runner=gh_runner,
            monotonic=lambda: clock["t"],
            negative_ttl_seconds=30.0,
        )
        self.assertEqual(second, "fresh-token")
        self.assertEqual(calls["n"], 2)
        clear_github_completion_cache()

    def test_resolve_github_token_logs_warning_on_miss(self) -> None:
        import logging
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            resolve_github_token,
        )

        clear_github_completion_cache()

        def gh_runner(*, args, **_kwargs):
            return subprocess.CompletedProcess(
                args=list(args), returncode=1, stdout="", stderr=""
            )

        with self.assertLogs("app.github_complete", level=logging.WARNING) as logged:
            token = resolve_github_token(
                environ={"PATH": "/usr/bin"},
                runner=gh_runner,
            )
        self.assertIsNone(token)
        joined = "\n".join(logged.output)
        self.assertIn("no token", joined.lower())
        self.assertIn("gh auth login", joined)
        clear_github_completion_cache()

    def test_entries_need_github_completion_detects_specs_and_heuristics(
        self,
    ) -> None:
        from types import SimpleNamespace

        from app.completion_spec import ParamCompleteSpec
        from app.github_complete import (
            entries_need_github_completion,
            param_needs_github_auth,
        )

        self.assertFalse(entries_need_github_completion([]))
        self.assertFalse(
            entries_need_github_completion(
                [SimpleNamespace(params=("query",), complete={})]
            )
        )
        # Param-name heuristics alone must not drive GitHub auth UX.
        self.assertFalse(
            entries_need_github_completion(
                [SimpleNamespace(params=("number",), complete={})]
            )
        )
        self.assertFalse(param_needs_github_auth("number", {}))
        self.assertTrue(param_needs_github_auth("number", None))
        self.assertTrue(
            entries_need_github_completion(
                [
                    SimpleNamespace(
                        params=("name",),
                        complete={
                            "name": ParamCompleteSpec(kind="github_repo", org="o"),
                        },
                    )
                ]
            )
        )
        self.assertTrue(
            param_needs_github_auth(
                "name",
                {"name": ParamCompleteSpec(kind="github_repo", org="o")},
            )
        )

    def test_ensure_github_authenticated_offers_brew_install_when_admin(
        self,
    ) -> None:
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            ensure_github_authenticated,
        )

        clear_github_completion_cache()
        brew_calls: list[list[str]] = []
        prompts: list[str] = []

        def brew_runner(args, **_kwargs):
            brew_calls.append(list(args))
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="", stderr=""
            )

        def gh_runner(*, args, **_kwargs):
            if args[1:3] == ["auth", "token"]:
                if brew_calls:
                    return subprocess.CompletedProcess(
                        args=list(args),
                        returncode=0,
                        stdout="after-install-token\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    args=list(args), returncode=1, stdout="", stderr=""
                )
            if args[1:3] == ["auth", "login"]:
                return subprocess.CompletedProcess(
                    args=list(args), returncode=0, stdout="", stderr=""
                )
            raise AssertionError(args)

        def fake_which(name: str) -> str | None:
            if name == "brew":
                return "/opt/homebrew/bin/brew"
            return None

        with (
            patch("app.github_complete.gh_is_available", side_effect=[False, True]),
            patch("app.github_complete.can_offer_gh_install", return_value=True),
            patch("app.github_complete.shutil.which", side_effect=fake_which),
        ):
            token = ensure_github_authenticated(
                interactive=True,
                environ={"PATH": "/usr/bin"},
                runner=gh_runner,
                confirm_install=lambda message: prompts.append(message) or True,
                brew_runner=brew_runner,
            )
        self.assertEqual(token, "after-install-token")
        self.assertEqual(brew_calls[0][1:], ["install", "gh"])
        self.assertTrue(prompts)

    def test_ensure_github_authenticated_runs_login_when_needed(self) -> None:
        import subprocess

        from app.github_complete import (
            clear_github_completion_cache,
            ensure_github_authenticated,
        )

        clear_github_completion_cache()
        calls: list[list[str]] = []

        def runner(*, args, **_kwargs):
            calls.append(list(args))
            if args[1:3] == ["auth", "token"]:
                # First probe: logged out. After login: token available.
                if any(c[1:3] == ["auth", "login"] for c in calls):
                    return subprocess.CompletedProcess(
                        args=list(args),
                        returncode=0,
                        stdout="fresh-token\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    args=list(args), returncode=1, stdout="", stderr="not logged in"
                )
            if args[1:3] == ["auth", "login"]:
                return subprocess.CompletedProcess(
                    args=list(args), returncode=0, stdout="", stderr=""
                )
            raise AssertionError(args)

        with patch("app.github_complete.gh_is_available", return_value=True):
            token = ensure_github_authenticated(
                interactive=True,
                environ={"PATH": "/usr/bin"},
                runner=runner,
            )
        self.assertEqual(token, "fresh-token")
        self.assertTrue(any(c[1:3] == ["auth", "login"] for c in calls))

    def test_gh_install_guidance_mentions_brew(self) -> None:
        from app.github_complete import gh_install_guidance

        text = gh_install_guidance()
        self.assertIn("brew install gh", text)
        self.assertIn("gh auth login", text)

    def test_warm_github_completion_cache_lists_orgs_and_repos(self) -> None:
        from app.github_complete import (
            clear_github_completion_cache,
            warm_github_completion_cache,
        )

        clear_github_completion_cache()
        seen: list[str] = []

        class FakeResponse:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return self._body

        def opener(request, timeout=0):  # noqa: ARG001
            url = request.full_url
            seen.append(url)
            if "/user/orgs" in url:
                return FakeResponse(b'[{"login":"the-hcma"}]')
            if "/user/repos" in url:
                return FakeResponse(b'[{"full_name":"me/dotfiles"}]')
            if "/orgs/the-hcma/repos" in url:
                return FakeResponse(b'[{"name":"bunnify"},{"name":"fpdf"}]')
            raise AssertionError(url)

        warmed = warm_github_completion_cache(
            url_templates=["https://github.com/the-hcma/#{repo}/pulls"],
            token="test-token",
            opener=opener,
            persist=False,
        )
        self.assertEqual(warmed["orgs"], 1)
        self.assertGreaterEqual(warmed["repos"], 3)
        self.assertTrue(any("/user/orgs" in url for url in seen))
        self.assertTrue(any("/user/repos" in url for url in seen))
        self.assertTrue(any("/orgs/the-hcma/repos" in url for url in seen))

    def test_completion_cache_persists_under_scratch_bunnify(self) -> None:
        import tempfile
        from pathlib import Path

        from app.github_complete import (
            clear_github_completion_cache,
            default_github_completion_cache_path,
            list_github_repos,
            load_github_completion_cache,
            save_github_completion_cache,
        )

        clear_github_completion_cache()
        self.assertEqual(
            default_github_completion_cache_path(),
            Path.home() / "scratch" / "bunnify" / "github-completions.json",
        )

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"name":"bunnify"},{"name":"fpdf"}]'

        def opener(_request, timeout=0):  # noqa: ARG001
            return FakeResponse()

        names = list_github_repos(org="the-hcma", token="t", opener=opener)
        self.assertEqual(names, ["bunnify", "fpdf"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "scratch" / "bunnify"
            path = root / "github-completions.json"
            self.assertFalse(root.exists())
            saved = save_github_completion_cache(path=path)
            self.assertEqual(saved, path)
            self.assertTrue(path.is_file())

            clear_github_completion_cache()

            import urllib.error

            def empty_opener(_request, timeout=0):  # noqa: ARG001
                raise urllib.error.URLError("offline — cache should be empty")

            self.assertEqual(
                list_github_repos(org="the-hcma", token="t", opener=empty_opener),
                [],
            )

            loaded = load_github_completion_cache(path=path)
            self.assertGreaterEqual(loaded["repos"], 2)
            self.assertEqual(
                list_github_repos(org="the-hcma", prefix="bun", token="t"),
                ["bunnify"],
            )

    def test_completion_cache_does_not_persist_pr_keys(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from app.github_complete import (
            clear_github_completion_cache,
            list_open_pull_requests,
            load_github_completion_cache,
            save_github_completion_cache,
        )

        clear_github_completion_cache()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"number":42}]'

        list_open_pull_requests(
            "the-hcma/bunnify", token="t", opener=lambda *_a, **_k: FakeResponse()
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scratch" / "bunnify" / "github-completions.json"
            save_github_completion_cache(path=path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(
                all(not key.startswith("prs:") for key in payload["entries"])
            )
            clear_github_completion_cache()
            # Even a legacy file with prs: keys must not restore them.
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {"prs:the-hcma/bunnify:50": ["99"]},
                    }
                ),
                encoding="utf-8",
            )
            load_github_completion_cache(path=path)
            self.assertEqual(
                list_open_pull_requests(
                    "the-hcma/bunnify",
                    token="t",
                    opener=lambda *_a, **_k: FakeResponse(),
                ),
                ["42"],
            )

    def test_completion_cache_does_not_persist_issue_keys(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from app.github_complete import (
            clear_github_completion_cache,
            list_open_issues,
            load_github_completion_cache,
            save_github_completion_cache,
        )

        clear_github_completion_cache()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"number":7}]'

        list_open_issues(
            "the-hcma/bunnify", token="t", opener=lambda *_a, **_k: FakeResponse()
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scratch" / "bunnify" / "github-completions.json"
            save_github_completion_cache(path=path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(
                all(not key.startswith("issues:") for key in payload["entries"])
            )
            clear_github_completion_cache()
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {"issues:the-hcma/bunnify:50": ["99"]},
                    }
                ),
                encoding="utf-8",
            )
            load_github_completion_cache(path=path)
            self.assertEqual(
                list_open_issues(
                    "the-hcma/bunnify",
                    token="t",
                    opener=lambda *_a, **_k: FakeResponse(),
                ),
                ["7"],
            )

    def test_bootstrap_loads_disk_across_invocations_without_blocking(self) -> None:
        """Disk snapshot survives restart; refresh is off the start path."""
        import tempfile
        import time
        from pathlib import Path

        from app.github_complete import (
            bootstrap_github_completion_cache,
            clear_github_completion_cache,
            list_github_repos,
            save_github_completion_cache,
            wait_for_github_completion_refresh,
        )

        clear_github_completion_cache()
        wait_for_github_completion_refresh(timeout=5.0)

        class SeedResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'[{"name":"old-repo"}]'

        # Invocation 1: populate + persist (simulates a prior REPL session).
        list_github_repos(
            org="the-hcma", token="t", opener=lambda *_a, **_k: SeedResponse()
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scratch" / "bunnify" / "github-completions.json"
            save_github_completion_cache(path=path)

            # Simulate a new process: memory empty, disk still has the snapshot.
            clear_github_completion_cache()
            network_calls = {"n": 0}

            class Resp:
                def __init__(self, body: bytes) -> None:
                    self._body = body

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def read(self) -> bytes:
                    return self._body

            def opener(request, timeout=0):  # noqa: ARG001
                network_calls["n"] += 1
                # Slow refresh so the bootstrap return path cannot have waited on it.
                time.sleep(0.2)
                url = request.full_url
                if "/user/orgs" in url:
                    return Resp(b'[{"login":"the-hcma"}]')
                if "/user/repos" in url:
                    return Resp(b"[]")
                if "/orgs/the-hcma/repos" in url:
                    return Resp(b'[{"name":"bunnify"}]')
                raise AssertionError(url)

            # Invocation 2: load disk immediately; kick refresh but do not join.
            started = time.monotonic()
            boot = bootstrap_github_completion_cache(
                url_templates=["https://github.com/the-hcma/#{repo}/pulls"],
                token="t",
                opener=opener,
                persist_path=path,
                refresh=True,
                join_refresh=False,
            )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.15)
            self.assertTrue(boot["refreshing"])
            self.assertGreaterEqual(boot["repos"], 1)
            # Still the prior-session data — startup did not wait on GitHub.
            self.assertEqual(
                list_github_repos(org="the-hcma", token="t"),
                ["old-repo"],
            )

            # Background refresh eventually updates memory + disk.
            self.assertTrue(wait_for_github_completion_refresh(timeout=10.0))
            self.assertIn("bunnify", path.read_text(encoding="utf-8"))
            self.assertEqual(
                list_github_repos(org="the-hcma", token="t"),
                ["bunnify"],
            )
            self.assertGreater(network_calls["n"], 0)
            # Join before TemporaryDirectory teardown so the daemon cannot
            # recreate paths under the deleted tmp root.
            self.assertTrue(wait_for_github_completion_refresh(timeout=5.0))

    def test_desc_truncation_respects_width(self) -> None:
        from app.usage import format_key_usage_lines

        lines = format_key_usage_lines(
            [
                KeyEntry(key="a", description="A" * 40, url="u"),
                KeyEntry(key="b", description="H" * 50, url="u"),
            ]
        )
        # Cap is 40; truncated description must not exceed that width.
        self.assertIn("…", lines[1])
        # Extract the description column between padded key and URL.
        body = lines[1].strip()
        # "b" + spaces + desc(40) + spaces + "u"
        self.assertRegex(body, r"^b\s+.{40}\s+u$")


class BrowsersCommandDispatchTests(SimpleTestCase):
    def test_browsers_command_runs_without_a_server(self) -> None:
        from app.cli import main

        with patch("app.browsers.run_browsers", return_value=0) as run:
            result = CliRunner().invoke(main, ["browsers", "default"])
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(run.call_args.args[0], ["default"])

    def test_browsers_exit_code_is_propagated(self) -> None:
        from app.cli import main

        with patch("app.browsers.run_browsers", return_value=1):
            result = CliRunner().invoke(main, ["browsers"])
        self.assertEqual(result.exit_code, 1)

    def test_help_lists_the_browsers_command(self) -> None:
        from app.cli import main

        result = CliRunner().invoke(main, ["--help"])
        self.assertIn("bunnify browsers default", result.output)


class EnvFileThreadingTests(SimpleTestCase):
    def test_main_passes_the_env_file_to_the_shortcut_run(self) -> None:
        from pathlib import Path

        from app.cli import main

        with (
            patch("app.cli.ensure_ready_base_url", return_value="http://b"),
            patch("app.cli._run") as run,
        ):
            result = CliRunner().invoke(
                main, ["--env-file", "/tmp/custom.toml", "--dry-run", "x"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(run.call_args.kwargs["env_path"], Path("/tmp/custom.toml"))

    def test_repl_dispatch_passes_the_env_file_to_the_launch(self) -> None:
        from pathlib import Path

        from app.cli import _dispatch_repl_line
        from app.theme import Theme

        path = Path("/tmp/custom.toml")
        with patch("app.cli._handle_resolved") as handle:
            _dispatch_repl_line(
                "gh",
                keys=["gh"],
                base_url="http://b",
                theme=Theme(enabled=False),
                print_url=False,
                open_browser=True,
                env_path=path,
                opener=None,
                fzf_picker=lambda *a, **k: None,
                session=None,
                set_keys=None,
            )
        self.assertEqual(handle.call_args.kwargs["env_path"], path)
