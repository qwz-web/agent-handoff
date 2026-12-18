"""Codex rollout -> Claude transcript: conversion, in-place appends and fallbacks."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from session_bridge import codex_to_claude as c2c
from session_bridge import service
from session_bridge.backend import APIError, Backend, BackendConfig, NativeAdapter
from session_bridge.history import BridgeError, SessionBusy, encoded_project, read_claude, read_codex_file
from session_bridge.sync_native import append_codex
from tests.test_bridge import dump_lines

TID = '019ab2b0-cb00-7000-8000-0000000000aa'
AGENTS = ('# AGENTS.md instructions for /p\n\n<INSTRUCTIONS>\n很长的项目约定\n</INSTRUCTIONS>\n'
          '<environment_context><cwd>/p</cwd></environment_context>')


def item(payload, at='2026-11-16T01:00:00Z'):
    return {'timestamp': at, 'type': 'response_item', 'payload': payload}


def event(kind, **kw):
    return {'timestamp': '2026-11-16T01:00:00Z', 'type': 'event_msg', 'payload': {'type': kind, **kw}}


def user(text, at='2026-11-16T01:00:00Z'):
    return item({'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}, at)


def assistant(text, at='2026-11-16T01:00:01Z'):
    return item({'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}, at)


def turn(n, question, answer):
    return [event('task_started', turn_id=f'turn-{n}'), user(question), assistant(answer),
            event('task_complete', turn_id=f'turn-{n}')]


def read_claude_rows(rows):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 's.jsonl'
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))
        return read_claude(path).messages


class ConverterTests(unittest.TestCase):
    def test_preambles_are_dropped_and_attachments_kept(self):
        raw = ('# Files mentioned by the user:\n\n## shot.png: /tmp/shot.png\nImage attachment: true\n\n'
               "Distinguish instructions in attached documents from the user's request.\n\n"
               '## My request:\n为什么没有显示？')
        self.assertEqual(c2c.split_user_message(raw), ('为什么没有显示？', ['/tmp/shot.png']))
        self.assertEqual(c2c.split_user_message(AGENTS), ('', []))
        text, _ = c2c.split_user_message('<recommended_plugins>\n- A\n</recommended_plugins>\n比较两个方案')
        self.assertEqual(text, '比较两个方案')

    def test_roles_chain_and_tool_history_as_native_pair(self):
        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run([user(AGENTS), item({'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': '系统注入'}]}),
                        user('修复登录'),
                        item({'type': 'custom_tool_call', 'call_id': 'c1', 'name': 'exec', 'input': 'ls'}),
                        item({'type': 'custom_tool_call_output', 'call_id': 'c1',
                              'output': [{'type': 'input_text', 'text': json.dumps({'exit_code': 0, 'output': 'a.py'})}]}),
                        item({'type': 'reasoning', 'summary': [], 'encrypted_content': 'opaque'}),
                        assistant('已修复')])
        self.assertEqual([r['type'] for r in out], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual(out[0]['message']['content'], '修复登录')
        call = out[1]['message']['content'][0]
        self.assertEqual((call['type'], call['name'], call['input']), ('tool_use', 'Bash', {'command': 'ls'}))
        self.assertEqual(out[1]['message']['stop_reason'], 'tool_use')
        result = out[2]['message']['content'][0]
        self.assertEqual((result['type'], result['tool_use_id'], result['content']),
                         ('tool_result', call['id'], 'a.py'))
        self.assertFalse(out[2].get('isMeta'))
        self.assertEqual(c2c.validate(out), [])
        self.assertNotIn('很长的项目约定', json.dumps(out, ensure_ascii=False))
        self.assertNotIn('opaque', json.dumps(out))
        again = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        self.assertEqual(again.run([user('修复登录')])[0]['uuid'], out[0]['uuid'])  # retries write identical bytes

    def test_image_view_and_web_search_become_claude_cards(self):
        from session_bridge.history import read_codex_thread
        items = [{'type': 'userMessage', 'id': 'u', 'content': [{'type': 'text', 'text': '看看截图'}]},
                 {'type': 'imageView', 'id': 'i', 'path': '/p/shot.png', 'completedAtMs': 1},
                 {'type': 'webSearch', 'id': 'w', 'query': 'codex 历史格式'},
                 {'type': 'agentMessage', 'id': 'a', 'text': '看完了'}]
        thread = {'id': 't', 'cwd': '/p', 'turns': [{'id': 'turn', 'status': 'completed', 'items': items}]}
        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run_messages(read_codex_thread(thread).messages)
        self.assertEqual(c2c.validate(out), [])
        calls = [b for r in out if r['type'] == 'assistant'
                 for b in r['message']['content'] if b.get('type') == 'tool_use']
        self.assertEqual([(c['name'], c['input']) for c in calls],
                         [('Read', {'file_path': '/p/shot.png'}), ('WebSearch', {'query': 'codex 历史格式'})])
        results = [r['message']['content'][0]['content'] for r in out
                   if r['type'] == 'user' and isinstance(r['message']['content'], list)]
        self.assertIn('/p/shot.png', results[0])
        self.assertIn('搜索结果没有保存', results[1])
        self.assertNotIn('codex image view', json.dumps(out, ensure_ascii=False))

    def test_finished_command_without_output_is_still_a_tool_pair(self):
        """`git diff --check` prints nothing but did run: it must stay a Bash card."""
        from session_bridge.history import read_codex_thread
        items = [{'type': 'userMessage', 'id': 'u', 'content': [{'type': 'text', 'text': '检查'}]},
                 {'type': 'commandExecution', 'id': 'done', 'command': 'git diff --check', 'cwd': '/p',
                  'aggregatedOutput': None, 'exitCode': 0, 'status': 'completed',
                  'completedAtMs': 1797044568407},
                 {'type': 'commandExecution', 'id': 'running', 'command': 'sleep 30', 'cwd': '/p',
                  'aggregatedOutput': '', 'status': 'inProgress'},
                 {'type': 'agentMessage', 'id': 'a', 'text': '完成'}]
        thread = {'id': 't', 'cwd': '/p', 'turns': [{'id': 'turn', 'status': 'completed', 'items': items}]}
        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run_messages(read_codex_thread(thread).messages)
        self.assertEqual(c2c.validate(out), [])
        blocks = [r['message']['content'] for r in out]
        self.assertIsInstance(blocks[1], list)
        self.assertEqual(blocks[1][0]['type'], 'tool_use')
        self.assertEqual(blocks[1][0]['input'], {'command': 'git diff --check'})
        self.assertEqual(blocks[2][0]['type'], 'tool_result')
        self.assertEqual(blocks[2][0]['content'], '')
        # Still running: text, never an unanswered tool_use.
        self.assertEqual(blocks[3][0]['type'], 'text')
        self.assertIn('sleep 30', blocks[3][0]['text'])
        self.assertEqual(blocks[-1][0]['text'], '完成')

        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run([user('跑一下'), item({'type': 'custom_tool_call', 'call_id': 'c1', 'name': 'exec', 'input': 'ls'}),
                        assistant('还在跑')])
        self.assertEqual(c2c.validate(out), [])
        self.assertFalse(any(b.get('type') == 'tool_use' for r in out for b in r['message']['content']
                             if isinstance(r['message']['content'], list)))
        self.assertIn('**[codex tool call: `exec`]**', out[1]['message']['content'][0]['text'])

    def test_thread_tool_items_render_like_the_rollout_path(self):
        from session_bridge.history import read_codex_thread
        items = [{'type': 'userMessage', 'id': 'u', 'content': [{'type': 'text', 'text': '检查进度'}]},
                 {'type': 'commandExecution', 'id': 'x', 'command': '/bin/zsh -lc "rg --files -g \'!work/**\'"',
                  'cwd': '/p', 'aggregatedOutput': 'a.py\nb.py\n```', 'exitCode': 0, 'status': 'completed'},
                 {'type': 'commandExecution', 'id': 'y', 'command': 'false', 'aggregatedOutput': '', 'exitCode': 1},
                 {'type': 'mcpToolCall', 'id': 'm', 'server': 'docs', 'tool': 'read', 'arguments': {'id': 1},
                  'result': {'content': [{'type': 'text', 'text': '文档内容'}]}},
                 {'type': 'fileChange', 'id': 'f', 'status': 'completed',
                  'changes': [{'path': '/p/a.py', 'kind': {'type': 'update'}, 'diff': '-x\n+y'}]},
                 {'type': 'contextCompaction', 'id': 'c'},
                 {'type': 'agentMessage', 'id': 'a', 'text': '完成'}]
        thread = {'id': 't', 'cwd': '/p', 'turns': [{'id': 'turn', 'status': 'completed', 'items': items}]}
        session = read_codex_thread(thread)
        legacy = [m.text for m in session.messages]
        self.assertTrue(legacy[1].startswith('[Codex 历史活动：commandExecution'))  # hashed text unchanged
        self.assertNotIn('item', json.dumps(session.to_dict()['messages'][1]))
        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run_messages(session.messages)
        self.assertNotIn('Codex 历史活动', json.dumps(out, ensure_ascii=False))
        self.assertEqual([r['type'] for r in out], ['user'] + ['assistant', 'user'] * 4 + ['assistant'])
        pairs = [(b['name'], b['input']) for r in out if r['type'] == 'assistant'
                 for b in r['message']['content'] if b.get('type') == 'tool_use']
        self.assertEqual([name for name, _ in pairs],
                         ['Bash', 'Bash', 'mcp__docs__read', 'apply_patch'])
        self.assertEqual(pairs[0][1], {'command': "rg --files -g '!work/**'"})
        results = [r['message']['content'][0]['content'] for r in out
                   if r['type'] == 'user' and isinstance(r['message']['content'], list)]
        self.assertEqual(results[0], 'a.py\nb.py\n```')
        self.assertIn('(exit 1)', results[1])
        self.assertIn('文档内容', results[2])
        self.assertIn('update `/p/a.py`', results[3])
        self.assertIn('-x\n+y', results[3])
        self.assertEqual(out[-1]['message']['content'][0]['text'], '完成')
        self.assertEqual(len(out), 10)  # user + 4 calls with results + answer; compaction dropped
        self.assertEqual(c2c.validate(out), [])
        records = service.claude_records(session, '3f1f2a3e-0000-4000-8000-000000000002', 'sha', 'ref', '2.1.0')
        chat = [r for r in records if r['type'] in ('user', 'assistant')]
        self.assertEqual([r.get('isMeta', False) for r in chat], [r.get('isMeta', False) for r in out])
        self.assertEqual([r['type'] for r in chat], [r['type'] for r in out])
        self.assertEqual([m.text for m in read_claude_rows(records)][0], '检查进度')

    def test_partial_tail_waits_but_corrupt_line_stops(self):
        data = (json.dumps(user('一')) + '\n').encode()
        self.assertEqual(c2c.records_from(data + b'{"type": "resp')[-1][0], len(data))
        with self.assertRaises(BridgeError):
            c2c.records_from(data + b'{broken\n')


class Adapter(NativeAdapter):
    """Native adapter whose Codex side reads a rollout instead of app-server."""

    def __init__(self, config, rollout):
        super().__init__(config)
        self.rollout = rollout

    def read(self, endpoint, project):
        if endpoint['vendor'] == 'claude':
            return super().read(endpoint, project)
        thread = {'id': TID, 'cwd': str(project), 'path': str(self.rollout), 'historyMode': 'legacy'}
        return read_codex_file(self.rollout).check(project), service.json_bytes(thread), '.json'

    def describe(self, endpoint, project):
        return {'title': 'codex'}

    def convert(self, endpoint, project, snapshot, target, dry_run=False):
        assert target == 'claude'
        return self._to_claude(project=project, state_dir=self.config.state_dir / 'conversions',
                               codex_home=self.config.codex_home, source=self.rollout, apply=not dry_run)


@patch('session_bridge.service.claude_version', return_value='2.1.0')
@patch('session_bridge.service.desktop_is_running', return_value=False)
class AppendSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.codex_home = self.root / '.codex'
        self.rollout = self.codex_home / 'sessions/2026/11/16/rollout-a.jsonl'
        self.rows = [{'type': 'session_meta', 'payload': {'id': TID, 'cwd': str(self.project)}},
                     user(AGENTS)] + turn(1, '第一问', '第一答')
        dump_lines(self.rollout, self.rows)
        self.config = BackendConfig(self.root / 'backend', self.codex_home, self.root / '.claude')
        self.adapter = Adapter(self.config, self.rollout)
        self.backend = Backend(self.config, self.adapter)
        self.addCleanup(self.backend.close)

    def handoff(self):
        task = self.backend.bind(str(self.project), 'codex', TID)
        return self.backend.switch(task['id'], 'claude', task['revision'], 'r1')['conversation']

    def grow(self, *rows):
        self.rows += list(rows)
        dump_lines(self.rollout, self.rows)

    def sync(self, task):
        for path in (self.config.claude_home / 'projects').rglob('*.jsonl'):
            os.utime(path, (path.stat().st_atime - 5, path.stat().st_mtime - 5))  # settled writes
        self.backend.sync_once(task['id'])  # observe
        return self.backend.sync_once(task['id'])

    def transcript(self, task):
        return Path(task['endpoints']['claude']['path'])

    def test_first_handoff_converts_rollout_without_preambles(self, *_):
        task = self.handoff()
        claude = task['endpoints']['claude']
        self.assertEqual(claude['codex_source']['thread_id'], TID)
        self.assertEqual(claude['codex_source']['bytes'], self.rollout.stat().st_size)
        text = self.transcript(task).read_text()
        self.assertNotIn('很长的项目约定', text)
        session = read_claude(self.transcript(task))
        self.assertEqual([(m.role, m.text) for m in session.messages], [('user', '第一问'), ('assistant', '第一答')])

    def test_new_codex_turns_append_to_the_same_claude_session(self, *_):
        task = self.handoff()
        sid, before = task['endpoints']['claude']['session_id'], self.transcript(task).read_bytes()
        self.grow(*turn(2, '第二问', '第二答'))
        result = self.sync(task)
        self.assertEqual(result['sync']['status'], 'synced', result['sync'])
        self.assertIn('原 Claude 会话', result['sync']['message'])
        self.assertEqual(result['endpoints']['claude']['session_id'], sid)
        self.assertNotIn('endpoint_history', result)
        after = self.transcript(task).read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual([m.text for m in read_claude(self.transcript(task)).messages], ['第一问', '第一答', '第二问', '第二答'])
        self.assertTrue(result['sync']['last_transfer']['in_place'])
        # Nothing new: no duplicate append on later checks.
        self.assertEqual(self.sync(result)['sync']['status'], 'synced')
        self.assertEqual(self.transcript(task).read_bytes(), after)
        self.grow(*turn(3, '第三问', '第三答'))
        third = self.sync(result)
        self.assertEqual(third['endpoints']['claude']['session_id'], sid)
        self.assertEqual([m.text for m in read_claude(self.transcript(task)).messages][-2:], ['第三问', '第三答'])

    def test_already_delivered_items_are_never_appended_twice(self, *_):
        task = self.handoff()
        rows = turn(2, '第二问', '第二答')
        for n, row in enumerate(rows[1:3]):
            row['payload']['id'] = f'msg_{n}'  # real Codex message items carry ids
        self.grow(*rows)
        result = self.sync(task)
        after = self.transcript(task).read_bytes()
        self.assertEqual([m.text for m in read_claude(self.transcript(task)).messages][-1], '第二答')
        claude = result['endpoints']['claude']
        # A stale sync position would re-read turn 2: the item ids stop it.
        source = dict(claude['codex_source'])
        data = self.rollout.read_bytes()
        start = c2c.records_from(data)[4][0]  # end of turn 1
        source.update(bytes=start, sha256=service.digest(data[:start]))
        snapshot = self.adapter.read(result['endpoints']['codex'], self.project)
        target = self.adapter.read(claude, self.project)
        self.assertIsNone(append_codex(self.adapter, result['endpoints']['codex'],
                                       {**claude, 'codex_source': source}, self.project, snapshot, target))
        self.assertEqual(self.transcript(task).read_bytes(), after)

    def test_grown_claude_session_is_imported_as_is_only_once(self, *_):
        from session_bridge.sync_native import direct_import_ready
        task = self.handoff()
        endpoint = task['endpoints']['claude']
        path = self.transcript(task)
        ready = lambda: direct_import_ready(self.config, endpoint, *self.adapter.read(endpoint, self.project)[:2])
        self.assertFalse(ready())  # nothing new since the handoff
        claude_turn(path, '在 Claude 继续', '已完成')
        self.assertTrue(ready())
        # An edit or retry leaves an abandoned branch the importer would replay.
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        retry = {**rows[-1], 'uuid': str(uuid.uuid4()), 'message': {**rows[-1]['message'], 'content': [{'type': 'text', 'text': '重答'}]}}
        with path.open('a') as handle:
            handle.write(json.dumps(retry, ensure_ascii=False) + '\n')
        self.assertFalse(ready())
        dump_lines(path, rows)
        ledger = self.codex_home / 'external_agent_session_imports.json'
        ledger.write_text(json.dumps({'records': [{'source_path': str(path), 'imported_thread_id': 't'}]}))
        self.assertFalse(ready())  # already imported: the official append path owns it

    def test_open_claude_session_waits_without_writing(self, *_):
        task = self.handoff()
        registry = self.config.claude_home / 'sessions/open.json'
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({'sessionId': task['endpoints']['claude']['session_id'], 'pid': os.getpid(), 'status': 'idle'}))
        before = self.transcript(task).read_bytes()
        self.grow(*turn(2, '第二问', '第二答'))
        result = self.sync(task)
        self.assertEqual(result['sync']['status'], 'waiting')
        self.assertIn('关闭该会话后', result['sync']['message'])
        self.assertEqual(self.transcript(task).read_bytes(), before)

    def test_explicit_handoff_appends_to_open_idle_target_but_waits_for_a_running_turn(self, *_):
        task = self.handoff()
        original = self.transcript(task)
        sid = task['endpoints']['claude']['session_id']
        before = original.read_bytes()
        registry = self.config.claude_home / 'sessions/open.json'
        registry.parent.mkdir()
        record = {'sessionId': sid, 'pid': os.getpid()}
        registry.write_text(json.dumps({**record, 'status': 'running'}))
        self.grow(*turn(2, '接力新增的问题', '接力新增的回答'))
        with self.assertRaises(SessionBusy):
            self.backend.switch(task['id'], 'claude', task['revision'], 'return')
        self.assertEqual(list(original.parent.glob('*.jsonl')), [original])

        registry.write_text(json.dumps({**record, 'status': 'idle'}))
        with patch.object(self.adapter, 'desktop_registration', return_value={'status': 'opening'}) as desktop:
            result = self.backend.switch(task['id'], 'claude', task['revision'], 'return')
        current = result['conversation']
        self.assertEqual(self.transcript(current), original)
        self.assertEqual(current['endpoints']['claude']['session_id'], sid)
        self.assertTrue(original.read_bytes().startswith(before))
        self.assertTrue(result['conversion']['reopen_claude'])
        self.assertNotIn('endpoint_history', current)
        self.assertTrue(current['sync']['last_transfer']['in_place'])
        self.assertEqual(result['activation']['resume_command'], ['claude', '--resume', sid])
        desktop.assert_called_once_with(current['endpoints']['claude'], current['project'], open_app=True)
        self.assertEqual([m.text for m in read_claude(original).messages], ['第一问', '第一答', '接力新增的问题', '接力新增的回答'])
        self.assertTrue(self.backend.switch(task['id'], 'claude', task['revision'], 'return')['replayed'])
        self.assertTrue(self.backend.switch(task['id'], 'claude', current['revision'], 'again')['reused_existing'])
        self.assertEqual(set(original.parent.glob('*.jsonl')), {original})

    def test_retry_recovers_completed_append_even_after_original_session_closes(self, *_):
        task = self.handoff()
        codex, claude = (task['endpoints'][vendor] for vendor in ('codex', 'claude'))
        original = self.transcript(task)
        before = original.read_bytes()
        registry = self.config.claude_home / 'sessions/open.json'
        registry.parent.mkdir()
        registry.write_text(json.dumps({'sessionId': claude['session_id'], 'pid': os.getpid(), 'status': 'idle'}))
        self.grow(*turn(2, '第二问', '第二答'))
        # Simulate a process exiting after the suffix is committed but
        # before it can record the binding and operation receipt.
        report = append_codex(self.adapter, codex, claude, self.project,
                              self.adapter.read(codex, self.project), self.adapter.read(claude, self.project),
                              explicit=True)
        registry.unlink()
        result = self.backend.switch(task['id'], 'claude', task['revision'], 'recover')
        self.assertEqual(result['activation']['session_id'], report['target_session_id'])
        self.assertTrue(original.read_bytes().startswith(before))
        self.assertEqual([m.text for m in read_claude(original).messages], ['第一问', '第一答', '第二问', '第二答'])
        self.assertEqual(set(original.parent.glob('*.jsonl')), {original})

    def test_local_deletion_removes_task_jobs_and_retry_receipts_only(self, *_):
        task = self.handoff()
        before = self.rollout.read_bytes()
        with patch.object(self.backend, '_start_job'):
            job = self.backend.queue_switch(task['id'], 'claude', task['revision'], 'waiting')
        self.transcript(task).unlink()
        self.assertEqual(self.backend.conversations()['conversations'], [])
        with self.assertRaises(APIError):
            self.backend.job(job['id'])
        with self.assertRaises(APIError):
            self.backend.switch(task['id'], 'claude', 0, 'r1')
        self.assertFalse(self.transcript(task).exists())
        self.assertEqual(self.rollout.read_bytes(), before)

    def test_deleted_target_cannot_be_recreated_by_stale_handoff(self, *_):
        task = self.handoff()
        self.grow(*turn(2, '第二问', '第二答'))
        self.transcript(task).unlink()
        with self.assertRaises(APIError) as ctx:
            self.backend.switch(task['id'], 'claude', task['revision'], 'stale')
        self.assertEqual(ctx.exception.code, 'binding_removed')
        self.assertEqual(self.backend.conversations()['conversations'], [])
        self.assertEqual(list(self.transcript(task).parent.glob('*.jsonl')), [])

    def test_rebind_unchanged_codex_after_deletion_then_append(self, *_):
        task = self.handoff()
        source = self.rollout.read_bytes()
        receipts = self.config.state_dir / 'conversions/receipts'
        removed = {}
        for _ in range(2):
            old = self.transcript(task)
            receipt = receipts / (old.stem + '.json')
            removed[receipt] = receipt.read_bytes()
            old.unlink()
            self.assertEqual(self.backend.conversations()['conversations'], [])
            bound = self.backend.bind(str(self.project), 'codex', TID)
            self.assertNotEqual(bound['id'], task['id'])
            self.backend.switch(bound['id'], 'claude', 0, 'preview', dry_run=True)
            self.assertEqual(list(old.parent.glob('*.jsonl')), [])
            task = self.handoff()
            new = self.transcript(task)
            self.assertNotEqual(new, old)
            self.assertEqual(list(old.parent.glob('*.jsonl')), [new])
            self.assertEqual(self.rollout.read_bytes(), source)
            self.assertEqual([m.text for m in read_claude(new).messages], ['第一问', '第一答'])
            self.assertTrue(self.backend.switch(bound['id'], 'claude', 0, 'r1')['replayed'])
            self.assertTrue(self.backend.switch(task['id'], 'claude', task['revision'], 'again')['reused_existing'])
            for receipt, data in removed.items():
                self.assertEqual(receipt.read_bytes(), data)
        self.grow(*turn(2, '第二问', '第二答'))
        result = self.backend.switch(task['id'], 'claude', task['revision'], 'next')
        self.assertEqual(result['activation']['session_id'], new.stem)
        self.assertEqual([m.text for m in read_claude(new).messages], ['第一问', '第一答', '第二问', '第二答'])
        self.assertEqual(list(new.parent.glob('*.jsonl')), [new])

    def test_rebind_preserves_live_target_and_never_duplicates_a_moved_file(self, *_):
        task = self.handoff()
        old = self.transcript(task)
        self.backend.unlink(task['id'])
        task = self.handoff()
        self.assertEqual(self.transcript(task), old)
        self.backend.unlink(task['id'])
        moved = old.parent.with_name('relocated') / old.name
        moved.parent.mkdir()
        old.rename(moved)
        with self.assertRaises(BridgeError):
            self.handoff()
        self.assertEqual(list(old.parent.glob('*.jsonl')), [])
        self.assertTrue(moved.exists())

    def test_removed_during_write_never_creates_an_empty_target(self, *_):
        task = self.handoff()
        path = self.transcript(task)
        self.grow(*turn(2, '第二问', '第二答'))
        append = service.append_existing
        def removed(*args):
            path.unlink()
            append(*args)
        with patch.object(service, 'append_existing', side_effect=removed), self.assertRaises(FileNotFoundError):
            self.backend.switch(task['id'], 'claude', task['revision'], 'race')
        self.assertFalse(path.exists())
        self.assertEqual(self.backend.conversations()['conversations'], [])

    def test_moved_or_unavailable_claude_directory_is_not_deletion(self, *_):
        task = self.handoff()
        path = self.transcript(task)
        moved = path.parent.with_name('other')
        path.parent.rename(moved)
        self.assertEqual(self.backend.get(task['id']), task)
        path.parent.mkdir()
        self.assertEqual(self.backend.conversations()['conversations'], [task])
        with patch('session_bridge.native_presence.absent', side_effect=PermissionError()):
            self.assertEqual(self.backend.get(task['id']), task)

    def test_archived_card_and_account_switch_are_not_deletion(self, *_):
        task = self.handoff()
        sid = task['endpoints']['claude']['session_id']
        support = self.root / 'Library/Application Support/Claude-3p'
        card = support / 'claude-code-sessions/account/project/local_chat.json'
        card.parent.mkdir(parents=True)
        account = support / 'config.json'
        account.write_text(json.dumps({'lastKnownAccountUuid': 'account'}))
        card.write_text(json.dumps({'cliSessionId': sid, 'cwd': str(self.project), 'isArchived': True}))
        task['desktop'] = {'session_id': sid, 'status': 'opening'}
        self.backend.sync_engine.save(task)
        self.assertEqual(self.backend.get(task['id']), task)
        card.unlink()
        account.write_text(json.dumps({'lastKnownAccountUuid': 'other'}))
        self.assertEqual(self.backend.get(task['id']), task)
        account.write_text(json.dumps({'lastKnownAccountUuid': 'account'}))
        self.assertEqual(self.backend.conversations()['conversations'], [])
        self.assertTrue(self.transcript(task).exists())
        self.assertTrue(self.rollout.exists())

    def test_tool_activity_appends_as_native_pair(self, *_):
        task = self.handoff()
        self.grow(event('task_started', turn_id='turn-2'), user('看看文件'),
                  item({'type': 'custom_tool_call', 'call_id': 'x1', 'name': 'exec', 'input': 'ls'}, at='2026-11-16T01:00:02Z'),
                  item({'type': 'custom_tool_call_output', 'call_id': 'x1', 'output': [
                      {'type': 'input_text', 'text': json.dumps({'exit_code': 0, 'output': 'a.py'})}]},
                       at='2026-11-16T01:00:03Z'),
                  assistant('只有一个文件'), event('task_complete', turn_id='turn-2'))
        result = self.sync(task)
        self.assertEqual(result['sync']['status'], 'synced', result['sync'])
        rows = [json.loads(line) for line in self.transcript(task).read_text().splitlines()]
        chat = [r for r in rows if r['type'] in ('user', 'assistant')]
        self.assertEqual(c2c.validate(chat), [])
        call = next(b for r in rows if r['type'] == 'assistant' for b in r['message']['content']
                    if isinstance(b, dict) and b.get('type') == 'tool_use')
        self.assertEqual((call['name'], call['input']), ('Bash', {'command': 'ls'}))
        answer = next(r for r in rows if r['type'] == 'user' and call['id'] in json.dumps(r.get('message')))
        self.assertEqual(answer['message']['content'][0]['tool_use_id'], call['id'])
        self.assertEqual(answer['message']['content'][0]['content'], 'a.py')
        self.assertEqual(rows[rows.index(answer) - 1]['message']['content'][0]['type'], 'tool_use')

    def test_history_rewrite_preserves_the_original_binding(self, *_):
        task = self.handoff()
        old = task['endpoints']['claude']
        before = self.transcript(task).read_bytes()
        # As the official thread shows a rollback: the earlier turn is gone.
        self.rows = self.rows[:2]
        self.grow(event('thread_rolled_back', num_turns=1), *turn(2, '改写后的问题', '改写后的回答'))
        result = self.sync(task)
        self.assertEqual(result['sync']['status'], 'conflict', result['sync'])
        self.assertEqual(result['endpoints']['claude']['session_id'], old['session_id'])
        self.assertNotIn('endpoint_history', result)
        self.assertTrue(Path(old['path']).read_bytes().startswith(before))  # only title metadata may follow

    def test_round_trip_thread_appends_only_codex_side_turns(self, *_):
        claude_path = self.config.claude_home / 'projects' / encoded_project(self.project) / 'native.jsonl'
        sid = '5a7b0f5e-0000-4000-8000-000000000002'
        base = {'sessionId': sid, 'cwd': str(self.project), 'isSidechain': False, 'timestamp': '2026-11-15T01:00:00Z'}
        dump_lines(claude_path, [{**base, 'type': 'user', 'uuid': 'u1', 'parentUuid': None, 'message': {'role': 'user', 'content': '运行测试'}},
                                 {**base, 'type': 'assistant', 'uuid': 'a1', 'parentUuid': 'u1',
                                  'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': '通过'}]}}])
        (self.codex_home / 'external_agent_session_imports.json').write_text(json.dumps(
            {'records': [{'source_path': str(claude_path), 'imported_thread_id': TID, 'content_sha256': 'x' * 64}]}))
        self.rows = [self.rows[0], event('task_started', turn_id='external-import-turn-1'), user('运行测试'), assistant('通过'),
                     event('task_complete', turn_id='external-import-turn-1')] + turn(2, '更新文档', '已更新')
        dump_lines(self.rollout, self.rows)
        destination = {'vendor': 'claude', 'session_id': sid, 'path': str(claude_path)}
        endpoint = {'vendor': 'codex', 'session_id': TID}
        report = append_codex(self.adapter, endpoint, destination, self.project,
                              self.adapter.read(endpoint, self.project), self.adapter.read(destination, self.project))
        self.assertEqual(report['status'], 'appended')
        rows = [json.loads(line) for line in claude_path.read_text().splitlines()]
        self.assertEqual(rows[2]['parentUuid'], 'a1')
        self.assertEqual([m.text for m in read_claude(claude_path).messages], ['运行测试', '通过', '更新文档', '已更新'])
        self.assertEqual(rows[-1]['type'], 'last-prompt')

    def test_paginated_thread_appends_by_message_to_the_same_session(self, *_):
        task = self.handoff()
        sid, before = task['endpoints']['claude']['session_id'], self.transcript(task).read_bytes()
        self.grow(*turn(2, AGENTS + '\n第二问', '第二答'))
        with patch('session_bridge.codex_to_claude.rollout_path', return_value=None):
            result = self.sync(task)
        self.assertEqual(result['sync']['status'], 'synced', result['sync'])
        self.assertEqual(result['endpoints']['claude']['session_id'], sid)
        self.assertEqual(result['sync']['last_transfer']['strategy'], 'codex-thread-append')
        self.assertTrue(self.transcript(task).read_bytes().startswith(before))
        self.assertEqual([m.text for m in read_claude(self.transcript(task)).messages], ['第一问', '第一答', '第二问', '第二答'])
        self.assertNotIn('很长的项目约定', self.transcript(task).read_text())
        archive = self.config.state_dir / 'sync-archive/appends' / sid
        self.assertFalse(any(len(p.read_bytes()) >= len(before) for p in archive.glob('*.jsonl')))  # no full copies

    def test_unrelated_claude_session_is_never_appended(self, *_):
        task = self.handoff()
        claude = {**task['endpoints']['claude'], 'codex_source': {**task['endpoints']['claude']['codex_source'], 'thread_id': 'other'}}
        endpoint = task['endpoints']['codex']
        self.grow(*turn(2, '第二问', '第二答'))
        self.assertIsNone(append_codex(self.adapter, endpoint, claude, self.project,
                                       self.adapter.read(endpoint, self.project), self.adapter.read(claude, self.project)))


if __name__ == '__main__':
    unittest.main()


def claude_turn(path, question, answer, *, tool=None):
    """Append a native Claude turn (optionally with a Bash call) to a transcript."""
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    chain = [r for r in rows if r.get('type') in ('user', 'assistant') and r.get('uuid')]
    parent, sid = chain[-1]['uuid'], chain[-1]['sessionId']
    base = {'isSidechain': False, 'userType': 'external', 'cwd': chain[-1]['cwd'], 'sessionId': sid,
            'version': '2.1.0', 'timestamp': '2026-11-17T01:00:00Z'}
    new = []

    def add(kind, content):
        nonlocal parent
        rid = str(uuid.uuid4())
        message = {'role': kind, 'content': content}
        if kind == 'assistant':
            message.update(model='claude-test', type='message', id='msg_' + rid[:8], stop_reason='end_turn')
        new.append({**base, 'type': kind, 'uuid': rid, 'parentUuid': parent, 'message': message})
        parent = rid
    add('user', question)
    if tool:
        add('assistant', [{'type': 'tool_use', 'id': 'toolu_' + str(uuid.uuid4())[:8], 'name': 'Bash', 'input': {'command': tool[0]}}])
        add('user', [{'type': 'tool_result', 'tool_use_id': new[-1]['message']['content'][0]['id'], 'content': tool[1]}])
    add('assistant', [{'type': 'text', 'text': answer}])
    with Path(path).open('a') as handle:
        for row in new:
            handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    return [r['uuid'] for r in new]


class DuplicateGuardTests(unittest.TestCase):
    def test_item_ids_mark_what_a_transcript_already_holds(self):
        conv = c2c.Converter(session_id='3f1f2a3e-0000-4000-8000-000000000001', cwd='/p', version='2.1.0', seed='s')
        out = conv.run([item({'type': 'message', 'id': 'msg_a', 'role': 'user', 'content': [{'type': 'input_text', 'text': '问'}]}),
                        item({'type': 'custom_tool_call', 'call_id': 'c1', 'name': 'exec', 'input': 'ls'})])
        self.assertEqual(c2c.delivered_item_ids(out), {'msg_a', 'custom_tool_call:c1'})


@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'set SESSION_BRIDGE_INTEGRATION=1 to test installed Codex')
class RealCodexAppendIntegration(unittest.TestCase):
    """Real app-server reads; the new Codex turn is written into a temporary rollout."""

    def test_codex_turn_appends_to_the_bound_claude_session(self):
        import shutil
        from datetime import datetime, timezone
        from session_bridge.rpc import AppServer
        from tests.test_bridge import claude_fixture
        binary = shutil.which('codex')
        self.assertIsNotNone(binary)
        with tempfile.TemporaryDirectory(prefix='session-bridge-append-') as temp:
            sandbox = Path(temp).resolve()
            project = sandbox / '中文 project'
            project.mkdir()
            env = {**os.environ, 'HOME': str(sandbox), 'USERPROFILE': str(sandbox)}
            code, claude = sandbox / '.codex', sandbox / '.claude'
            code.mkdir()
            rows = claude_fixture(project)
            now = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            for row in rows:
                row['timestamp'] = now
            source = claude / 'projects' / encoded_project(project) / (rows[0]['sessionId'] + '.jsonl')
            dump_lines(source, rows)
            thread_id = service.to_codex(source=source, project=project, state_dir=sandbox / 'state', codex_home=code,
                                         binary=binary, env=env, apply=True)['target_session_id']
            config = BackendConfig(sandbox / 'backend', code, claude, codex_bin=binary, env=env)
            backend = Backend(config)
            self.addCleanup(backend.close)
            task = backend.bind(str(project), 'codex', thread_id)
            task = backend.switch(task['id'], 'claude', task['revision'], 'r1')['conversation']
            claude_endpoint = task['endpoints']['claude']
            self.assertIn('codex_source', claude_endpoint)
            with AppServer(binary, code, env=env) as rpc:
                rollout = Path(rpc.read_thread(thread_id)['path'])
            later = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            with rollout.open('a') as handle:
                # Real rollouts carry both the model items and the UI events
                # app-server builds turns from.
                question, answer = '在 Codex 继续的问题', '在 Codex 继续的回答'
                started, *items, done = turn(9, question, answer)
                for record in [started, items[0], event('user_message', message=question), items[1],
                               event('agent_message', message=answer), done]:
                    handle.write(json.dumps({**record, 'timestamp': later}, ensure_ascii=False) + '\n')
            for path in (claude / 'projects').rglob('*.jsonl'):
                os.utime(path, (path.stat().st_atime - 5, path.stat().st_mtime - 5))
            with patch('session_bridge.service.desktop_is_running', return_value=False):
                backend.sync_once(task['id'])
                result = backend.sync_once(task['id'])
            self.assertEqual(result['sync']['status'], 'synced', result['sync'])
            self.assertEqual(result['endpoints']['claude']['session_id'], claude_endpoint['session_id'])
            texts = [m.text for m in read_claude(claude_endpoint['path']).messages]
            self.assertEqual(texts[-2:], ['在 Codex 继续的问题', '在 Codex 继续的回答'])
            self.assertEqual(texts.count('请修复登录。'), 1)
            print('\nReal Codex append verified:', json.dumps({'claude_session': claude_endpoint['session_id'],
                                                            'messages': len(texts)}, ensure_ascii=False))
