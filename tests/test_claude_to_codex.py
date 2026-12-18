"""Claude tools must never create a fake user turn in Codex."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from session_bridge import service
from session_bridge.backend import Backend, BackendConfig, NativeAdapter
from session_bridge.claude_to_codex import append_messages
from session_bridge.codex_append import records
from session_bridge.history import SessionBusy, read_claude, read_jsonl
from session_bridge.rpc import AppServer
from session_bridge.sync_native import claude_single_branch
from tests.test_bridge import dump_lines


def tool_turn(project, sid, prefix='one', parent=None):
    base = dict(sessionId=sid, cwd=str(project), timestamp=datetime.now(timezone.utc).isoformat(),
                version='2.1.0', isSidechain=False)
    rows = []

    def add(role, content, previous):
        message = dict(role=role, content=content)
        if role == 'assistant':
            message.update(model='claude-test', type='message', id='msg_' + uuid.uuid4().hex)
        row = dict(base, uuid=str(uuid.uuid4()), type=role, parentUuid=previous, message=message)
        rows.append(row)
        return row['uuid']

    question = add('user', 'question ' + prefix, parent)
    a = add('assistant', [dict(type='tool_use', name='mcp__ccd_turn__update_plan',
                               id=prefix + '-a', input={'step': prefix})], question)
    b = add('assistant', [dict(type='tool_use', name='Bash', id=prefix + '-b', input={'command': 'pwd'})], a)
    add('user', [dict(type='tool_result', tool_use_id=prefix + '-a', content='plan ' + prefix)], a)
    end = add('user', [dict(type='tool_result', tool_use_id=prefix + '-b', is_error=True,
                            content=[dict(type='text', text='error ' + prefix)])], b)
    add('assistant', [dict(type='text', text='answer ' + prefix)], end)
    return rows


class ClaudeToolsFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.project = root / 'project'
        self.project.mkdir()
        home = root / '.codex'
        home.mkdir()
        env = dict(HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(home), PATH=os.environ['PATH'])
        self.config = BackendConfig(root / 'state', home, root / '.claude', env=env)
        self.adapter = NativeAdapter(self.config)
        self.sid = str(uuid.uuid4())
        self.endpoint = self.adapter.endpoint('claude', self.sid, self.project)
        self.path = Path(self.endpoint['path'])
        self.rows = tool_turn(self.project, self.sid)
        self.save()

    def save(self):
        dump_lines(self.path, self.rows)
        os.utime(self.path, (time.time() - 5,) * 2)

    def read(self):
        return self.adapter.read(self.endpoint, self.project)


class ClaudeToolTests(ClaudeToolsFixture):
    def test_parallel_branch_imports_original_file_and_preserves_preview_order(self):
        snap = self.read()
        self.assertTrue(claude_single_branch(snap[1]))
        self.assertEqual(len(snap[0].messages), 6)
        preview, _ = self.adapter.preview(self.endpoint, self.project, include_tools=True)
        self.assertEqual([m.item['call_id'] for m in preview.messages if m.kind == 'tool_history'],
                         ['one-a', 'one-b', 'one-a', 'one-b'])
        with patch.object(service, 'to_codex') as convert:
            self.adapter.convert(self.endpoint, self.project, snap, 'codex')
        self.assertEqual(Path(convert.call_args.kwargs['source']), self.path)
        self.assertEqual(self.path.read_bytes(), snap[1])

    def test_only_unambiguous_pure_sibling_results_are_recovered(self):
        original = self.rows[3]
        for block in [dict(type='text', text='discarded'), dict(type='tool_result', tool_use_id='unknown'),
                      dict(type='tool_result', tool_use_id='one-b')]:
            with self.subTest(block=block):
                self.rows[3] = dict(original, message=dict(role='user', content=[block]))
                self.save()
                snap = self.read()
                self.assertFalse(claude_single_branch(snap[1]))
                self.assertNotIn(original['uuid'], [m.source_id for m in snap[0].messages])
        self.rows[3] = dict(original, parentUuid=self.rows[0]['uuid'])
        self.save()
        self.assertFalse(claude_single_branch(self.path.read_bytes()))

    def test_source_changed_after_branch_selection_never_reaches_importer(self):
        snap = self.read()
        self.rows.append(dict(self.rows[-1], uuid=str(uuid.uuid4()),
                              message=dict(role='assistant', content='retry')))
        self.save()
        with patch.object(service, 'AppServer') as rpc:
            with self.assertRaises(SessionBusy):
                self.adapter.convert(self.endpoint, self.project, snap, 'codex')
            rpc.assert_not_called()

    def test_abandoned_result_of_a_sequential_call_is_not_parallel(self):
        # The second invocation follows the first result. Its discarded result
        # shares the right parent and ID, but no calls were concurrent.
        a, b, ra, rb = self.rows[1:5]
        self.rows[1:5] = [a, ra, b, rb]
        b['parentUuid'] = ra['uuid']
        self.rows[-1]['parentUuid'] = b['uuid']
        self.save()
        self.assertFalse(claude_single_branch(self.path.read_bytes()))
        self.assertNotIn(rb['uuid'], [m.source_id for m in self.read()[0].messages])

    def test_filtered_import_preserves_blocks_and_only_the_selected_answer(self):
        self.rows.insert(-1, dict(self.rows[-1], uuid=str(uuid.uuid4()),
                                  message=dict(role='assistant', content='discarded')))
        self.rows[1]['message']['content'].insert(0, dict(type='thinking', thinking='private-thinking-marker'))
        self.rows[4]['message']['content'].append(dict(type='text', text='real follow-up'))
        self.save()
        snap = self.read()
        self.assertFalse(claude_single_branch(snap[1]))
        copies = []

        def capture(**kw):
            self.assertNotEqual(kw['source'], self.path)
            copies.append(kw['source'].read_bytes())

        with patch.object(service, 'to_codex', side_effect=capture), patch.object(service, 'claude_version', return_value='2.1.0'):
            for _ in range(2):
                self.adapter.convert(self.endpoint, self.project, snap, 'codex')
        self.assertEqual(copies[0], copies[1])
        for marker in ['discarded', 'private-thinking-marker', '[历史内容：']:
            self.assertNotIn(marker, copies[0].decode())
        rows = [json.loads(line) for line in copies[0].splitlines()]
        service.validate_claude_records(rows)
        blocks = [r['message']['content'][0] for r in rows[1:-1]]
        self.assertEqual([b['type'] for b in blocks], ['tool_use', 'tool_use', 'tool_result', 'tool_result', 'text', 'text'])
        self.assertEqual([b['tool_use_id'] for b in blocks[2:4]], [b['id'] for b in blocks[:2]])
        self.assertEqual(blocks[4]['text'], 'real follow-up')
        self.assertEqual(list(self.path.parent.glob('*.jsonl')), [self.path])
        self.assertEqual(self.path.read_bytes(), snap[1])

    def test_empty_and_long_outputs_are_bounded_assistant_history(self):
        self.rows[3]['message']['content'][0]['content'] = ''
        self.rows[4]['message']['content'][0]['content'] = '长' * 5000
        self.save()
        source = self.read()[0]
        messages = list(append_messages(source.messages))
        self.assertEqual(messages[3].text, '[external_agent_tool_result]\n[/external_agent_tool_result]')
        self.assertEqual(messages[4].text.splitlines()[1], '长' * 3997 + '...')
        self.assertEqual([m.role for m in messages[3:5]], ['assistant', 'assistant'])
        self.assertIn('长' * 5000, source.messages[4].text)

    def test_append_uses_typed_blocks_for_both_history_modes_and_preserves_literal_text(self):
        literal = '[历史内容：tool_result]\n{"type":"tool_result"}'
        self.rows[4]['message']['content'].append(dict(type='text', text=literal))
        self.save()
        snap = self.read()
        self.assertFalse(claude_single_branch(snap[1]))
        projected = list(append_messages(snap[0].messages))
        self.assertEqual([m.text for m in projected if m.role == 'user'], ['question one', literal])
        self.assertIn('command: pwd', projected[2].text)
        self.assertIn('[external_agent_tool_result: error]\nerror one', projected[4].text)
        for ordinal in (None, 7):
            rows = [json.loads(line) for line in records('tid', projected, 'key', ordinal).splitlines()]
            self.assertEqual(sum(r['payload']['type'] == 'task_started' for r in rows), 2)
            items = [r['payload'] for r in rows if r['type'] == 'response_item']
            self.assertEqual([i['role'] for i in items], [m.role for m in projected])
            self.assertTrue(all(i['type'] == 'message' for i in items))
            self.assertEqual([i['content'][0]['text'] for i in items], [m.text for m in projected])

    def test_old_checkpoint_translates_only_the_unchanged_prefix(self):
        first = self.read()[0]
        strict = [m for m in first.messages if m.source_id != self.rows[3]['uuid']]
        previous = service.message_hash(strict)
        self.rows.extend(tool_turn(self.project, self.sid, 'two', self.rows[-1]['uuid']))
        self.save()
        full = self.read()[0]
        self.endpoint['baseline_hash'] = previous
        service.align_claude_baseline(self.endpoint, full)
        self.assertEqual(self.endpoint['baseline_hash'], service.message_hash(first.messages))
        self.assertEqual(service.prefix_length(full.messages, self.endpoint['baseline_hash']), 6)
        edited = {'baseline_hash': previous}
        full.messages[0].text = 'changed'
        service.align_claude_baseline(edited, full)
        self.assertEqual(edited['baseline_hash'], previous)
        self.assertIsNone(service.prefix_length(full.messages, previous))


@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'requires installed Codex')
class ClaudeToolIntegration(ClaudeToolsFixture):
    def setUp(self):
        super().setUp()
        self.backend = Backend(self.config)
        self.addCleanup(self.backend.close)

    def handoff(self, task):
        result = self.backend.switch(task['id'], 'codex', task['revision'], str(uuid.uuid4()))
        tid = result['activation']['session_id']
        with AppServer(self.config.codex_bin, self.config.codex_home, env=self.config.env) as rpc:
            thread = rpc.read_thread(tid)
        self.assertTrue(Path(thread['path']).is_relative_to(self.config.codex_home))
        self.assertEqual(read_jsonl(self.path), self.rows)
        actual = self.backend.history(task['id'])['history']['messages']
        self.assertEqual([(m['role'], m['text']) for m in actual],
                         [(m.role, m.text) for m in append_messages(read_claude(self.path).messages)])
        self.assertFalse(any('[历史内容：' in m['text'] for m in actual))
        self.assertEqual(len(thread['turns']), sum(m['role'] == 'user' for m in actual))
        return result

    def test_official_import_append_then_retry_branch_on_same_thread(self):
        task = self.backend.bind(str(self.project), 'claude', self.sid)
        first = self.handoff(task)
        self.assertEqual(first['conversion']['source'], str(self.path))
        tid = first['activation']['session_id']
        self.rows.extend(tool_turn(self.project, self.sid, 'two', self.rows[-1]['uuid']))
        self.save()
        second = self.handoff(first['conversation'])
        self.assertEqual(second['conversion']['strategy'], 'official-external-agent-importer')
        self.assertEqual(second['activation']['session_id'], tid)
        self.rows.extend(tool_turn(self.project, self.sid, 'three', self.rows[-1]['uuid']))
        self.rows.insert(-1, dict(self.rows[-1], uuid=str(uuid.uuid4()),
                                  message=dict(role='assistant', content='abandoned')))
        self.save()
        third = self.handoff(second['conversation'])
        self.assertEqual(third['conversion']['strategy'], 'codex-native-append')
        self.assertEqual(third['activation']['session_id'], tid)
        self.assertTrue(self.handoff(third['conversation'])['reused_existing'])

    def test_explicit_rebind_after_old_text_import_preserves_old_codex_thread(self):
        task = self.backend.bind(str(self.project), 'claude', self.sid)
        # Reproduce a previous release's temporary source with plain text tools.
        with patch('session_bridge.sync_native.claude_single_branch', return_value=False), \
                patch.object(service, 'import_parts', side_effect=lambda m: [m.text]):
            old = self.backend.switch(task['id'], 'codex', 0, 'old')
        tid = old['activation']['session_id']
        with AppServer(self.config.codex_bin, self.config.codex_home, env=self.config.env) as rpc:
            thread = rpc.read_thread(tid)
        self.assertEqual(len(thread['turns']), 3)
        path = Path(thread['path'])
        before = path.read_bytes()
        self.backend.unlink(task['id'])
        new = self.handoff(self.backend.bind(str(self.project), 'claude', self.sid))
        self.assertNotEqual(new['activation']['session_id'], tid)
        self.assertEqual(path.read_bytes(), before)

    def test_filtered_first_import_and_native_append(self):
        self.rows[4]['message']['content'].append(dict(type='text', text='user follow-up'))
        self.rows.insert(-1, dict(self.rows[-1], uuid=str(uuid.uuid4()),
                                  message=dict(role='assistant', content='abandoned')))
        self.save()
        first = self.handoff(self.backend.bind(str(self.project), 'claude', self.sid))
        self.assertNotEqual(first['conversion']['source'], str(self.path))
        self.assertFalse(Path(first['conversion']['source']).exists())
        # Simulate a pre-fix binding. An unchanged click must not append the
        # result that the old reader missed in the middle of the transcript.
        task = first['conversation']
        old = [m for m in read_claude(self.path).messages if m.source_id != self.rows[3]['uuid']]
        task['endpoints']['claude'].pop('parallel_results', None)
        task['endpoints']['claude']['baseline_hash'] = service.message_hash(old)
        self.backend.sync_engine.save(task)
        reused = self.handoff(task)
        self.assertTrue(reused['reused_existing'])
        self.rows.extend(tool_turn(self.project, self.sid, 'two', self.rows[-1]['uuid']))
        self.save()
        second = self.handoff(reused['conversation'])
        self.assertEqual(second['activation']['session_id'], first['activation']['session_id'])
        self.assertEqual(second['conversion']['strategy'], 'codex-native-append')
