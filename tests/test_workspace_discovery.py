"""Project boundaries and on-demand changes in an open workspace."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.runtime_context import build_context_prompt, collect_context_files
from src.skills import SkillConfig, SkillManager


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.outer = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.outer / "worktree"
        self.child = self.root / "src"
        self.child.mkdir(parents=True)
        (self.root / ".git").write_text("gitdir: ../checkout/.git/worktrees/fixture\n")
        self.enterContext(patch.dict(os.environ, {"THINKFLOW_HOME": str(self.outer / "home")}))
        self.skills = SkillManager(str(self.child), SkillConfig())

    def test_skill_and_instruction_scopes_stop_at_the_same_worktree(self):
        (self.outer / "AGENTS.md").write_text("outside")
        (self.root / "AGENTS.md").write_text("inside")
        self.assertEqual(collect_context_files(str(self.child)), [self.root / "AGENTS.md"])
        roots = [Path(path) for path, source in self.skills._candidate_roots() if source == "codex-repo"]
        self.assertEqual(roots, [p / ".agents/skills" for p in (self.child, self.root)])

    def test_active_catalog_tracks_nested_additions_and_changes(self):
        path = self.root / "collection/nested/SKILL.md"
        path.parent.mkdir(parents=True)
        with patch.object(self.skills, "_candidate_roots", return_value=[(str(self.root), "config")]):
            self.assertEqual(self.skills.list_skills(), [])
            path.write_text("---\nname: writer\ndescription: Draft\n---\nFirst.", encoding="utf8")
            self.assertIn("First.", self.skills.read_skill("writer"))
            path.write_text("---\nname: editor\ndescription: Revise\n---\nUpdated.", encoding="utf8")
            self.assertEqual([(s.name, s.description) for s in self.skills.list_skills()], [("editor", "Revise")])
            self.assertFalse(self.skills.read_skill("writer").success)
            self.assertIn("Updated.", self.skills.read_skill("editor"))

    def test_a_markdown_rule_does_not_start_another_front_matter_block(self):
        skill = self.root / "SKILL.md"
        skill.write_text("---\nname: writing\n---\n---\nShort guide.\n---\nAfterword.", encoding="utf8")
        with patch.object(self.skills, "_candidate_roots", return_value=[(str(self.root), "fixture")]):
            item, = self.skills.list_skills()
            self.assertEqual((item.name, item.description), ("writing", "Short guide."))

    def test_context_limit_identifies_the_first_missing_source(self):
        (self.child / "AGENTS.md").write_text("a" * 9000)
        (self.root / "CLAUDE.md").write_text("root instructions")
        context = build_context_prompt(str(self.child), max_chars=500)
        self.assertIn("[THINKFLOW CONTEXT TRUNCATED]", context)
        self.assertIn("CLAUDE.md", context)
        self.assertNotIn("root instructions", context)
        self.assertLess(len(context), 850)
        self.assertEqual(build_context_prompt(str(self.child), max_chars=0), "")
        whole = build_context_prompt(str(self.child))
        self.assertIn("root instructions", whole)
        self.assertNotIn("TRUNCATED", whole)

    def test_case_variants_follow_the_filesystem(self):
        upper, lower = self.root / "AGENTS.md", self.root / "agents.md"
        upper.write_text("upper")
        lower.write_text("lower")
        files = collect_context_files(str(self.child))
        self.assertEqual(len(files), 1 if upper.samefile(lower) else 2)
        self.assertTrue(files[0].samefile(upper))
        self.assertTrue(files[-1].samefile(lower))
