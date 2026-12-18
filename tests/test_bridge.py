import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from session_bridge.history import (BridgeError, encoded_project, read_claude,
                                    read_codex_file, read_codex_thread)
from session_bridge.rpc import AppServer
from session_bridge.service import (create_once, desktop_template, find_desktop_template, list_sessions,
                                    to_claude, to_codex, validate_claude_records)


AT = '2026-11-14T04:00:00Z'


def dump_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows))


def codex_fixture(cwd):
    return [
        {'type': 'session_meta', 'payload': {'id': '019ab2b0-cb00-7000-8000-000000000001', 'cwd': str(cwd)}},
        {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn-1'}},
        {'timestamp': AT, 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '修复登录；保留中文路径'}]}},
        {'timestamp': AT, 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '修复登录；保留中文路径'}},
        {'timestamp': AT, 'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command', 'call_id': 'call-1', 'arguments': '{"cmd":"pwd"}'}},
        {'timestamp': AT, 'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'call-1', 'output': '这里是历史输出\n' + 'x' * 5000}},
        {'timestamp': AT, 'type': 'response_item', 'payload': {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': '公开摘要'}], 'encrypted_content': 'opaque-not-portable'}},
        {'timestamp': AT, 'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '已修复，测试通过。'}]}},
        {'timestamp': AT, 'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': '已修复，测试通过。'}},
    ]


def claude_fixture(cwd, sid=None):
    sid = sid or str(uuid.uuid4())
    user, assistant = str(uuid.uuid4()), str(uuid.uuid4())
    base = {'sessionId': sid, 'cwd': str(cwd), 'timestamp': AT, 'isSidechain': False, 'version': '2.1.231'}
    return [{**base, 'type': 'user', 'uuid': user, 'parentUuid': None, 'message': {'role': 'user', 'content': '请修复登录。'}},
            {**base, 'type': 'assistant', 'uuid': assistant, 'parentUuid': user, 'message': {'role': 'assistant', 'model': 'claude-sonnet-4-6', 'content': [{'type': 'text', 'text': '已修复并补上测试。'}]}}]


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / '同一个 project'
        self.project.mkdir()
        self.source = self.root / 'codex.jsonl'
        dump_lines(self.source, codex_fixture(self.project))
        self.kw = dict(project=self.project, source=self.source, state_dir=self.root / 'state', claude_home=self.root / '.claude')

    def test_preview_has_no_writes(self):
        report = to_claude(**self.kw)
        self.assertEqual(report['status'], 'preview')
        self.assertFalse(Path(report['transcript']).exists())
        self.assertFalse((self.root / 'state').exists())

    def test_native_roundtrip_keeps_text_tools_and_chain(self):
        source_raw = self.source.read_bytes()
        result = to_claude(**self.kw, apply=True)
        target = Path(result['transcript'])
        imported = read_claude(target)
        original = read_codex_file(self.source)
        dialogue = [(m.role, m.text) for m in imported.messages if not m.text.startswith(('**[codex', '_(codex', '[历史内容'))]
        self.assertEqual(dialogue, [(m.role, m.text) for m in original.messages if m.kind == 'message'])
        self.assertEqual(result['converter'], 'codex-rollout')
        self.assertNotIn('**[codex tool call', target.read_text())
        self.assertIn('公开摘要', target.read_text())
        self.assertEqual(imported.cwd, str(self.project))
        self.assertEqual(self.source.read_bytes(), source_raw)
        self.assertEqual((Path(result['archive']) / 'source.jsonl').read_bytes(), source_raw)
        rows = [json.loads(line) for line in target.read_text().splitlines()]
        validate_claude_records(rows)
        calls = [b for r in rows if r['type'] == 'assistant' for b in r['message']['content']
                 if isinstance(b, dict) and b.get('type') == 'tool_use']
        results = [b for r in rows if r['type'] == 'user' and isinstance(r['message']['content'], list)
                   for b in r['message']['content'] if b.get('type') == 'tool_result']
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['name'], 'Bash')
        self.assertEqual([b['tool_use_id'] for b in results], [calls[0]['id']])
        self.assertIn('x' * 5000, target.read_text())
        self.assertNotIn('opaque-not-portable', target.read_text())

    def test_does_not_duplicate_ui_events(self):
        texts = [m.text for m in read_codex_file(self.source).messages]
        self.assertEqual(texts.count('修复登录；保留中文路径'), 1)
        self.assertEqual(texts.count('已修复，测试通过。'), 1)

    def test_idempotent_after_native_append(self):
        first = to_claude(**self.kw, apply=True)
        target = Path(first['transcript'])
        with target.open('a') as handle:
            handle.write('{"type":"native-append"}\n')
        before = target.read_bytes()
        second = to_claude(**self.kw, apply=True)
        self.assertEqual(second['status'], 'already-converted')
        self.assertEqual(second['target_session_id'], first['target_session_id'])
        self.assertEqual(target.read_bytes(), before)

    def test_new_revision_creates_new_branch(self):
        first = to_claude(**self.kw, apply=True)
        with self.source.open('a') as handle:
            handle.write(json.dumps({'type': 'response_item', 'timestamp': AT, 'payload': {'type': 'message', 'role': 'user', 'content': '再检查一下'}}) + '\n')
        second = to_claude(**self.kw, apply=True)
        self.assertNotEqual(second['target_session_id'], first['target_session_id'])
        self.assertTrue(Path(first['transcript']).exists())

    def test_standalone_retry_cannot_restore_a_deleted_claude_target(self):
        first = to_claude(**self.kw, apply=True)
        target = Path(first['transcript'])
        target.unlink()
        with self.assertRaisesRegex(BridgeError, '之前的目标会话'):
            to_claude(**self.kw, apply=True)
        self.assertEqual(list(target.parent.glob('*.jsonl')), [])

    def test_project_mismatch_fails_before_write(self):
        other = self.root / 'other'
        other.mkdir()
        with self.assertRaisesRegex(BridgeError, '项目不匹配'):
            to_claude(**{**self.kw, 'project': other}, apply=True)
        self.assertFalse((self.root / '.claude').exists())

    def test_corrupt_jsonl_is_not_silently_skipped(self):
        with self.source.open('a') as handle:
            handle.write('{partial')
        with self.assertRaisesRegex(BridgeError, '损坏'):
            to_claude(**self.kw, apply=True)

    def test_typed_completed_items(self):
        dump_lines(self.source, [codex_fixture(self.project)[0]] + [
            {'type': 'event_msg', 'timestamp': AT, 'payload': {'type': 'item_completed', 'item': item}}
            for item in [{'type': 'UserMessage', 'id': 'u', 'content': [{'type': 'text', 'text': '新格式问题'}]},
                         {'type': 'AgentMessage', 'id': 'a', 'content': [{'type': 'Text', 'text': '新格式回答'}]}]])
        self.assertEqual([m.text for m in read_codex_file(self.source).messages], ['新格式问题', '新格式回答'])

    def test_paged_raw_file_is_rejected(self):
        with self.source.open('a') as handle:
            handle.write('{"type":"page_ref","payload":{}}\n')
        with self.assertRaisesRegex(BridgeError, '--thread'):
            read_codex_file(self.source)

    def test_mixed_raw_tools_do_not_hide_typed_messages(self):
        rows = codex_fixture(self.project)
        dump_lines(self.source, [rows[0], rows[4],
                                {'type': 'event_msg', 'timestamp': AT, 'payload': {'type': 'item_completed', 'item': {'type': 'UserMessage', 'id': 'u', 'content': [{'type': 'text', 'text': '混合历史问题'}]}}}])
        self.assertIn('混合历史问题', [m.text for m in read_codex_file(self.source).messages])

    def test_typed_projection_is_not_duplicated(self):
        rows = codex_fixture(self.project)
        rows.append({'type': 'event_msg', 'timestamp': AT, 'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'id': 'a', 'content': [{'type': 'Text', 'text': '已修复，测试通过。'}]}}})
        dump_lines(self.source, rows)
        self.assertEqual([m.text for m in read_codex_file(self.source).messages].count('已修复，测试通过。'), 1)

    def test_legacy_event_only_history_is_readable(self):
        rows = codex_fixture(self.project)
        dump_lines(self.source, [rows[0], rows[3], rows[-1]])
        self.assertEqual(len(read_codex_file(self.source).messages), 2)

    def test_repeated_legitimate_messages_are_preserved(self):
        rows = codex_fixture(self.project)
        rows += [rows[1], rows[2], rows[-2]]
        dump_lines(self.source, rows)
        texts = [m.text for m in read_codex_file(self.source).messages]
        self.assertEqual(texts.count('修复登录；保留中文路径'), 2)

    def test_running_thread_is_rejected(self):
        with self.assertRaisesRegex(BridgeError, '仍在运行'):
            read_codex_thread({'id': 'x', 'cwd': str(self.project), 'turns': [{'status': 'inProgress'}]})

    def test_claude_mixed_sessions_rejected(self):
        path = self.root / 'claude.jsonl'
        dump_lines(path, claude_fixture(self.project) + claude_fixture(self.project))
        with self.assertRaisesRegex(BridgeError, '多个 sessionId'):
            read_claude(path)

    def test_claude_conversion_accepts_subfolders_of_the_selected_workspace(self):
        path = self.root / 'claude.jsonl'
        worktree = self.project / '.claude' / 'worktrees' / 'selected'
        child = worktree / 'src'
        child.mkdir(parents=True)
        rows = claude_fixture(worktree)
        rows[-1]['cwd'] = str(child)
        dump_lines(path, rows)
        self.assertEqual(read_claude(path, project=worktree).cwd, str(worktree))

        for separate in (self.project, worktree.parent / 'another', child):
            if separate == child:
                (child / '.git').mkdir()
            with self.subTest(separate=separate):
                rows[-1]['cwd'] = str(separate)
                dump_lines(path, rows)
                with self.assertRaisesRegex(BridgeError, '超出本次接力范围'):
                    read_claude(path, project=worktree)

    def test_project_encoding(self):
        self.assertEqual(encoded_project('/Users/u/a b/中文_1'), '-Users-u-a-b----1')

    def test_existing_file_never_overwritten(self):
        path = self.root / 'target'
        create_once(path, b'old')
        with self.assertRaises(BridgeError):
            create_once(path, b'new')
        self.assertEqual(path.read_bytes(), b'old')

    def test_desktop_card_registration(self):
        template = self.root / 'registry/local_template.json'
        template.parent.mkdir()
        template.write_text(json.dumps({'sessionId': 'local_template', 'cliSessionId': 'original', 'cwd': '/wrong',
                                        'model': 'claude-sonnet-4-6', 'worktreePath': '/wrong-worktree',
                                        'permissionMode': 'bypassPermissions', 'error': 'old-error'}))
        with patch('session_bridge.service.desktop_is_running', return_value=False):
            report = to_claude(**self.kw, apply=True, template=template)
        card = json.loads(Path(report['desktop_card']).read_text())
        self.assertEqual(card['cliSessionId'], report['target_session_id'])
        self.assertEqual(card['cwd'], str(self.project))
        self.assertNotIn('worktreePath', card)
        self.assertEqual(card['permissionMode'], 'default')
        self.assertFalse(card['bypassChosenInApp'])
        self.assertNotIn('error', card)

    def test_desktop_live_cache_guard(self):
        template = self.root / 'local_template.json'
        template.write_text('{"sessionId":"local_template","cliSessionId":"original"}')
        with patch('session_bridge.service.desktop_is_running', return_value=True):
            with self.assertRaisesRegex(BridgeError, '退出 Claude Desktop'):
                to_claude(**self.kw, apply=True, template=template)
        self.assertFalse((self.root / '.claude').exists())

    def test_desktop_does_not_fall_back_to_another_account(self):
        support = self.root / 'support'
        card = support / 'claude-code-sessions/other/workspace/local_old.json'
        card.parent.mkdir(parents=True)
        card.write_text('{}')
        (support / 'config.json').write_text('{"lastKnownAccountUuid":"current"}')
        with self.assertRaisesRegex(BridgeError, '当前 Claude 账户'):
            desktop_template(support)

    def test_desktop_discovers_3p_variant(self):
        support = self.root / 'Application Support'
        variant = support / 'Claude-3p'
        card = variant / 'claude-code-sessions/account/workspace/local_one.json'
        card.parent.mkdir(parents=True)
        card.write_text('{"cwd":"/unrelated-project"}')
        (variant / 'config.json').write_text('{"lastKnownAccountUuid":"account"}')
        self.assertEqual(find_desktop_template(support_parent=support), card)

    def test_desktop_ambiguous_variants_need_explicit_path(self):
        support = self.root / 'Application Support'
        for name in ['Claude', 'Claude-3p']:
            variant = support / name
            card = variant / 'claude-code-sessions/account/workspace/local_one.json'
            card.parent.mkdir(parents=True)
            card.write_text('{}')
            (variant / 'config.json').write_text('{"lastKnownAccountUuid":"account"}')
        with self.assertRaisesRegex(BridgeError, '--desktop-support'):
            find_desktop_template(support_parent=support)

    def test_codex_preview_does_not_start_appserver(self):
        source = self.root / 'claude.jsonl'
        dump_lines(source, claude_fixture(self.project))
        with patch('session_bridge.service.AppServer') as server:
            report = to_codex(source=source, project=self.project, state_dir=self.root / 'state', codex_home=self.root / '.codex')
        server.assert_not_called()
        self.assertEqual(report['status'], 'preview')
        self.assertFalse((self.root / '.codex').exists())

    def test_list_only_selected_project_sessions(self):
        report = to_claude(**self.kw, apply=True)
        listed = list_sessions(project=self.project, claude_home=self.root / '.claude',
                               codex_home=self.root / '.codex', vendor='claude')
        self.assertEqual([s['session_id'] for s in listed['sessions']], [report['target_session_id']])
        self.assertEqual(listed['errors'], [])


class PaginationTests(unittest.TestCase):
    def test_all_pages_and_turn_attribution(self):
        rpc = object.__new__(AppServer)
        responses = [
            {'thread': {'id': 't', 'cwd': '/repo', 'historyMode': 'paginated'}},
            {'data': [{'id': 'one', 'status': 'completed'}], 'nextCursor': 'turns-next'},
            {'data': [{'id': 'two', 'status': 'completed'}], 'nextCursor': None},
            {'data': [{'turnId': 'one', 'item': {'type': 'userMessage', 'content': [{'type': 'text', 'text': '第一轮'}]}}], 'nextCursor': 'items-next'},
            {'data': [{'turnId': 'two', 'item': {'type': 'agentMessage', 'text': '第二轮'}}]},
        ]
        calls = []
        def call(method, params):
            calls.append((method, dict(params)))
            return responses.pop(0)
        rpc.call = call
        thread = rpc.read_thread('t')
        self.assertEqual(len(thread['turns']), 2)
        self.assertEqual(thread['turns'][1]['items'][0]['text'], '第二轮')
        self.assertEqual(calls[2][1]['cursor'], 'turns-next')
        self.assertEqual(calls[4][1]['cursor'], 'items-next')

    def test_cursor_loop_is_an_error(self):
        rpc = object.__new__(AppServer)
        rpc.call = lambda *_: {'data': [], 'nextCursor': 'same'}
        with self.assertRaisesRegex(BridgeError, '游标重复'):
            list(rpc.pages('test', {}))


if __name__ == '__main__':
    unittest.main()
