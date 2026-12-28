"""Installer checks in an isolated HOME directory."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/install-user.py"


class InstallUserOpenCodeTests(unittest.TestCase):
    def run_installer(self, home, *arguments):
        env = {**os.environ, "HOME": str(home)}
        return subprocess.run([sys.executable, str(SCRIPT), *arguments],
                              cwd=ROOT, env=env, text=True, capture_output=True)

    def test_opencode_install_is_append_only_and_preserves_unrelated_config(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config_dir = home / ".config/opencode"
            config_dir.mkdir(parents=True)
            original = '{\n  "default_agent": "yolo"\n}\n'
            config = config_dir / "opencode.jsonc"
            config.write_text(original)
            result = self.run_installer(home, "--agents", "opencode", "--append-only")
            self.assertEqual(result.returncode, 0, result.stderr)
            plugin = config_dir / "plugins/optchat.js"
            source = plugin.read_text()
            self.assertEqual(plugin.stat().st_mode & 0o777, 0o600)
            self.assertIn('"--agent", "opencode"', source)
            self.assertIn('"--append-only"', source)
            self.assertIn(str(home / ".optchat"), source)
            self.assertEqual(config.read_text(), original)
            self.assertFalse((home / ".codex/hooks.json").exists())
            self.assertFalse((home / ".claude/settings.json").exists())
            self.assertFalse((home / ".claude/CLAUDE.md").exists())
            self.assertTrue((home / ".optchat/config.json").exists())
            self.assertTrue((home / ".local/bin/optchat").is_symlink())

    def test_opencode_install_requires_append_only(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            result = self.run_installer(home, "--agents", "opencode")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires --append-only", result.stderr)
            self.assertFalse((home / ".config/opencode/plugins/optchat.js").exists())
