"""The ``bunnify-links`` agent skill must keep matching the code it describes."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

from app import url_handler_app
from app.spotty_bunny_agent import LINKS_USAGE

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / ".agents" / "skills" / "bunnify-links" / "SKILL.md"
CLAUDE_SHIM = ROOT / ".claude" / "skills" / "bunnify-links"
COPILOT_SHIM = ROOT / ".github" / "instructions" / "bunnify-links.instructions.md"


def _shim_target(shim: Path) -> Path:
    """Where the shim points: a real symlink, or the text file Git writes instead."""
    if shim.is_dir():
        return shim.resolve()
    # core.symlinks=false (a typical Windows checkout) stores the target as a file.
    return (shim.parent / shim.read_text(encoding="utf-8").strip()).resolve()


class LinksSkillTests(SimpleTestCase):
    def test_front_matter_names_the_skill(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        front = text.split("---\n", 2)[1]
        self.assertIn("name: bunnify-links", front)
        self.assertIn("description:", front)

    def test_every_links_action_it_names_exists(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        named = set(re.findall(r"spotty-bunny links (\w+)", text))
        self.assertTrue(named)
        usage = re.search(r"\[([^\]]+)\]", LINKS_USAGE)
        assert usage is not None
        self.assertLessEqual(named, set(usage.group(1).split("|")))

    def test_every_doc_link_resolves(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        for target in re.findall(r"\]\(([^)#]+)\)", text):
            self.assertTrue((SKILL.parent / target).exists(), target)

    def test_it_names_the_real_log_and_cache_files(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("bunnify-links.log", text)
        self.assertIn("browser-profiles-<id>.json", text)
        self.assertIn(url_handler_app.APP_NAME, text)
        for variable in url_handler_app.ROUTE_ENV_VARS:
            self.assertIn(variable, text)

    def test_the_shims_reach_the_one_source(self) -> None:
        self.assertEqual(_shim_target(CLAUDE_SHIM), SKILL.parent.resolve())
        self.assertIn(
            ".agents/skills/bunnify-links/SKILL.md",
            COPILOT_SHIM.read_text(encoding="utf-8"),
        )
