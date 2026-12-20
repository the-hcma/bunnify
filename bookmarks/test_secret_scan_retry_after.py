from __future__ import annotations

import shutil
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.test import SimpleTestCase


@skipUnless(shutil.which("bash"), "needs bash to source the secret-scan wrapper")
class SecretScanRetryAfterTests(SimpleTestCase):
    """A missing Retry-After header must not abort the gitleaks install."""

    def test_a_missing_retry_after_header_returns_empty(self) -> None:
        self.assertEqual(self._retry_after("HTTP/1.1 200 OK\r\n\r\n"), "")

    def test_a_numeric_retry_after_is_seconds(self) -> None:
        header = "HTTP/1.1 429 Too Many Requests\r\nRetry-After: 9\r\n\r\n"
        self.assertEqual(self._retry_after(header), "9")

    def _retry_after(self, header: str) -> str:
        script = Path(__file__).resolve().parents[1] / ".github" / "ci" / "secret-scan"
        bash = shutil.which("bash")
        assert bash is not None
        with TemporaryDirectory() as raw:
            hdr = Path(raw) / "curl.hdr"
            hdr.write_text(header, encoding="utf-8")
            result = run(
                [
                    bash,
                    "-c",
                    "set -euo pipefail; "
                    'source "$1"; '
                    'ci_secret_scan_retry_after_seconds "$2"',
                    "secret-scan-retry-after",
                    str(script),
                    str(hdr),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()
