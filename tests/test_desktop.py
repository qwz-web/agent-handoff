import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from session_bridge.backend import BackendConfig, NativeAdapter
from session_bridge.desktop import open_codex_session, open_codex_thread, registration
from tests.test_bridge import claude_fixture, dump_lines
from tests.test_backend import BackendFixture
from tests import test_sync


class DesktopRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.config = BackendConfig(self.root / 'state', self.root / '.codex', self.root / '.claude', desktop_support='auto')
        self.rows = claude_fixture(self.project)
        self.endpoint = NativeAdapter(self.config).endpoint('claude', self.rows[0]['sessionId'], self.project)
        self.transcript = Path(self.endpoint['path'])
        dump_lines(self.transcript, self.rows)
        self.original = self.transcript.read_bytes()
        self.support = self.root / 'Library/Application Support/Claude-3p'
        self.support.mkdir(parents=True)
        (self.support / 'config.json').write_text(json.dumps({'lastKnownAccountUuid': 'current'}))
        self.template = self.support / 'claude-code-sessions/current/project/local_seed.json'
        self.template.parent.mkdir(parents=True)
        self.template.write_text(json.dumps({'sessionId': 'local_seed', 'cliSessionId': 'seed', 'cwd': str(self.project),
                                             'model': 'test-model', 'permissionMode': 'bypassPermissions'}))
        self.card = self.template.parent / ('local_' + self.endpoint['session_id'] + '.json')
        self.opened = []

    def register(self, open_app=False, opener=None):
        opener = opener or self.opened.append
        with patch.object(Path, 'home', return_value=self.root):
            return registration(self.config, self.endpoint, self.project, open_app=open_app, opener=opener)

    def desktop_adopts(self, cli_id=None, prior=()):
        """What Claude Desktop writes itself when it imports the transcript."""
        self.card.write_text(json.dumps({'sessionId': 'local_' + self.endpoint['session_id'],
                                         'cliSessionId': cli_id or self.endpoint['session_id'],
                                         'priorCliSessionIds': list(prior), 'cwd': str(self.project), 'title': '请修复登录。'}))

    def test_ready_until_asked_and_never_writes_cards(self):
        result = self.register()
        self.assertEqual(result['status'], 'ready')
        self.assertIn('无需退出', result['message'])
        self.assertEqual(self.opened, [])
        self.assertFalse(self.card.exists())
        self.assertEqual(self.transcript.read_bytes(), self.original)

    def test_open_uses_resume_link_even_while_desktop_runs(self):
        with patch('session_bridge.service.desktop_is_running', return_value=True):
            result = self.register(open_app=True)
        self.assertEqual(result['status'], 'opening')
        self.assertEqual(self.opened, [self.endpoint['session_id']])
        self.assertEqual(result['link'], 'claude://resume?session=' + self.endpoint['session_id'])
        self.assertFalse(self.card.exists())  # Desktop writes it, not us
        self.assertEqual(self.register()['status'], 'opening')
        self.desktop_adopts()
        self.assertEqual(self.register()['status'], 'registered')
        self.assertEqual(self.register(open_app=True)['status'], 'registered')  # navigates to it again
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(self.transcript.read_bytes(), self.original)

    def test_open_failure_is_reported(self):
        def fail(_):
            raise subprocess.CalledProcessError(1, 'open')
        self.assertEqual(self.register(open_app=True, opener=fail)['status'], 'error')

    def test_wrong_native_id_is_rejected_before_opening(self):
        self.endpoint['session_id'] = 'wrong-id'
        self.assertEqual(self.register(open_app=True)['status'], 'error')
        self.assertEqual(self.opened, [])

    def test_other_claude_home_cannot_be_imported_by_desktop(self):
        result = registration(self.config, self.endpoint, self.project, open_app=True, opener=self.opened.append)
        self.assertEqual(result['status'], 'disabled')
        self.assertEqual(self.opened, [])

    def test_cli_only_never_opens_desktop(self):
        self.config.desktop_support = None
        self.assertEqual(self.register(open_app=True)['status'], 'disabled')
        self.assertEqual(self.opened, [])

    def test_endpoint_follows_desktop_fork_to_new_cli_session(self):
        adapter = NativeAdapter(self.config)
        self.assertIs(adapter.follow_endpoint(self.endpoint, self.project), self.endpoint)
        forked = claude_fixture(self.project, 'forked-cli')
        dump_lines(self.transcript.with_name('forked-cli.jsonl'), forked)
        self.desktop_adopts('forked-cli', prior=[self.endpoint['session_id']])
        moved = adapter.follow_endpoint({**self.endpoint, 'baseline_hash': 'kept'}, self.project)
        self.assertEqual(moved['session_id'], 'forked-cli')
        self.assertEqual(moved['baseline_hash'], 'kept')
        self.assertTrue(moved['path'].endswith('forked-cli.jsonl'))

    def test_codex_uses_the_installed_app_bundle_and_thread_link(self):
        self.config.codex_desktop = True
        sid = self.endpoint['session_id']
        link = 'codex://threads/' + sid
        with patch.object(Path, 'home', return_value=self.root), \
                patch('session_bridge.desktop.sys.platform', 'darwin'), \
                patch('session_bridge.desktop.subprocess.run') as run:
            result = open_codex_session(self.config, sid)
            self.assertEqual(result['status'], 'requested')
            self.assertEqual(result['link'], link)
            run.assert_called_once_with(['/usr/bin/open', '-b', 'com.openai.codex', link],
                                        check=True, capture_output=True, timeout=10)

    def test_codex_deeplink_validates_mode_home_and_id_and_reports_launch_errors(self):
        sid = self.endpoint['session_id']
        with patch.object(Path, 'home', return_value=self.root), patch('session_bridge.desktop.sys.platform', 'darwin'):
            self.assertEqual(open_codex_session(self.config, sid, opener=self.opened.append)['status'], 'disabled')
            self.config.codex_desktop = True
            self.assertEqual(open_codex_session(self.config, '../other?prompt=test', opener=self.opened.append)['status'], 'error')
            with patch('session_bridge.desktop.subprocess.run', side_effect=subprocess.TimeoutExpired('open', 10)):
                self.assertEqual(open_codex_session(self.config, sid, opener=open_codex_thread)['status'], 'error')
        self.assertEqual(open_codex_session(self.config, sid, opener=self.opened.append)['status'], 'disabled')
        self.assertEqual(self.opened, [])


