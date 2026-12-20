from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path
from subprocess import CompletedProcess, run
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.test import SimpleTestCase


def _write_atomic(path: Path, body: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _executable(path: Path, body: str) -> None:
    _write_atomic(path, body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@skipUnless(
    sys.platform != "win32" and shutil.which("bash"),
    "needs POSIX bash to run the CI wrapper",
)
class AssertUvLockVersionTests(SimpleTestCase):
    """The lock assertion passes on a match and fails on drift or a missing entry."""

    def _run(self, lock_body: str) -> CompletedProcess[str]:
        script = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "ci"
            / "assert-uv-lock-version"
        )
        bash = shutil.which("bash")
        assert bash is not None
        with TemporaryDirectory() as raw:
            root = Path(raw)
            stub = root / "stub"
            stub.mkdir()
            _executable(
                stub / "uv",
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "python" && "${2:-}" == "install" ]]; then\n'
                "  exit 0\n"
                "fi\n"
                'if [[ "${1:-}" == "run" ]]; then\n'
                "  shift\n"
                '  while [[ $# -gt 0 && "$1" != "python" ]]; do shift; done\n'
                "  shift\n"
                f'  exec "{sys.executable}" "$@"\n'
                "fi\n"
                'echo "unexpected uv $*" >&2\n'
                "exit 1\n",
            )
            _write_atomic(
                root / "pyproject.toml",
                '[project]\nname = "bunnify"\nversion = "1.2.3"\n',
            )
            _write_atomic(root / "uv.lock", lock_body)
            home = root / "home"
            home.mkdir()
            return run(
                [bash, str(script)],
                cwd=root,
                env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(home)},
                capture_output=True,
                text=True,
                check=False,
            )

    def test_matching_versions_pass(self) -> None:
        result = self._run('[[package]]\nname = "bunnify"\nversion = "1.2.3"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK: bunnify version 1.2.3", result.stdout)

    def test_a_version_mismatch_fails(self) -> None:
        result = self._run('[[package]]\nname = "bunnify"\nversion = "1.2.2"\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uv.lock version for 'bunnify' is '1.2.2'", result.stderr)

    def test_a_missing_package_entry_fails(self) -> None:
        result = self._run('[[package]]\nname = "other"\nversion = "1.2.3"\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uv.lock has no package entry for 'bunnify'", result.stderr)

    def _run_through_layout(self, lock_body: str) -> tuple[CompletedProcess[str], Path]:
        script = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "ci"
            / "assert-uv-lock-version"
        )
        bash = shutil.which("bash")
        assert bash is not None
        raw = TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        root = Path(raw.name)
        stub = root / "stub"
        stub.mkdir()
        _executable(
            stub / "uv",
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "python" && "${2:-}" == "install" ]]; then\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "${1:-}" == "run" ]]; then\n'
            "  shift\n"
            '  while [[ $# -gt 0 && "$1" != "python" ]]; do shift; done\n'
            "  shift\n"
            f'  exec "{sys.executable}" "$@"\n'
            "fi\n"
            'echo "unexpected uv $*" >&2\n'
            "exit 1\n",
        )
        _write_atomic(
            root / "pyproject.toml",
            '[project]\nname = "bunnify"\nversion = "1.2.3"\n',
        )
        _write_atomic(root / "uv.lock", lock_body)
        home = root / "home"
        home.mkdir()
        helpers = root / "helpers"
        layout = helpers / "scripts" / "dev" / "with-tmp-layout"
        layout.parent.mkdir(parents=True)
        layout_log = root / "layout-log"
        _executable(
            layout,
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "$LAYOUT_LOG"\n'
            "shift 2\n"
            'exec "$@"\n',
        )
        result = run(
            [bash, str(script)],
            cwd=root,
            env={
                "PATH": f"{stub}:/usr/bin:/bin",
                "HOME": str(home),
                "REPOSITORY_HELPERS_DIR": str(helpers),
                "LAYOUT_LOG": str(layout_log),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return result, layout_log

    @skipUnless(sys.platform.startswith("linux"), "the layout re-exec is Linux-only")
    def test_linux_reexecs_through_the_layout_helper_once(self) -> None:
        result, layout_log = self._run_through_layout(
            '[[package]]\nname = "bunnify"\nversion = "1.2.3"\n'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK: bunnify version 1.2.3", result.stdout)
        calls = layout_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(calls[0].startswith("uv -- bash "), calls[0])

    @skipUnless(sys.platform.startswith("linux"), "the layout re-exec is Linux-only")
    def test_a_version_mismatch_still_fails_through_the_layout_helper(self) -> None:
        result, layout_log = self._run_through_layout(
            '[[package]]\nname = "bunnify"\nversion = "1.2.2"\n'
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uv.lock version for 'bunnify' is '1.2.2'", result.stderr)
        calls = layout_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1, calls)
