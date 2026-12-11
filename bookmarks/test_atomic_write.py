"""Tests for the atomic file replacement helper and the writers that use it."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app.atomic_write import write_bytes_atomic, write_text_atomic
from app.config import seed_bookmarks_from_example, seed_config_from_example


class WriteAtomicTests(TestCase):
    def test_writes_a_new_file_and_replaces_an_old_one(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.plist"
            write_text_atomic(path, "one\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "one\n")
            write_bytes_atomic(path, b"two\n")
            self.assertEqual(path.read_bytes(), b"two\n")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["a.plist"])

    def test_a_failed_write_keeps_the_old_file_and_leaves_no_temp(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.plist"
            path.write_text("old\n", encoding="utf-8")
            with (
                patch("app.atomic_write.os.replace", side_effect=OSError("boom")),
                self.assertRaises(OSError),
            ):
                write_text_atomic(path, "new\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "old\n")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["a.plist"])

    def test_a_crash_mid_write_keeps_the_old_file(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.plist"
            path.write_text("old\n", encoding="utf-8")
            with (
                patch("app.atomic_write.os.fsync", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                write_text_atomic(path, "new\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "old\n")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["a.plist"])

    def test_the_new_file_has_the_default_mode(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.plist"
            write_text_atomic(path, "x\n")
            plain = Path(tmp) / "plain"
            plain.write_text("x\n", encoding="utf-8")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode, plain.stat().st_mode)

    @skipUnless(os.name == "posix", "needs POSIX file modes")
    def test_an_existing_file_keeps_its_mode(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.plist"
            path.write_text("old\n", encoding="utf-8")
            path.chmod(0o640)
            write_text_atomic(path, "new\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertEqual(path.read_text(encoding="utf-8"), "new\n")

    @skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_a_symlink_is_written_through_not_replaced(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "dotfiles" / "bookmarks.json"
            target.parent.mkdir()
            link = Path(tmp) / "bookmarks.json"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlinks are not permitted here")
            write_text_atomic(link, "{}\n")  # the target does not exist yet
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), "{}\n")
            write_text_atomic(link, "[]\n")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), "[]\n")

    def test_parent_directories_are_created(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a" / "b" / "c.txt"
            write_text_atomic(path, "x\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "x\n")


class WritersUseTheHelperTests(TestCase):
    def test_the_agent_plist_writers_go_through_the_helper(self) -> None:
        from app import server_agent, spotty_bunny_agent

        with TemporaryDirectory() as tmp:
            plist = Path(tmp) / "x.plist"
            with patch("app.server_agent.write_text_atomic") as write:
                server_agent._write_plist(
                    plist, home=Path(tmp), program_arguments=["/bin/true"]
                )
            write.assert_called_once()
            self.assertEqual(write.call_args.args[0], plist)
            with patch("app.spotty_bunny_agent.write_text_atomic") as write:
                spotty_bunny_agent._write_plist(
                    plist, home=Path(tmp), program_arguments=["/bin/true"]
                )
            write.assert_called_once()
            self.assertEqual(write.call_args.args[0], plist)

    def test_record_grant_reports_a_failed_write(self) -> None:
        from app.spotty_bunny_grant import (
            GRANT_FILE_NAME,
            InterpreterIdentity,
            record_grant,
        )

        with TemporaryDirectory() as tmp:
            identity = InterpreterIdentity(path="/x/python", sha256="ab", version="3")
            self.assertTrue(record_grant(identity, grant_dir=Path(tmp)))
            with patch("app.atomic_write.os.replace", side_effect=OSError("boom")):
                self.assertFalse(record_grant(identity, grant_dir=Path(tmp)))
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [GRANT_FILE_NAME])


class SeedFilesTests(TestCase):
    def test_seeding_writes_through_the_atomic_helper(self) -> None:
        with TemporaryDirectory() as tmp:
            for seed, name in (
                (seed_bookmarks_from_example, "bookmarks.json"),
                (seed_config_from_example, "config.toml"),
            ):
                dest = Path(tmp) / "nested" / name
                with patch("app.config.write_bytes_atomic") as write:
                    seed(dest)
                write.assert_called_once()
                self.assertEqual(write.call_args.args[0], dest)
                self.assertTrue(write.call_args.args[1])
