import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from session_bridge import cli
from session_bridge.legacy_hooks import remove

OURS = "/usr/bin/python3 '/x/AI 应用总控台/bridge_server.py' hook --vendor codex --connection '/x/c.json'"


class LegacyHookCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'codex').mkdir()
        (self.root / 'claude').mkdir()
        self.codex = self.root / 'codex/hooks.json'
        self.claude = self.root / 'claude/settings.json'
        self.codex.write_text(json.dumps({'hooks': {
            'UserPromptSubmit': [{'hooks': [{'type': 'command', 'command': OURS, 'timeout': 30}]}],
            'SessionStart': [{'hooks': [{'type': 'command', 'command': OURS}]}]}}))
        self.claude.write_text(json.dumps({'theme': 'dark', 'hooks': {
            'Stop': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': 'agentbox __hook stop'}]}],
            'UserPromptSubmit': [{'hooks': [{'type': 'command', 'command': OURS.replace('codex', 'claude', 1)},
                                            {'type': 'command', 'command': 'echo user-hook'}]}]}}))

    def tearDown(self):
        self.temp.cleanup()

    def test_preview_writes_nothing(self):
        before = (self.codex.read_bytes(), self.claude.read_bytes())
        result = remove(self.root / 'codex', self.root / 'claude', self.root / 'backups')
        self.assertEqual(result['files']['codex']['removed'], 2)
        self.assertEqual((self.codex.read_bytes(), self.claude.read_bytes()), before)
        self.assertFalse((self.root / 'backups').exists())

    def test_apply_removes_only_our_handlers_and_backs_up(self):
        original = self.claude.read_bytes()
        result = remove(self.root / 'codex', self.root / 'claude', self.root / 'backups', apply=True)
        self.assertEqual(json.loads(self.codex.read_text()), {})
        claude = json.loads(self.claude.read_text())
        self.assertEqual(claude['theme'], 'dark')
        self.assertEqual(claude['hooks']['Stop'][0]['hooks'][0]['command'], 'agentbox __hook stop')
        self.assertEqual(claude['hooks']['UserPromptSubmit'], [{'hooks': [{'type': 'command', 'command': 'echo user-hook'}]}])
        self.assertEqual(Path(result['files']['claude']['backup']).read_bytes(), original)
        again = remove(self.root / 'codex', self.root / 'claude', self.root / 'backups', apply=True)
        self.assertEqual(again['files']['claude']['removed'], 0)

    def test_stale_hook_command_is_a_silent_noop(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(['hook', '--vendor', 'codex', '--connection', '/missing.json'])
        self.assertEqual((code, out.getvalue()), (0, ''))


if __name__ == '__main__':
    unittest.main()
