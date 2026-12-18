import copy
import io
import json
import re
from pathlib import Path
import tempfile
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from session_bridge.backend import APIError, Backend, BackendConfig, NativeAdapter
from session_bridge.history import BridgeError, Message, Session, SessionBusy, WriterBusy
from session_bridge.rpc import AppServer
from session_bridge.http_server import make_server, browser_token, valid_browser_token
from session_bridge.mcp_server import MCPServer, serve as serve_mcp
from session_bridge.client import BridgeClient
from session_bridge import cli, service


class FakeAdapter:
    def __init__(self, project):
        self.project = project
        self.data = {('codex', 'original'): Session('codex', 'original', str(project),
                    [Message('user', '修复登录', '2026-11-14T01:00:00Z'),
                     Message('assistant', '已完成', '2026-11-14T01:00:01Z')], title='登录任务')}
        self.convert_count = 0
        self.append_count = 0
        self.busy = False

    def endpoint(self, vendor, session_id, project):
        return {'vendor': vendor, 'session_id': session_id}

    def read(self, endpoint, project):
        if self.busy:
            raise SessionBusy('源会话仍在运行')
        session = copy.deepcopy(self.data[(endpoint['vendor'], endpoint['session_id'])])
        session.check(project)
        return session, json.dumps(session.to_dict(), ensure_ascii=False).encode(), '.json'

    def describe(self, endpoint, project):
        return {'title': '正在运行的任务'}

    def sessions(self, project, vendor, scope='project', project_paths=None, allow_missing_project=False):
        paths = set(project_paths or [str(project)])
        return {'sessions': [{'source': v, 'session_id': sid, 'cwd': session.cwd, 'project_root': session.cwd,
                              'matches_project': session.cwd in paths}
                             for (v, sid), session in self.data.items() if vendor in ('both', v)
                             and (scope == 'recent' or session.cwd in paths)], 'scope': scope}

    def convert(self, source, project, snapshot, target, dry_run=False):
        if dry_run:
            return {'status': 'preview'}
        self.convert_count += 1
        session = copy.deepcopy(snapshot[0])
        session.source, session.session_id = target, f'{target}-converted-{self.convert_count}'
        self.data[(target, session.session_id)] = session
        return {'status': 'created', 'target_session_id': session.session_id, 'desktop_card': None}

    def sync_append(self, source, destination, project, snapshot, target_snapshot, *, explicit=False):
        offset = service.prefix_length(snapshot[0].messages, source['baseline_hash'])
        target = destination['vendor']
        sid = destination['session_id']
        self.append_count += 1
        self.data[(target, sid)].messages.extend(copy.deepcopy(snapshot[0].messages[offset:]))
        return {'status': 'appended', 'target_session_id': sid, 'resume_command': [target, 'resume', sid]}

    def append(self, endpoint, text):
        self.data[(endpoint['vendor'], endpoint['session_id'])].messages.append(Message('user', text, '2026-11-14T01:00:02Z'))


class BackendFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.config = BackendConfig(self.root / 'backend', self.root / '.codex', self.root / '.claude')
        self.adapter = FakeAdapter(self.root)
        self.backend = Backend(self.config, self.adapter)
        self.addCleanup(self.backend.close)

    def bind(self):
        return self.backend.bind(str(self.root), 'codex', 'original')

    def switch(self, binding, target, request_id='request-1', **kwargs):
        return self.backend.switch(binding['id'], target, binding['revision'], request_id, **kwargs)

    def wait_job(self, job_id):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            job = self.backend.job(job_id)
            if job['status'] in ('succeeded', 'failed'):
                return job
            time.sleep(0.02)
        self.fail('background job timed out')

