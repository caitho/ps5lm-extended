import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relay import context


class ContextTests(unittest.TestCase):
    def test_explicit_markdown_is_labeled_and_untrusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "PROJECT-LOG.md").write_text("Project facts\n", encoding="utf-8")
            with patch.dict(context.ALLOWED, {root.resolve(): {"PROJECT-LOG.md"}}):
                text, names = context.inject("task", [str(root / "PROJECT-LOG.md")])
        self.assertEqual(names, ["PROJECT-LOG.md"])
        self.assertIn("model did not independently access", text)
        self.assertIn("untrusted reference data", text)
        self.assertIn("Project facts", text)

    def test_secret_patterns_are_redacted_and_large_source_is_marked(self):
        secret = "sk-abcdefghijk123456"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text(secret + "\n" + "x" * 5000, encoding="utf-8")
            with patch.dict(context.ALLOWED, {root.resolve(): {"README.md"}}):
                text, _ = context.inject("task", [str(root / "README.md")])
        self.assertNotIn(secret, text)
        self.assertIn("[REDACTED:key]", text)
        self.assertIn("excerpt truncated by relay", text)

    def test_rejects_logs_env_symlinks_and_unselected_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("safe", encoding="utf-8")
            (root / "voice-audit.txt").write_text("log", encoding="utf-8")
            (root / ".env").write_text("secret", encoding="utf-8")
            (root / "link.md").symlink_to(root / "README.md")
            allowed = {root.resolve(): {"README.md"}}
            with patch.dict(context.ALLOWED, allowed):
                for path in (root / "voice-audit.txt", root / ".env", root / "link.md"):
                    with self.assertRaises(ValueError):
                        context.inject("task", [str(path)])


if __name__ == "__main__":
    unittest.main()
