"""Opt-in integration: real installed Codex, temporary vendor homes, no model call."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from session_bridge.history import encoded_project, read_claude
from session_bridge.rpc import AppServer
from session_bridge.service import to_claude, to_codex
from tests.test_bridge import claude_fixture, dump_lines


@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'set SESSION_BRIDGE_INTEGRATION=1 to test installed Codex')
class OfficialImportTests(unittest.TestCase):
    def test_official_import_read_idempotence_and_roundtrip(self):
        binary = shutil.which('codex')
        self.assertIsNotNone(binary)
        with tempfile.TemporaryDirectory(prefix='session-bridge-integration-') as temp:
            sandbox = Path(temp).resolve()
            project = sandbox / '中文 project'
            project.mkdir()
            # Process-local HOME is needed because the official importer resolves
            # ~/.claude itself (it does not honor CLAUDE_CONFIG_DIR). Never change
            # the parent process environment or the user's real vendor files.
            child_env = {**os.environ, 'HOME': str(sandbox), 'USERPROFILE': str(sandbox)}
            code_home = sandbox / '.codex'
            claude_home = sandbox / '.claude'
            code_home.mkdir()
            rows = claude_fixture(project)
            now = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            for row in rows:
                row['timestamp'] = now
            source = claude_home / 'projects' / encoded_project(project) / (rows[0]['sessionId'] + '.jsonl')
            dump_lines(source, rows)
            source_before = source.read_bytes()
            common = dict(source=source, project=project, state_dir=sandbox / 'state',
                          codex_home=code_home, binary=binary, env=child_env, apply=True)
            first = to_codex(**common)
            self.assertEqual(first['status'], 'created')
            second = to_codex(**common)
            self.assertEqual(second['status'], 'already-converted')
            self.assertEqual(first['target_session_id'], second['target_session_id'])
            with AppServer(binary, code_home, env=child_env) as rpc:
                thread = rpc.read_thread(first['target_session_id'])
            self.assertEqual(Path(thread['cwd']).resolve(), project)
            snapshot = sandbox / 'thread.json'
            snapshot.write_text(json.dumps(thread, ensure_ascii=False))
            result = to_claude(source=snapshot, project=project, state_dir=sandbox / 'state',
                               claude_home=claude_home, apply=True)
            roundtrip = read_claude(result['transcript'])
            texts = [m.text for m in roundtrip.messages]
            self.assertEqual(len(texts), 2)
            self.assertEqual(texts.count('请修复登录。'), 1)
            self.assertEqual(texts.count('已修复并补上测试。'), 1)
            self.assertEqual(source.read_bytes(), source_before)
            reverse = to_codex(**{**common, 'source': Path(result['transcript'])})
            with AppServer(binary, code_home, env=child_env) as rpc:
                back_again = rpc.read_thread(reverse['target_session_id'])
            self.assertEqual(sum(item.get('text') == '已修复并补上测试。' for turn in back_again['turns'] for item in turn['items']), 1)
            # Resuming the same Claude source with extra turns should update the
            # official imported thread rather than append the old prefix twice.
            more = claude_fixture(project, rows[0]['sessionId'])
            more[0]['parentUuid'] = rows[-1]['uuid']
            more[0]['message']['content'] = '再增加退出登录。'
            more[1]['message']['content'] = [{'type': 'text', 'text': '已补上退出登录。'}]
            dump_lines(source, rows + more)
            updated = to_codex(**common)
            self.assertEqual(updated['target_session_id'], first['target_session_id'])
            with AppServer(binary, code_home, env=child_env) as rpc:
                updated_thread = rpc.read_thread(updated['target_session_id'])
            answers = [item.get('text') for turn in updated_thread['turns'] for item in turn['items']]
            self.assertEqual(answers.count('已修复并补上测试。'), 1)
            self.assertEqual(answers.count('已补上退出登录。'), 1)
            # The fixture proves real native session creation and official read,
            # not GUI rendering or successful model inference.
            print('\nOfficial importer verified:', json.dumps({'codex_thread': first['target_session_id'], 'roundtrip_messages': len(texts)}, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