class DesktopQueueTests(BackendFixture):
    def setUp(self):
        super().setUp()
        self.adapter = test_sync.SyncAdapter(self.root)
        self.backend.adapter = self.adapter
        self.binding = self.switch(self.bind(), 'claude')['conversation']

    def sync(self):
        return self.backend.sync_once(self.binding['id'])

    def test_unchanged_legacy_binding_repairs_visibility_after_desktop_exits(self):
        status = {'status': 'waiting', 'message': '请退出 Claude Desktop'}
        with patch.object(self.adapter, 'desktop_registration', side_effect=lambda *a, **k: dict(status), create=True):
            value = self.sync()
            self.assertEqual(value['desktop']['status'], 'waiting')
            status.update(status='registered', message='已注册')
            value = self.sync()
            self.assertEqual(value['desktop']['status'], 'registered')
        self.assertEqual(value['revision'], self.binding['revision'])
        self.assertEqual(self.adapter.convert_count, 1)


class DesktopLinkFlowTests(BackendFixture):
    def setUp(self):
        super().setUp()
        self.adapter = test_sync.SyncAdapter(self.root)
        self.backend.adapter = self.adapter

    def test_switch_to_claude_opens_desktop_and_switch_away_does_not(self):
        calls = []
        def register(endpoint, project, open_app=False):
            calls.append(open_app)
            return {'status': 'opening' if open_app else 'ready', 'message': ''}
        with patch.object(self.adapter, 'desktop_registration', side_effect=register, create=True):
            binding = self.switch(self.bind(), 'claude')['conversation']
            self.assertEqual(binding['desktop']['status'], 'opening')
            self.switch(binding, 'codex', 'request-2')
            self.assertEqual(self.backend.open_desktop(binding['id'])['desktop']['status'], 'opening')
        self.assertEqual(calls, [True, False, True])

    def test_switch_to_codex_requests_desktop_after_import_and_recovers_existing_session(self):
        binding = self.switch(self.bind(), 'claude')['conversation']
        self.adapter.append(binding['endpoints']['claude'], '新的 Claude 消息')
        with patch.object(self.adapter, 'open_codex_desktop', create=True, return_value={'status': 'requested'}) as opener:
            result = self.switch(binding, 'codex', 'import-then-open')
            imported = result['conversation']['endpoints']['codex']
            opener.assert_called_once_with(imported)
            self.assertEqual(result['activation']['desktop']['status'], 'requested')
            self.assertTrue(self.switch(binding, 'codex', 'import-then-open')['replayed'])
            opener.assert_called_once()
            existing = self.switch(result['conversation'], 'codex', 'reopen-without-copying')
            self.assertTrue(existing['reused_existing'])
            opened = self.backend.open_desktop(binding['id'], vendor='codex')
        self.assertEqual(opened['codex_desktop']['status'], 'requested')
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(imported['session_id'], 'original')

    def test_sync_follows_a_desktop_fork_and_keeps_the_old_endpoint(self):
        binding = self.switch(self.bind(), 'claude')['conversation']
        old = binding['endpoints']['claude']
        self.adapter.data[('claude', 'forked')] = self.adapter.data[('claude', old['session_id'])]
        follow = lambda endpoint, project: {**endpoint, 'session_id': 'forked'} if endpoint['session_id'] == old['session_id'] else endpoint
        with patch.object(self.adapter, 'follow_endpoint', side_effect=follow, create=True):
            value = self.backend.sync_once(binding['id'])
        self.assertEqual(value['endpoints']['claude']['session_id'], 'forked')
        self.assertEqual(value['endpoint_history'][-1]['reason'], 'desktop-fork')
        self.assertEqual(value['endpoint_history'][-1]['session_id'], old['session_id'])

    def test_binding_a_desktop_successor_reuses_the_task_and_click_reads_it(self):
        binding = self.switch(self.bind(), 'claude')['conversation']
        endpoint = binding['endpoints']['claude']
        fork = {**endpoint, 'session_id': 'forked'}
        session = self.adapter.read(endpoint, self.root)[0]
        session.session_id = fork['session_id']
        self.adapter.data[('claude', fork['session_id'])] = session
        self.adapter.append(fork, 'Claude Desktop 重试后的新内容')
        with patch.object(self.adapter, 'follow_endpoint', return_value=fork, create=True):
            rebound = self.backend.bind(str(self.root), 'claude', fork['session_id'])
            self.assertEqual(rebound['id'], binding['id'])
            result = self.switch(rebound, 'codex', 'desktop-fork-handoff')['conversation']
        self.assertEqual(result['endpoints']['claude'], self.backend.get(binding['id'])['endpoints']['claude'])
        self.assertEqual(result['endpoints']['claude']['session_id'], fork['session_id'])
        self.assertEqual(result['endpoint_history'][0]['session_id'], endpoint['session_id'])
        self.assertEqual(self.backend.history(binding['id'])['history']['messages'][-1]['text'], 'Claude Desktop 重试后的新内容')
