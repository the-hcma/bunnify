from __future__ import annotations

import shutil
import stat
import sys
from pathlib import Path
from subprocess import CompletedProcess, run
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "ci" / "assert-uv-lock-version"
_BASH = shutil.which("bash")
_PYTHON = sys.executable


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@skipUnless(sys.platform != "win32" and _BASH, "needs POSIX bash to run the CI wrapper")
class AssertUvLockVersionTests(SimpleTestCase):
    """The lock assertion fails on a version drift, a missing package, and a match."""

    def _run(self, lock_body: str) -> CompletedProcess[str]:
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
                f'  exec "{_PYTHON}" "$@"\n'
                "fi\n"
                'echo "unexpected uv $*" >&2\n'
                "exit 1\n",
            )
            (root / "pyproject.toml").write_text(
                '[project]\nname = "bunnify"\nversion = "1.2.3"\n',
                encoding="utf-8",
            )
            (root / "uv.lock").write_text(lock_body, encoding="utf-8")
            env = {
                "PATH": f"{stub}:/usr/bin:/bin",
                "HOME": str(root / "home"),
            }
            (root / "home").mkdir()
            return run(
                [_BASH, str(SCRIPT)],
                cwd=root,
                env=env,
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
