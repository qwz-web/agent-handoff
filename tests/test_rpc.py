"""Locating the installed Codex CLI, including the copy inside the desktop app."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from session_bridge.rpc import resolve_codex_bin


class ResolveCodexBinTests(unittest.TestCase):
    def test_path_on_path_wins(self):
        self.assertEqual(resolve_codex_bin('python3'), os.popen('command -v python3').read().strip())

    def test_desktop_bundle_is_used_when_path_has_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundled = root / 'ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
            bundled.parent.mkdir(parents=True)
            bundled.write_text('#!/bin/sh\n')
            bundled.chmod(0o755)
            with patch('session_bridge.rpc.shutil.which', return_value=None):
                self.assertEqual(resolve_codex_bin('codex', roots=[root]), str(bundled))
                # An app that is installed but not executable is not a candidate.
                bundled.chmod(0o644)
                self.assertEqual(resolve_codex_bin('codex', roots=[root]), 'codex')

    def test_explicit_path_is_kept_so_its_error_names_it(self):
        self.assertEqual(resolve_codex_bin('/nonexistent/codex'), '/nonexistent/codex')
        with patch('session_bridge.rpc.shutil.which', return_value=None):
            self.assertEqual(resolve_codex_bin('codex', roots=[]), 'codex')


if __name__ == '__main__':
    unittest.main()