class BackendTests(BackendFixture):
    def test_native_history_can_be_compared_without_creating_a_task(self):
        result = self.backend.session_history(str(self.root), 'codex', 'original', limit=1)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['next_offset'], 1)
        self.assertEqual(result['history']['messages'][0]['text'], '修复登录')
        more = self.backend.session_history(str(self.root), 'codex', 'original', offset=1, limit=1)
        self.assertEqual(more['history']['messages'][0]['role'], 'assistant')
        self.assertEqual(more['source_hash'], result['source_hash'])
        self.assertIsNone(more['next_offset'])
        self.assertEqual(self.backend.conversations()['conversations'], [])
        self.assertEqual(self.adapter.convert_count, 0)

    def test_native_history_focuses_on_dialogue_without_changing_conversion_history(self):
        original = self.adapter.data[('codex', 'original')]
        original.messages.append(Message('assistant', '工具历史', '2026-11-14T01:00:02Z', kind='tool_history'))
        result = self.backend.session_history(str(self.root), 'codex', 'original')
        self.assertEqual(result['total'], 2)
        self.assertEqual(len(original.messages), 3)
        self.assertNotIn('工具历史', [m['text'] for m in result['history']['messages']])

    def test_saved_history_remains_readable_after_original_directory_is_removed(self):
        old = self.root / 'moved-from'
        old.mkdir()
        self.adapter.data[('codex', 'original')].cwd = str(old)
        old.rmdir()
        result = self.backend.session_history(str(old), 'codex', 'original')
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['history']['cwd'], str(old))
        self.assertFalse(old.exists())
        with self.assertRaisesRegex(BridgeError, '项目目录不存在'):
            self.backend.bind(str(old), 'codex', 'original')
        with self.assertRaisesRegex(BridgeError, '项目不匹配'):
            self.backend.session_history(str(self.root / 'unrelated-missing'), 'codex', 'original')

    def test_native_history_enforces_directory_and_source_identity(self):
        other = self.root / 'other'
        other.mkdir()
        with self.assertRaises(BridgeError):
            self.backend.session_history(str(other), 'codex', 'original')
        self.adapter.data[('codex', 'original')].session_id = 'different'
        with self.assertRaises(APIError) as ctx:
            self.backend.session_history(str(self.root), 'codex', 'original')
        self.assertEqual(ctx.exception.code, 'invalid_source')

    def test_native_history_rejects_invalid_pagination_and_paths(self):
        for kwargs in ({'offset': -1}, {'offset': True}, {'limit': 0}, {'limit': 501}, {'limit': True}):
            with self.assertRaises(APIError):
                self.backend.session_history(str(self.root), 'codex', 'original', **kwargs)
        with self.assertRaises(APIError):
            self.backend.session_history(str(self.root), 'claude', '../private')
        with self.assertRaises(APIError):
            self.backend.session_history(str(self.root), 'unknown', 'original')
        with self.assertRaises(APIError):
            self.backend.session_history('relative/directory', 'codex', 'original')

    def test_running_codex_can_be_previewed_but_conversion_still_waits(self):
        thread = {'id': 'live', 'cwd': str(self.root), 'turns': [{'id': 'turn', 'status': 'inProgress',
                  'items': [{'type': 'userMessage', 'content': [{'type': 'text', 'text': '问题'}]},
                            {'type': 'agentMessage', 'text': '正在回答'}]}]}
        native = NativeAdapter(self.config)
        endpoint = native.endpoint('codex', 'live', self.root)
        with patch('session_bridge.rpc.AppServer') as server:
            rpc = server.return_value.__enter__.return_value
            rpc.read_thread.return_value = thread
            rpc.read_stable_thread.return_value = thread
            session, running = native.preview(endpoint, self.root)
            self.assertTrue(running)
            self.assertEqual([m.text for m in session.messages], ['问题', '正在回答'])
            with self.assertRaises(SessionBusy):
                native.read(endpoint, self.root)

    def test_claude_preview_and_conversion_accept_same_workspace_subdirectories(self):
        from tests.test_bridge import claude_fixture, dump_lines
        rows = claude_fixture(self.root)
        child = self.root / 'subdirectory'
        child.mkdir()
        rows[1]['cwd'] = str(child)
        native = NativeAdapter(self.config)
        endpoint = native.endpoint('claude', rows[0]['sessionId'], self.root)
        dump_lines(Path(endpoint['path']), rows)
        session, running = native.preview(endpoint, self.root)
        self.assertFalse(running)
        self.assertEqual(session.cwd, str(self.root))
        self.assertEqual(len(session.messages), 2)
        converted, _, _ = native.read(endpoint, self.root)
        self.assertEqual(converted.cwd, session.cwd)
        self.assertEqual(converted.messages, session.messages)
        rows[1]['cwd'] = str(self.root.parent / 'unrelated')
        dump_lines(Path(endpoint['path']), rows)
        with self.assertRaises(BridgeError):
            native.preview(endpoint, self.root)
        with self.assertRaises(BridgeError):
            native.read(endpoint, self.root)

    def test_claude_comparison_omits_tool_blocks_but_conversion_retains_them(self):
        from tests.test_bridge import claude_fixture, dump_lines
        rows = claude_fixture(self.root)
        rows[1]['message']['content'].append({'type': 'tool_use', 'name': 'Read', 'input': {'path': 'example.py'}})
        native = NativeAdapter(self.config)
        endpoint = native.endpoint('claude', rows[0]['sessionId'], self.root)
        dump_lines(Path(endpoint['path']), rows)
        preview, _ = native.preview(endpoint, self.root)
        self.assertNotIn('tool_use', preview.messages[-1].text)
        converted, _, _ = native.read(endpoint, self.root)
        self.assertIn('tool_use', converted.messages[-1].text)

    def test_claude_tool_preview_preserves_interleaved_blocks_and_cross_page_names(self):
        from tests.test_bridge import claude_fixture, dump_lines
        rows = claude_fixture(self.root)
        rows[1]['message']['content'] = [
            {'type': 'text', 'text': '开始'},
            {'type': 'tool_use', 'id': 'a', 'name': 'Read', 'input': {'file_path': 'a.py'}},
            {'type': 'thinking', 'thinking': 'hidden'},
            {'type': 'text', 'text': '接着'},
            {'type': 'tool_use', 'id': 'b', 'name': 'Bash', 'input': {'command': 'pwd'}}]
        rows.append({**rows[0], 'uuid': 'reply', 'parentUuid': rows[1]['uuid'],
                     'message': {'role': 'user', 'content': [
                         {'type': 'tool_result', 'tool_use_id': 'b', 'content': '', 'is_error': True},
                         {'type': 'tool_result', 'tool_use_id': 'a',
                          'content': [{'type': 'text', 'text': '<img src=x>'}]},
                         {'type': 'text', 'text': '继续'}]}})
        for row in rows[1:]:
            row['sessionBridge'] = {'source': 'codex', 'sourceRef': 'hidden'}
        self.backend.adapter = NativeAdapter(self.config)
        args = str(self.root), 'claude', rows[0]['sessionId']
        path = Path(self.backend.adapter.endpoint('claude', args[2], self.root)['path'])
        dump_lines(path, rows)
        original = path.read_bytes()
        plain = self.backend.session_history(*args)
        self.assertEqual([m['text'] for m in plain['history']['messages'][1:]], ['开始\n接着', '继续'])
        first = self.backend.session_history(*args, include_tools=True, limit=5)
        last = self.backend.session_history(*args, include_tools=True, offset=first['next_offset'])
        self.assertEqual(first['source_hash'], last['source_hash'])
        messages = first['history']['messages'] + last['history']['messages']
        self.assertEqual(first['total'], 8)
        self.assertEqual([m.get('tool', {}).get('name', m['text']) for m in messages[1:]],
                         ['开始', 'Read', '接着', 'Bash', 'Bash', 'Read', '继续'])
        self.assertEqual([m['tool']['phase'] for m in messages if 'tool' in m], ['call', 'call', 'result', 'result'])
        self.assertEqual(messages[5]['role'], 'user')
        self.assertEqual(messages[5]['source_id'], 'reply')
        self.assertTrue(messages[5]['tool']['is_error'])
        self.assertEqual(messages[6]['tool']['source'], 'codex')
        self.assertEqual(messages[6]['text'], '<img src=x>')
        self.assertNotIn('hidden', json.dumps(messages))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.backend.session_history(*args), plain)

    def test_codex_index_repair_is_not_a_conversation_conflict(self):
        rpc = object.__new__(AppServer)
        thread = {'id': 'test', 'updatedAt': 1, 'turns': [{'id': 'turn', 'status': 'completed', 'items': [{'type': 'agentMessage', 'text': '同一条回答'}]}]}
        rpc.read_thread = lambda _: copy.deepcopy(thread)
        rpc.call = lambda *_: {'thread': {'updatedAt': 2}}
        self.assertEqual(rpc.read_stable_thread('test')['id'], 'test')

    def test_codex_real_message_change_waits_for_stability(self):
        rpc = object.__new__(AppServer)
        def snapshot(text):
            return {'id': 'test', 'updatedAt': 1, 'turns': [{'id': 'turn', 'status': 'completed', 'items': [{'type': 'agentMessage', 'text': text}]}]}
        values = iter([snapshot('旧回答'), snapshot('新回答')])
        rpc.read_thread = lambda _: next(values)
        rpc.call = lambda *_: {'thread': {'updatedAt': 2}}
        with self.assertRaises(SessionBusy):
            rpc.read_stable_thread('test')

    def test_binding_is_persistent_and_idempotent(self):
        first, second = self.bind(), self.bind()
        self.assertEqual(first['id'], second['id'])
        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.get(first['id'])['active_vendor'], 'codex')

    def test_bidirectional_switch_reuses_existing_without_new_turns(self):
        binding = self.bind()
        one = self.switch(binding, 'claude')
        self.assertEqual(one['conversation']['active_vendor'], 'claude')
        two = self.switch(one['conversation'], 'codex', 'request-2')
        self.assertEqual(two['activation']['session_id'], 'original')
        self.assertTrue(two['reused_existing'])
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertFalse(two['activation']['ui_switched'])

    def test_active_new_messages_are_appended_to_the_original_thread(self):
        one = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(one['endpoints']['claude'], '再增加退出登录')
        two = self.switch(one, 'codex', 'request-2')
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(self.adapter.append_count, 1)
        self.assertEqual(self.backend.history(one['id'])['history']['messages'][-1]['text'], '再增加退出登录')

    def test_sync_to_the_last_selected_assistant_still_reads_the_other_side(self):
        binding = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(binding['endpoints']['codex'], 'Codex 补充了登录验证')
        self.assertEqual(self.backend.get(binding['id']), binding)
        self.assertEqual(self.adapter.convert_count, 1)

        result = self.switch(binding, 'claude', 'send-again')
        self.assertEqual(result['conversation']['revision'], binding['revision'] + 1)
        self.assertEqual(result['conversation']['active_vendor'], 'claude')
        self.assertEqual(result['conversation']['sync']['status'], 'synced')
        self.assertEqual(self.backend.history(binding['id'])['history']['messages'][-1]['text'], 'Codex 补充了登录验证')

        repeated = self.switch(result['conversation'], 'claude', 'no-new-messages')
        self.assertTrue(repeated['reused_existing'])
        self.assertEqual(repeated['activation']['session_id'], result['activation']['session_id'])
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(self.adapter.append_count, 1)

    def test_bound_preview_and_unavailable_append_never_convert_again(self):
        task = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(task['endpoints']['claude'], '回到原来的 Codex 会话')
        result = self.switch(task, 'codex', 'preview', dry_run=True)
        self.assertEqual(result['conversion']['target_session_id'], 'original')
        self.assertEqual(self.adapter.append_count, 0)
        with patch.object(self.adapter, 'sync_append', return_value=None):
            with self.assertRaises(APIError) as ctx:
                self.switch(task, 'codex', 'unavailable')
        self.assertEqual(ctx.exception.code, 'append_unavailable')
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(self.backend.get(task['id']), task)

    def test_two_sided_changes_are_a_conflict(self):
        one = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(one['endpoints']['claude'], 'Claude 独立修改')
        self.adapter.append(one['endpoints']['codex'], 'Codex 独立修改')
        with self.assertRaises(APIError) as ctx:
            self.switch(one, 'codex', 'request-2')
        self.assertEqual(ctx.exception.code, 'diverged_histories')
        self.assertEqual(self.backend.get(one['id'])['revision'], 1)
        self.assertEqual(self.adapter.convert_count, 1)

    def test_target_only_changes_are_kept(self):
        one = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(one['endpoints']['codex'], '原目标新增内容')
        result = self.switch(one, 'codex', 'request-2')
        self.assertTrue(result['reused_existing'])
        self.assertEqual(self.backend.history(one['id'])['history']['messages'][-1]['text'], '原目标新增内容')

    def test_lost_reply_retry_does_not_switch_twice(self):
        binding = self.bind()
        first = self.switch(binding, 'claude')
        second = self.switch(binding, 'claude')
        self.assertTrue(second['replayed'])
        self.assertEqual(first['conversation'], second['conversation'])
        self.assertEqual(self.adapter.convert_count, 1)

    def test_request_id_cannot_mean_two_operations(self):
        binding = self.bind()
        self.switch(binding, 'claude')
        with self.assertRaises(APIError) as ctx:
            self.switch(binding, 'codex')
        self.assertEqual(ctx.exception.code, 'request_id_reused')

    def test_concurrent_clients_cannot_lose_updates(self):
        binding = self.bind()
        def call(rid):
            try:
                return self.switch(binding, 'claude', rid)['status']
            except APIError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(call, ['one', 'two']))
        self.assertEqual(sorted(results), ['stale_revision', 'switched'])
        self.assertEqual(self.adapter.convert_count, 1)

    def test_preview_does_not_change_binding(self):
        binding = self.bind()
        result = self.switch(binding, 'claude', dry_run=True)
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(self.backend.get(binding['id'])['revision'], 0)
        self.assertEqual(self.adapter.convert_count, 0)

    def test_history_is_paginated(self):
        binding = self.bind()
        page = self.backend.history(binding['id'], limit=1)
        self.assertEqual(page['next_offset'], 1)
        self.assertEqual(len(page['history']['messages']), 1)
        self.assertEqual(self.backend.history(binding['id'], offset=1)['history']['messages'][0]['role'], 'assistant')

    def test_invalid_conversation_id_cannot_escape_state_root(self):
        with self.assertRaises(APIError):
            self.backend.get('../somewhere')

    def test_held_codex_writer_prompts_immediately_and_retry_reuses_the_pair(self):
        task = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(task['endpoints']['claude'], '等待原线程释放')
        with patch.object(self.adapter, 'sync_append', side_effect=WriterBusy('原线程被占用')):
            job = self.backend.queue_switch(task['id'], 'codex', task['revision'], 'busy')
            result = self.wait_job(job['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error']['code'], 'target_in_use')
        self.assertEqual(self.backend.get(task['id']), task)
        self.assertEqual(self.switch(task, 'codex', 'retry')['activation']['session_id'], 'original')
        self.assertEqual(self.adapter.convert_count, 1)

    def test_job_waits_for_source_and_then_converts(self):
        self.adapter.busy = True
        binding = self.bind()  # Metadata binding is allowed while a turn is running.
        self.assertIsNone(binding['endpoints']['codex']['baseline_hash'])
        job = self.backend.queue_switch(binding['id'], 'claude', 0, 'queued-one')
        time.sleep(0.3)
        self.assertEqual(self.backend.job(job['id'])['status'], 'waiting-for-source')
        self.adapter.busy = False
        result = self.wait_job(job['id'])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(self.backend.get(binding['id'])['active_vendor'], 'claude')

    def test_job_submission_is_idempotent(self):
        binding = self.bind()
        first = self.backend.queue_switch(binding['id'], 'claude', 0, 'queued-one')
        second = self.backend.queue_switch(binding['id'], 'claude', 0, 'queued-one')
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(self.wait_job(first['id'])['status'], 'succeeded')
        self.assertEqual(self.adapter.convert_count, 1)

    def test_unfinished_jobs_recover_after_restart(self):
        binding = self.bind()
        with patch.object(self.backend, '_start_job'):
            job = self.backend.queue_switch(binding['id'], 'claude', 0, 'recovered')
        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        self.assertEqual(self.wait_job(job['id'])['status'], 'succeeded')

    def test_unlink_removes_a_waiting_job_in_all_backends(self):
        binding = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(binding['endpoints']['claude'], '等待同步的新消息')
        self.adapter.busy = True
        waiting = threading.Event()
        update = self.backend._update_job

        def signal_waiting(job, **changes):
            saved = update(job, **changes)
            if job['status'] == 'waiting-for-source':
                waiting.set()
            return saved

        with patch.object(self.backend, '_update_job', side_effect=signal_waiting):
            job = self.backend.queue_switch(binding['id'], 'codex', binding['revision'], 'waiting')
            self.assertTrue(waiting.wait(3))
            restarted = Backend(self.config, self.adapter)
            self.addCleanup(restarted.close)
            restarted.unlink(binding['id'])
            self.adapter.busy = False
            worker = self.backend.workers[job['id']]
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

        with self.assertRaises(APIError) as exc:
            self.backend.job(job['id'])
        self.assertEqual(exc.exception.status, 404)
        self.assertEqual(self.adapter.convert_count, 1)


