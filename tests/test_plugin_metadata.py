import json
import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "skills" / "course-note-ai"


class PluginMetadataTests(unittest.TestCase):
    def test_manifest_and_agent_metadata(self):
        manifest = json.loads(
            (ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )

        self.assertEqual(manifest["name"], "course-note-ai")
        self.assertEqual(manifest["version"], "0.2.0")
        self.assertEqual(manifest["skills"], "./skills/")
        self.assertEqual(
            manifest["repository"], "https://github.com/itmingyao/NoteGen"
        )

        agent = yaml.safe_load(
            (PLUGIN_DIR / "agents" / "openai.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(agent["interface"]["display_name"], "网课 AI 学习笔记")
        self.assertGreaterEqual(len(agent["interface"]["short_description"]), 25)
        self.assertLessEqual(len(agent["interface"]["short_description"]), 64)
        self.assertIn("$course-note-ai", agent["interface"]["default_prompt"])

    def test_repository_has_no_private_runtime_values(self):
        key_literal = re.compile(r"sk-[A-Za-z0-9_-]{16,}", re.IGNORECASE)
        windows_user_path = re.compile(
            r"[A-Za-z]:\\Users\\[^\\/\s\"']+", re.IGNORECASE
        )
        https_host = re.compile(r"https://([A-Za-z0-9.-]+)", re.IGNORECASE)
        public_hosts = {"api.example.com", "api.openai.com", "github.com"}
        text_suffixes = {".json", ".md", ".py", ".toml", ".txt", ".yaml", ".yml"}

        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            if path.is_relative_to(ROOT / "docs" / "superpowers"):
                continue
            if path.suffix.lower() not in text_suffixes:
                continue

            text = path.read_text(encoding="utf-8")
            self.assertIsNone(key_literal.search(text), str(path))
            self.assertIsNone(windows_user_path.search(text), str(path))
            for host in https_host.findall(text):
                self.assertIn(host.lower(), public_hosts, str(path))

    def test_skill_frontmatter_and_notes_only_guidance(self):
        skill_path = PLUGIN_DIR / "SKILL.md"
        skill = skill_path.read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\n"))
        _, frontmatter, body = skill.split("---", 2)
        metadata = yaml.safe_load(frontmatter)

        self.assertEqual(set(metadata), {"name", "description"})
        self.assertEqual(metadata["name"], "course-note-ai")
        self.assertTrue(metadata["description"].startswith("Use when"))
        for trigger in ("课程", "逐字稿", "课件", "费曼"):
            self.assertIn(trigger, metadata["description"])

        self.assertIn("scripts/course_note.py", body)
        self.assertIn("只生成 `*-notes.md`", body)
        self.assertIn("--manifest", body)
        self.assertIn("不要删除用户已有的逐字稿", body)

    def test_documentation_and_ci_match_the_notes_only_contract(self):
        required = [
            ROOT / "README.md",
            PLUGIN_DIR / "references" / "configuration.md",
            PLUGIN_DIR / "references" / "quick-start.md",
            ROOT / ".github" / "workflows" / "validate.yml",
        ]
        for path in required:
            self.assertTrue(path.is_file(), str(path))

        combined = "\n".join(
            path.read_text(encoding="utf-8") for path in required[:3]
        )
        self.assertIn("*-notes.md", combined)
        self.assertIn('"courseware"', combined)
        self.assertIn("response.completed", combined)
        self.assertIn("不得离开 manifest 目录", combined)
        self.assertIn("属于其他课程", combined)
        self.assertNotIn("原始逐字稿：", combined)
        self.assertNotIn("纠错逐字稿：", combined)

        templates = sorted(
            path.name for path in (PLUGIN_DIR / "assets" / "templates").glob("*.md")
        )
        self.assertEqual(templates, ["feynman.md"])


if __name__ == "__main__":
    unittest.main()
