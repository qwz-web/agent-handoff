import copy
import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

from session_bridge.backend import Backend, NativeAdapter
from session_bridge.history import BridgeError, SessionBusy, read_claude
from tests.test_backend import BackendFixture, FakeAdapter
from tests.test_bridge import claude_fixture, dump_lines


class SyncAdapter(FakeAdapter):
    def rename(self, endpoint, project, title, snapshot):
        self.data[(endpoint['vendor'], endpoint['session_id'])].title = title


class SyncTests(BackendFixture):
    def setUp(self):
        super().setUp()
        self.adapter = SyncAdapter(self.root)
        self.backend.adapter = self.adapter
        self.binding = self.switch(self.bind(), 'claude')['conversation']

    def session(self, vendor):
        endpoint = self.backend.get(self.binding['id'])['endpoints'][vendor]
        return self.adapter.data[(vendor, endpoint['session_id'])]

    def sync(self):
        return self.backend.sync_once(self.binding['id'])

    def settle(self):
        self.sync()
        return self.sync()

    def test_titles_sync_both_directions_without_conversion_or_id_changes(self):
        original = copy.deepcopy(self.binding['endpoints'])
        self.session('codex').title = 'Codex 改名'
        self.assertEqual(self.sync()['sync']['status'], 'pending')
        result = self.sync()
        self.assertEqual(result['title'], 'Codex 改名')
        self.assertEqual(self.session('claude').title, 'Codex 改名')
        self.session('claude').title = 'Claude 再改名'
        self.assertEqual(self.settle()['title'], 'Claude 再改名')
        self.assertEqual(self.session('codex').title, 'Claude 再改名')
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(result['revision'], self.binding['revision'])
        for v in original:
            self.assertEqual(result['endpoints'][v]['session_id'], original[v]['session_id'])
        for _ in range(3):
            self.assertEqual(self.sync()['sync']['status'], 'synced')

    def test_middle_edit_and_repeated_retries_preserve_bound_target(self):
        old = copy.deepcopy(self.session('claude'))
        for n in range(4):
            self.session('codex').messages[0].text = f'第 {n} 次修改'
            result = self.settle()
            self.assertEqual(result['sync']['status'], 'conflict')
            self.assertEqual(result['sync']['error_code'], 'diverged_histories')
            self.assertEqual(result['revision'], self.binding['revision'])
            self.assertEqual(self.session('claude'), old)
            self.assertNotIn('endpoint_history', result)
        self.assertEqual(self.adapter.convert_count, 1)

    def test_regeneration_and_truncation_do_not_create_codex_threads(self):
        old = copy.deepcopy(self.session('codex'))
        self.session('claude').messages[-1].text = '重新生成的新回答'
        self.assertEqual(self.settle()['sync']['status'], 'conflict')
        self.session('claude').messages.pop()
        self.assertEqual(self.settle()['sync']['status'], 'conflict')
        self.assertEqual(self.session('codex'), old)
        self.assertEqual(self.adapter.convert_count, 1)

    def test_two_sided_history_edits_are_not_overwritten(self):
        self.session('codex').messages[0].text = 'Codex 修改'
        self.session('claude').messages[0].text = 'Claude 修改'
        result = self.settle()
        self.assertEqual(result['sync']['status'], 'conflict')
        self.assertEqual(result['sync']['error_code'], 'diverged_histories')
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(self.session('codex').messages[0].text, 'Codex 修改')
        self.assertEqual(self.session('claude').messages[0].text, 'Claude 修改')

    def test_two_different_titles_conflict_and_matching_titles_recover(self):
        self.session('codex').title = '名字 A'
        self.session('claude').title = '名字 B'
        self.assertEqual(self.sync()['sync']['status'], 'conflict')
        self.session('claude').title = '名字 A'
        self.assertEqual(self.settle()['sync']['status'], 'synced')
        self.assertEqual(self.backend.get(self.binding['id'])['title'], '名字 A')

    def test_desktop_title_changes_sync_to_native_title_and_other_vendor(self):
        desktop = {'title': '登录任务'}
        def title_state(endpoint, project, snapshot):
            result = {'native': snapshot[0].title}
            if endpoint['vendor'] == 'claude':
                result['desktop'] = desktop['title']
            return result
        original_rename = self.adapter.rename
        def rename(endpoint, project, title, snapshot):
            original_rename(endpoint, project, title, snapshot)
            if endpoint['vendor'] == 'claude':
                desktop['title'] = title
        with patch.object(self.adapter, 'title_state', side_effect=title_state, create=True), patch.object(self.adapter, 'rename', side_effect=rename):
            self.sync()  # Discover a newly added Desktop metadata source.
            desktop['title'] = '从 Desktop 改名'
            result = self.settle()
            self.assertEqual(result['title'], '从 Desktop 改名')
            self.assertEqual(self.session('codex').title, '从 Desktop 改名')
            self.assertEqual(self.session('claude').title, '从 Desktop 改名')
            self.assertEqual(self.sync()['sync']['status'], 'synced')

    def test_busy_session_waits_without_writing(self):
        self.session('codex').title = '新标题'
        self.adapter.busy = True
        self.assertEqual(self.sync()['sync']['status'], 'waiting')
        self.assertEqual(self.session('claude').title, '登录任务')
        self.adapter.busy = False
        self.assertEqual(self.settle()['sync']['status'], 'synced')

    def test_changes_during_observation_need_another_stable_check(self):
        self.adapter.append(self.binding['endpoints']['codex'], '第一次改')
        self.sync()
        self.session('codex').messages[-1].text = '第二次改'
        self.assertEqual(self.sync()['sync']['status'], 'pending')
        self.assertEqual(self.adapter.convert_count, 1)
        self.sync()
        self.assertEqual(self.session('claude').messages[-1].text, '第二次改')

    def test_background_sync_survives_restart_and_does_not_require_web_refresh(self):
        self.session('claude').title = '后台自动改名'
        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        restarted.start_sync(interval=0.01)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if restarted.get(self.binding['id'])['title'] == '后台自动改名':
                break
            time.sleep(0.01)
        self.assertEqual(self.session('codex').title, '后台自动改名')
        self.assertEqual(restarted.get(self.binding['id'])['sync']['status'], 'synced')

    def test_concurrent_sync_workers_only_convert_once(self):
        self.adapter.append(self.binding['endpoints']['codex'], '改一次')
        self.sync()
        workers = [threading.Thread(target=self.sync) for _ in range(3)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(self.adapter.convert_count, 1)
        self.assertEqual(self.adapter.append_count, 1)
        self.assertEqual(self.backend.get(self.binding['id'])['sync']['status'], 'synced')

    def test_failed_import_remains_retryable_and_preserves_baselines(self):
        self.adapter.append(self.binding['endpoints']['claude'], '新回复')
        self.sync()
        with patch.object(self.adapter, 'sync_append', side_effect=BridgeError('导入暂时失败')):
            self.assertEqual(self.sync()['sync']['status'], 'error')
        self.assertEqual(self.session('codex').messages[-1].text, '已完成')
        self.assertEqual(self.sync()['sync']['status'], 'synced')
        self.assertEqual(self.session('codex').messages[-1].text, '新回复')

    def test_growth_during_append_only_advances_the_delivered_prefix(self):
        original = self.adapter.sync_append
        def racing(*args, **kwargs):
            report = original(*args, **kwargs)
            self.adapter.append(self.binding['endpoints']['claude'], '转换期间又修改')
            return report
        self.adapter.append(self.binding['endpoints']['claude'], '修改')
        self.sync()
        with patch.object(self.adapter, 'sync_append', side_effect=racing):
            result = self.sync()
        self.assertEqual(result['sync']['status'], 'synced')
        self.assertEqual(result['endpoints']['codex']['session_id'], 'original')
        self.assertEqual(self.session('codex').messages[-1].text, '修改')
        self.assertEqual(self.settle()['sync']['status'], 'synced')
        self.assertEqual(self.session('codex').messages[-1].text, '转换期间又修改')

    def test_independent_chats_are_not_mixed(self):
        self.adapter.data[('codex', 'independent')] = copy.deepcopy(self.session('codex'))
        self.adapter.data[('codex', 'independent')].session_id = 'independent'
        separate = self.backend.bind(str(self.root), 'codex', 'independent')
        self.session('codex').title = '只改已绑定的一条'
        self.settle()
        self.assertEqual(self.backend.get(separate['id'])['title'], '登录任务')
        self.assertEqual(self.adapter.data[('codex', 'independent')].title, '登录任务')


class NativeRevisionTests(BackendFixture):
    def make_claude(self):
        native = NativeAdapter(self.config)
        rows = claude_fixture(self.root)
        endpoint = native.endpoint('claude', rows[0]['sessionId'], self.root)
        path = Path(endpoint['path'])
        dump_lines(path, rows)
        os.utime(path, (time.time() - 3, time.time() - 3))
        return native, endpoint, path, rows

    def test_claude_edit_selects_latest_parent_chain(self):
        native, endpoint, path, rows = self.make_claude()
        more = claude_fixture(self.root, rows[0]['sessionId'])
        more[0]['message']['content'] = '编辑后的问题'
        more[1]['message']['content'] = [{'type': 'text', 'text': '重新回答'}]
        dump_lines(path, rows + more)
        self.assertEqual([m.text for m in read_claude(path).messages], ['编辑后的问题', '重新回答'])
        self.assertIn('请修复登录。', path.read_text())
        more[0]['parentUuid'] = rows[1]['uuid']
        dump_lines(path, rows + more)
        regenerated = copy.deepcopy(more[1])
        regenerated['uuid'] = 'regenerated-answer'
        regenerated['message']['content'] = [{'type': 'text', 'text': '最后一轮重新生成'}]
        dump_lines(path, rows + more + [regenerated])
        self.assertEqual([m.text for m in read_claude(path).messages],
                         ['请修复登录。', '已修复并补上测试。', '编辑后的问题', '最后一轮重新生成'])

    def test_broken_branch_is_not_silently_imported(self):
        native, endpoint, path, rows = self.make_claude()
        rows[-1]['parentUuid'] = 'missing-parent'
        dump_lines(path, rows)
        with self.assertRaisesRegex(BridgeError, '缺少父记录'):
            read_claude(path)
        rows[-1]['parentUuid'] = rows[-1]['uuid']
        dump_lines(path, rows)
        with self.assertRaisesRegex(BridgeError, '父链循环'):
            read_claude(path)

    def test_claude_rename_appends_metadata_and_archives_original(self):
        native, endpoint, path, rows = self.make_claude()
        before = path.read_bytes()
        snapshot = native.read(endpoint, self.root)
        native.rename(endpoint, self.root, '完整新标题' * 40, snapshot)
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(read_claude(path).title, '完整新标题' * 40)
        self.assertEqual([m.text for m in read_claude(path).messages], [m.text for m in snapshot[0].messages])
        archives = list((self.config.state_dir / 'sync-archive').glob('*/source.jsonl'))
        self.assertEqual(archives[0].read_bytes(), before)

    def test_desktop_title_write_waits_for_exit_and_preserves_card_fields(self):
        native, endpoint, path, rows = self.make_claude()
        support = self.root / 'Library/Application Support/Claude-3p'
        support.mkdir(parents=True)
        (support / 'config.json').write_text(json.dumps({'lastKnownAccountUuid': 'current-account'}))
        card_path = support / 'claude-code-sessions/current-account/project/local_test.json'
        card_path.parent.mkdir(parents=True)
        card = {'cliSessionId': endpoint['session_id'], 'cwd': str(self.root), 'title': '旧标题', 'model': 'keep-model'}
        card_path.write_text(json.dumps(card))
        snapshot = native.read(endpoint, self.root)
        self.assertIn('旧标题', native.title_state(endpoint, self.root, snapshot).values())
        before = path.read_bytes()
        with patch('session_bridge.service.desktop_is_running', return_value=True):
            with self.assertRaises(SessionBusy):
                native.rename(endpoint, self.root, '统一标题', snapshot)
        self.assertEqual(path.read_bytes(), before)
        with patch('session_bridge.service.desktop_is_running', return_value=False):
            native.rename(endpoint, self.root, '统一标题', snapshot)
        self.assertEqual(read_claude(path).title, '统一标题')
        self.assertEqual(json.loads(card_path.read_text()), {**card, 'title': '统一标题', 'titleSource': 'custom'})

    def test_open_claude_session_defers_title_write(self):
        native, endpoint, path, rows = self.make_claude()
        registry = self.config.claude_home / 'sessions' / 'test.json'
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({'sessionId': endpoint['session_id'], 'pid': os.getpid(), 'status': 'idle'}))
        snapshot = native.read(endpoint, self.root)
        with self.assertRaises(SessionBusy):
            native.rename(endpoint, self.root, '不得写入', snapshot)
        self.assertEqual(path.read_bytes(), snapshot[1])
        registry.write_text(json.dumps({'sessionId': endpoint['session_id'], 'pid': os.getpid(), 'status': 'running'}))
        with self.assertRaises(SessionBusy):
            native.check_ready(endpoint)


if __name__ == '__main__':
    unittest.main()