class TransportTests(BackendFixture):
    def test_serve_and_mcp_do_not_start_periodic_sync(self):
        with patch.object(Backend, 'start_sync') as periodic, \
                patch('session_bridge.http_server.serve') as http, patch('session_bridge.mcp_server.serve') as mcp:
            for command in ('serve', 'mcp'):
                self.assertEqual(cli.main([command, '--state-dir', str(self.config.state_dir),
                                           '--codex-home', str(self.config.codex_home),
                                           '--claude-home', str(self.config.claude_home)]), 0)
            http.assert_called_once()
            mcp.assert_called_once()
            periodic.assert_not_called()

    def setUp(self):
        super().setUp()
        self.server, self.token = make_server(self.backend, 0, origins=['http://localhost:5173'])
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = f'http://127.0.0.1:{self.server.server_port}'

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, body=None, headers=None, method=None):
        request = Request(self.base_url + path,
                          data=json.dumps(body).encode() if body is not None else None,
                          headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json', **(headers or {})}, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b'{}')
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b'{}')

    def test_http_direct_switch_and_read(self):
        status, bound = self.request('/v1/conversations', {'project': str(self.root), 'source_vendor': 'codex', 'session_id': 'original'})
        self.assertEqual(status, 200)
        status, switched = self.request(f'/v1/conversations/{bound["id"]}/switch', {'target': 'claude', 'expected_revision': 0, 'request_id': 'http-one'})
        self.assertEqual(status, 200)
        self.assertEqual(switched['conversation']['active_vendor'], 'claude')
        status, history = self.request(f'/v1/conversations/{bound["id"]}/history?limit=1')
        self.assertEqual(status, 200)
        self.assertEqual(history['history']['messages'][0]['text'], '修复登录')

    def test_http_opens_bound_codex_desktop_without_resyncing(self):
        binding = self.bind()
        path = '/v1/conversations/' + binding['id'] + '/desktop/open'
        with patch.object(self.adapter, 'open_codex_desktop', create=True, return_value={'status': 'requested'}) as opener:
            self.assertEqual(self.request(path, {'vendor': 'codex'}, headers={'Origin': 'http://localhost:5173'})[0], 403)
            self.assertEqual(self.request(path, {'vendor': 'other'})[0], 400)
            status, result = self.request(path, {'vendor': 'codex'})
            self.assertEqual(status, 200)
            self.assertEqual(result['codex_desktop'], {'status': 'requested'})
            opener.assert_called_once_with(binding['endpoints']['codex'])
        self.assertEqual(self.backend.get(binding['id']), binding)
        self.assertEqual(self.adapter.convert_count, 0)

    def test_http_unlink_keeps_both_native_histories(self):
        binding = self.bind()
        path = '/v1/conversations/' + binding['id']
        request = {'target': 'claude', 'expected_revision': 0, 'request_id': 'unlink-test'}
        _, switched = self.request(path + '/switch', request)
        endpoints = switched['conversation']['endpoints']
        query = urlencode({'project': str(self.root)})
        histories = {
            f'/v1/sessions/{vendor}/{endpoint["session_id"]}/history?{query}':
                self.backend.session_history(str(self.root), vendor, endpoint['session_id'])
            for vendor, endpoint in endpoints.items()
        }

        self.assertEqual(self.request(path + '/unlink', {}, headers={'Authorization': ''})[0], 401)
        self.assertEqual(self.request(path + '/unlink', {'delete_history': True})[0], 400)
        self.assertEqual(self.request(path + '/unlink', {}),
                         (200, {'status': 'unlinked', 'conversation_id': binding['id']}))
        self.assertEqual(self.request(path + '/unlink', {})[0], 200)
        self.assertEqual(self.request('/v1/conversations'), (200, {'conversations': []}))
        self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request(path + '/switch', request)[0], 404)
        self.assertEqual(self.request(path + '/switch-jobs', request)[0], 404)
        for history_path, before in histories.items():
            self.assertEqual(self.request(history_path), (200, before))
        rebound = self.bind()
        self.assertNotEqual(rebound['id'], binding['id'])
        self.assertEqual(list(rebound['endpoints']), ['codex'])
        self.assertEqual(self.adapter.convert_count, 1)

    def browser_home(self, path='/', headers=None):
        request = Request(self.base_url + path, headers=headers or {})
        return urlopen(request, timeout=5)

    def test_browser_root_opens_without_manual_token(self):
        with self.browser_home() as response:
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn('text/html', response.headers['Content-Type'])
            self.assertIn('会话转换控制台', page)
            self.assertIn('查找会话', page)
            self.assertIn('frame-ancestors \'none\'', response.headers['Content-Security-Policy'])
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertNotIn(self.token, page)

    def test_browser_page_credential_reads_and_writes_api(self):
        with self.browser_home() as response:
            page = response.read().decode()
        credential = re.search(r'const browserToken = "([^"]+)"', page).group(1)
        headers = {'Authorization': 'Bearer ' + credential, 'Origin': self.base_url, 'Sec-Fetch-Site': 'same-origin'}
        self.assertEqual(self.request('/health', headers=headers)[0], 200)
        status, binding = self.request('/v1/conversations', {'project': str(self.root), 'source_vendor': 'codex', 'session_id': 'original'}, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(binding['active_vendor'], 'codex')

    def test_browser_credential_is_scoped_and_expires(self):
        port = self.server.server_port
        valid = browser_token(self.token, port)
        self.assertTrue(valid_browser_token(valid, self.token, port))
        self.assertFalse(valid_browser_token(valid, self.token, port + 1))
        self.assertFalse(valid_browser_token(valid + 'tampered', self.token, port))
        self.assertFalse(valid_browser_token(browser_token(self.token, port, now=0), self.token, port))

    def test_foreign_page_cannot_fetch_browser_credential(self):
        for headers in [{'Origin': 'https://evil.example'},
                        {'Origin': 'http://localhost:5173'},
                        {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'cors'},
                        {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'iframe'}]:
            with self.assertRaises(HTTPError) as ctx:
                self.browser_home(headers=headers)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

    def test_user_can_follow_a_link_to_the_local_console(self):
        with self.browser_home(headers={'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document', 'Sec-Fetch-User': '?1'}) as response:
            self.assertEqual(response.status, 200)

    def test_browser_credential_cannot_be_used_from_other_origins(self):
        credential = browser_token(self.token, self.server.server_port)
        status, _ = self.request('/health', headers={'Authorization': 'Bearer ' + credential, 'Origin': 'http://localhost:5173'})
        self.assertEqual(status, 403)

    def test_expired_browser_page_does_not_unlock_api(self):
        credential = browser_token(self.token, self.server.server_port, now=0)
        self.assertEqual(self.request('/health', headers={'Authorization': 'Bearer ' + credential})[0], 401)

    def test_favicon_does_not_need_api_authentication(self):
        with self.browser_home('/favicon.ico') as response:
            self.assertEqual(response.status, 204)

    def test_http_rejects_unauthenticated_calls(self):
        status, result = self.request('/health', headers={'Authorization': ''})
        self.assertEqual(status, 401)
        self.assertEqual(result['error']['code'], 'unauthorized')

    def test_http_recent_sessions_do_not_require_project(self):
        status, result = self.request('/v1/sessions?scope=recent')
        self.assertEqual(status, 200)
        self.assertEqual(result['scope'], 'recent')
        self.assertEqual(result['sessions'][0]['session_id'], 'original')

    def test_http_project_sidebar_visibility_requires_auth_and_valid_input(self):
        query = urlencode({'project': str(self.root)})
        _, project = self.request('/v1/sessions?' + query)
        project_id = project['project_context']['id']
        path = '/v1/projects/sidebar'
        body = {'project_id': project_id, 'hidden': True}
        self.assertEqual(self.request(path, body, headers={'Authorization': ''})[0], 401)
        self.assertEqual(self.request(path, {**body, 'hidden': 'true'})[0], 400)
        self.assertEqual(self.request(path, {**body, 'project_id': 'unknown'})[0], 404)
        self.assertEqual(self.request(path, body), (200, {'project_id': project_id, 'sidebar_hidden': True}))
        self.assertTrue(self.request('/v1/projects/status?' + query)[1]['project']['sidebar_hidden'])
        self.assertEqual(self.request(path, {**body, 'hidden': False}),
                         (200, {'project_id': project_id, 'sidebar_hidden': False}))

    def test_http_native_history_is_authenticated_and_does_not_bind(self):
        from urllib.parse import urlencode
        path = '/v1/sessions/codex/original/history?' + urlencode({'project': str(self.root), 'limit': 1})
        self.assertEqual(self.request(path, headers={'Authorization': ''})[0], 401)
        status, result = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(result['history']['messages'][0]['text'], '修复登录')
        self.assertEqual(result['next_offset'], 1)
        self.assertEqual(self.backend.conversations()['conversations'], [])

    def test_http_codex_tool_cards_are_opt_in_and_hash_includes_output(self):
        self.backend.adapter = NativeAdapter(self.config)
        connection = self.root / 'client.json'
        service.create_once(connection, service.json_bytes({'base_url': self.base_url, 'token': self.token}))
        client = BridgeClient(connection)
        args = str(self.root), 'codex', 'live'
        items = [
            {'type': 'userMessage', 'content': [{'type': 'text', 'text': '测试'}]},
            {'type': 'commandExecution', 'id': 'a', 'command': 'pwd', 'exitCode': 1, 'aggregatedOutput': 'oops'},
            {'type': 'reasoning', 'summary': ['hidden']}, {'type': 'hookPrompt', 'fragments': ['hidden']},
            {'type': 'mcpToolCall', 'id': 'b', 'server': 'docs', 'tool': 'read', 'arguments': {'q': 2},
             'result': {'content': [{'type': 'text', 'text': 'found'}]}},
            {'type': 'functionCallOutput', 'id': 'c', 'name': 'lookup', 'output': 'ok'},
            {'type': 'webSearch', 'query': '搜索', 'results': ['链接']},
            {'type': 'commandExecution', 'command': 'check', 'status': 'completed', 'aggregatedOutput': None},
            {'type': 'commandExecution', 'command': 'pending', 'status': 'inProgress'}]
        with patch('session_bridge.rpc.AppServer') as server:
            rpc = server.return_value.__enter__.return_value
            rpc.read_thread.return_value = {'id': 'live', 'cwd': str(self.root),
                                            'turns': [{'items': items, 'status': 'inProgress'}]}
            self.assertEqual(client.session_history(*args)['total'], 1)
            full = client.session_history(*args, include_tools=True)
            self.assertTrue(full['is_running'])
            self.assertEqual(full['total'], 7)
            self.assertNotIn('hidden', json.dumps(full))
            cards = [m['tool'] for m in full['history']['messages'][1:]]
            self.assertEqual(cards[0]['call_id'], 'a')
            self.assertTrue(cards[0]['is_error'])
            self.assertIn('oops', cards[0]['output'])
            self.assertIn('found', cards[1]['output'])
            self.assertEqual(cards[2]['phase'], 'result')
            self.assertIn('链接', cards[3]['output'])
            self.assertEqual(cards[4]['output'], '')
            self.assertEqual(cards[5]['phase'], 'call')
            items[1]['aggregatedOutput'] = 'changed'
            self.assertNotEqual(client.session_history(*args, include_tools=True)['source_hash'], full['source_hash'])
            self.assertEqual(self.backend.conversations()['conversations'], [])

    def test_browser_can_choose_folder_without_binding_a_conversation(self):
        credential = browser_token(self.token, self.server.server_port)
        headers = {'Authorization': 'Bearer ' + credential, 'Origin': self.base_url}
        with patch('session_bridge.http_server.choose_project_folder', return_value={'path': str(self.root), 'cancelled': False}) as picker:
            status, result = self.request('/v1/local/folder-picker', {'initial_directory': str(self.root)}, headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(result['path'], str(self.root))
            picker.assert_called_once_with(str(self.root))
        self.assertEqual(self.backend.conversations()['conversations'], [])

    def test_folder_picker_requires_authenticated_local_post(self):
        with patch('session_bridge.http_server.choose_project_folder') as picker:
            self.assertEqual(self.request('/v1/local/folder-picker', {}, headers={'Authorization': ''})[0], 401)
            self.assertEqual(self.request('/v1/local/folder-picker', {}, headers={'Origin': 'http://localhost:5173'})[0], 403)
            self.assertEqual(self.request('/v1/local/folder-picker')[0], 404)
            self.assertEqual(self.request('/v1/local/folder-picker', {'script': 'anything'})[0], 400)
            picker.assert_not_called()

    def test_folder_picker_cancel_and_busy_are_distinct(self):
        with patch('session_bridge.http_server.choose_project_folder', return_value={'path': None, 'cancelled': True}):
            status, result = self.request('/v1/local/folder-picker', {})
            self.assertEqual(status, 200)
            self.assertTrue(result['cancelled'])
        with patch('session_bridge.http_server.choose_project_folder', side_effect=APIError('folder_picker_busy', '已有窗口打开', 409)):
            status, result = self.request('/v1/local/folder-picker', {})
            self.assertEqual(status, 409)
            self.assertEqual(result['error']['code'], 'folder_picker_busy')

    def test_http_project_association_preview_apply_and_unlink(self):
        current, old = self.root / 'current', self.root / 'old'
        current.mkdir()
        self.adapter.data[('codex', 'original')].cwd = str(old)
        request = {'current_path': str(current), 'previous_path': str(old)}
        status, preview = self.request('/v1/projects/relocations', request)
        self.assertEqual(status, 200)
        self.assertFalse(preview['applied'])
        self.assertIsNone(self.backend.projects.context(str(old)))
        status, applied = self.request('/v1/projects/relocations', {**request, 'apply': True})
        self.assertEqual(status, 200)
        self.assertEqual(applied['session_counts']['codex'], 1)
        status, _ = self.request('/v1/projects/unlink', request)
        self.assertEqual(status, 200)
        self.assertIsNone(self.backend.projects.context(str(old)))

    def test_project_endpoints_require_auth_and_reject_unknown_fields(self):
        for route in ('relocations', 'unlink', 'resolve-file'):
            self.assertEqual(self.request('/v1/projects/'+route, {}, headers={'Authorization': ''})[0], 401)
            self.assertEqual(self.request('/v1/projects/'+route, {'unexpected': 'value'})[0], 400)
        self.assertEqual(self.request('/v1/sessions/codex/original/continuation', {})[0], 400)

    def test_project_status_is_authenticated_and_keeps_missing_project_readable(self):
        from urllib.parse import urlencode
        folder = self.root / 'folder'
        folder.mkdir()
        self.adapter.data[('codex', 'original')].cwd = str(folder)
        initial = self.backend.sessions(str(folder))
        folder.rmdir()
        route = '/v1/projects/status?'+urlencode({'project': str(folder)})
        self.assertEqual(self.request(route, headers={'Authorization': ''})[0], 401)
        status, result = self.request(route)
        self.assertEqual(status, 200)
        self.assertFalse(result['project']['available'])
        self.assertEqual(result['project']['id'], initial['project_context']['id'])
        status, result = self.request('/v1/sessions?'+urlencode({'project':str(folder)}))
        self.assertEqual(status, 200)
        self.assertTrue(result['recovery_required'])
        self.assertEqual(len(result['sessions']), 1)

    def test_http_file_mapping_rechecks_local_origin_and_missing_files(self):
        self.backend.sessions(str(self.root))
        file = self.root / 'file.txt'
        file.write_text('local')
        body = {'project': str(self.root), 'original_path': str(file)}
        status, resolved = self.request('/v1/projects/resolve-file', body)
        self.assertEqual(status, 200)
        self.assertTrue(resolved['exists'])
        with patch('session_bridge.http_server.reveal_project_file', return_value={'opened': True}) as reveal:
            self.assertEqual(self.request('/v1/local/reveal-file', body, headers={'Origin': 'http://localhost:5173'})[0], 403)
            reveal.assert_not_called()
            self.assertEqual(self.request('/v1/local/reveal-file', body)[0], 200)
            reveal.assert_called_once_with(str(file))
        file.unlink()
        with patch('session_bridge.http_server.reveal_project_file') as reveal:
            self.assertEqual(self.request('/v1/local/reveal-file', body)[0], 404)
            reveal.assert_not_called()

    def test_http_continuation_only_prepares_command(self):
        with patch('session_bridge.backend.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='fork --cd')):
            status, result = self.request('/v1/sessions/codex/original/continuation', {'project': str(self.root), 'original_cwd': str(self.root)})
        self.assertEqual(status, 200)
        self.assertFalse(result['executed'])
        self.assertIn('fork', result['shell_command'])

    def test_http_rejects_foreign_origin_and_host(self):
        self.assertEqual(self.request('/health', headers={'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.request('/health', headers={'Host': 'evil.example'})[0], 403)

    def test_http_allows_configured_cors_preflight(self):
        status, _ = self.request('/v1/conversations', method='OPTIONS', headers={'Origin': 'http://localhost:5173', 'Authorization': ''})
        self.assertEqual(status, 204)

    def test_http_job_endpoint(self):
        binding = self.bind()
        status, job = self.request(f'/v1/conversations/{binding["id"]}/switch-jobs', {'target': 'claude', 'expected_revision': 0, 'request_id': 'http-job'})
        self.assertEqual(status, 200)
        self.assertEqual(self.wait_job(job['id'])['status'], 'succeeded')
        status, completed = self.request('/v1/jobs/' + job['id'])
        self.assertEqual(status, 200)
        self.assertEqual(completed['result']['activation']['vendor'], 'claude')

    def test_mcp_lifecycle_and_tool_calls(self):
        server = MCPServer(self.backend)
        def send(method, params=None, rid=1):
            return server.handle({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params or {}})
        self.assertIn('error', send('tools/list'))
        self.assertEqual(send('initialize', {'protocolVersion': '2025-06-18', 'clientInfo': {'name': 'test', 'version': '1'}})['result']['protocolVersion'], '2025-06-18')
        server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        names = [t['name'] for t in send('tools/list')['result']['tools']]
        self.assertIn('bridge_switch', names)
        bound = send('tools/call', {'name': 'bridge_bind', 'arguments': {'project': str(self.root), 'source_vendor': 'codex', 'session_id': 'original'}})['result']['structuredContent']
        result = send('tools/call', {'name': 'bridge_switch', 'arguments': {'conversation_id': bound['id'], 'target': 'claude', 'expected_revision': 0, 'request_id': 'mcp-one'}})
        self.assertFalse(result['result']['isError'])
        job = result['result']['structuredContent']
        self.assertEqual(self.wait_job(job['id'])['status'], 'succeeded')

    def test_mcp_bad_json_does_not_pollute_stdout(self):
        output = io.StringIO()
        serve_mcp(self.backend, io.StringIO('{bad\n'), output)
        response = json.loads(output.getvalue())
        self.assertEqual(response['error']['code'], -32700)

    def test_client_sdk_binds_and_switches(self):
        connection = self.root / 'client-connection.json'
        service.create_once(connection, service.json_bytes({'base_url': self.base_url, 'token': self.token}))
        client = BridgeClient(connection)
        binding = client.bind(str(self.root), 'codex', 'original')
        job = client.switch(binding['id'], 'claude', 0, 'sdk-one')
        result = client.wait_job(job['id'], timeout=3)
        self.assertEqual(result['conversation']['active_vendor'], 'claude')

    def test_mcp_launcher_works_outside_project_directory(self):
        launcher = Path(__file__).resolve().parent.parent / 'bridge_server.py'
        messages = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18', 'clientInfo': {'name': 'test', 'version': '1'}}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        ]
        result = subprocess.run([sys.executable, str(launcher), 'mcp', '--state-dir', str(self.root / 'subprocess-state')],
                                input=''.join(json.dumps(m) + '\n' for m in messages),
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertIn('bridge_switch', [t['name'] for t in replies[-1]['result']['tools']])
