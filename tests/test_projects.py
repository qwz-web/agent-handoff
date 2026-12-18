import copy
from pathlib import Path
import shlex
import subprocess
from unittest.mock import patch

from session_bridge.backend import APIError, Backend, NativeAdapter
from session_bridge.history import BridgeError
from tests.test_backend import BackendFixture


class ProjectMigrationTests(BackendFixture):
    def setUp(self):
        super().setUp()
        self.current = self.root / '新目录 "中文"; $(test)'
        self.current.mkdir()
        self.old = self.root / '旧目录'
        self.adapter.data[('codex', 'original')].cwd = str(self.old)

    def link(self):
        return self.backend.relocate_project(str(self.current), str(self.old), apply=True)

    def test_preview_then_link_groups_both_vendors_and_survives_restart(self):
        claude = copy.deepcopy(self.adapter.data[('codex', 'original')])
        claude.source, claude.session_id = 'claude', 'old-claude'
        self.adapter.data[('claude', 'old-claude')] = claude
        before = copy.deepcopy(self.adapter.data)
        initial = self.backend.sessions(str(self.current))
        self.assertEqual(initial['sessions'], [])
        pid = initial['project_context']['id']
        preview = self.backend.relocate_project(str(self.current), str(self.old))
        self.assertEqual(preview['session_counts'], {'codex': 1, 'claude': 1})
        self.assertEqual(self.backend.projects.context(str(self.current))['previous_paths'], [])
        self.link()
        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        result = restarted.sessions(str(self.old))
        self.assertEqual(result['project_context']['id'], pid)
        self.assertEqual(result['project'], str(self.current))
        self.assertEqual({s['source'] for s in result['sessions']}, {'codex', 'claude'})
        self.assertTrue(all(not s['original_directory_exists'] for s in result['sessions']))
        self.assertTrue(all(s['current_project_path'] == str(self.current) for s in result['sessions']))
        self.assertEqual(self.adapter.data, before)
        self.assertFalse(self.old.exists())
        with self.assertRaisesRegex(BridgeError, '项目目录不存在'):
            restarted.bind(str(self.old), 'codex', 'original')

    def test_sidebar_removal_is_persistent_and_leaves_history_and_namesakes_intact(self):
        self.old.mkdir()
        namesake = self.root / '另一处' / self.old.name
        namesake.mkdir(parents=True)
        self.backend.sessions(str(namesake))
        first = self.backend.sessions(str(self.old))
        project_id = first['project_context']['id']
        before = self.backend.session_history(str(self.old), 'codex', 'original')
        binding = self.backend.bind(str(self.old), 'codex', 'original')
        self.backend.set_project_sidebar(project_id, True)

        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        result = restarted.sessions(str(self.old))
        self.assertTrue(result['project_context']['sidebar_hidden'])
        choices = {item['path']: item for item in result['project_choices']}
        self.assertTrue(choices[str(self.old)]['sidebar_hidden'])
        self.assertFalse(choices[str(namesake)]['sidebar_hidden'])
        self.assertEqual(restarted.session_history(str(self.old), 'codex', 'original'), before)
        self.assertEqual(restarted.get(binding['id']), binding)
        self.assertTrue(self.old.is_dir())

        restarted.set_project_sidebar(project_id, False)
        self.assertFalse(restarted.sessions(str(self.old))['project_context']['sidebar_hidden'])

    def test_sidebar_removal_survives_project_identity_merge(self):
        self.old.mkdir()
        old_id = self.backend.sessions(str(self.old))['project_context']['id']
        current_id = self.backend.sessions(str(self.current))['project_context']['id']
        self.backend.set_project_sidebar(current_id, True)
        linked = self.link()['project']
        self.assertEqual(linked['id'], old_id)
        result = self.backend.sessions(str(self.old))
        self.assertEqual(result['project'], str(self.current))
        self.assertTrue(result['project_context']['sidebar_hidden'])
        self.assertEqual([s['session_id'] for s in result['sessions']], ['original'])

    def test_missing_remembered_project_keeps_all_history_and_requests_relocation(self):
        self.old.mkdir()
        initial = self.backend.sessions(str(self.old))
        moved = self.root / 'moved-without-updating-native-app'
        self.old.rename(moved)
        result = self.backend.sessions(str(self.old))
        self.assertTrue(result['recovery_required'])
        self.assertEqual(result['project_context']['id'], initial['project_context']['id'])
        self.assertEqual(len(result['sessions']), 1)
        self.assertFalse(result['sessions'][0]['current_directory_exists'])
        self.assertEqual(self.backend.session_history(str(self.old), 'codex', 'original')['total'], 2)
        self.assertEqual(self.adapter.convert_count, 0)
        self.assertFalse(self.old.exists())

    def test_missing_project_refreshes_native_identity_before_showing_recovery(self):
        self.old.mkdir()
        self.backend.projects.observe([{'path': str(self.old), 'name': 'known', 'available': True}],
                                      [{'id': 'same-native-project', 'paths': [str(self.old)]}])
        pid = self.backend.projects.context(str(self.old))['id']
        moved = self.root / 'new-location'
        self.old.rename(moved)
        original = self.adapter.sessions
        def sessions(*args, **kwargs):
            result = original(*args, **kwargs)
            result['project_choices'] = [{'path': str(moved), 'name': 'known', 'available': True}]
            result['native_projects'] = [{'id': 'same-native-project', 'paths': [str(moved)]}]
            return result
        with patch.object(self.adapter, 'sessions', side_effect=sessions):
            result = self.backend.sessions(str(self.old))
        self.assertFalse(result['recovery_required'])
        self.assertEqual(result['project'], str(moved))
        self.assertEqual(result['project_context']['id'], pid)
        self.assertEqual(result['project_context']['previous_paths'], [str(self.old)])
        self.assertEqual(len(result['sessions']), 1)

    def test_stale_native_location_does_not_undo_a_manual_project_location(self):
        self.old.mkdir()
        self.backend.projects.observe([{'path': str(self.old), 'name': 'old', 'available': True}],
                                      [{'id': 'native', 'paths': [str(self.old)]}])
        pid = self.backend.projects.context(str(self.old))['id']
        self.backend.projects.link(str(self.current), str(self.old))
        self.current.rename(self.root / 'moved-again')
        self.backend.projects.observe([{'path': str(self.old), 'name': 'old', 'available': True}],
                                      [{'id': 'native', 'paths': [str(self.old)]}])
        context = self.backend.projects.context(str(self.old))
        self.assertEqual(context['id'], pid)
        self.assertEqual(context['current_path'], str(self.current))
        self.assertFalse(context['available'])

    def test_opening_new_same_named_folder_suggests_but_does_not_merge_old_project(self):
        old = self.root / 'before' / 'same-name'
        old.mkdir(parents=True)
        self.adapter.data[('codex', 'original')].cwd = str(old)
        pid = self.backend.sessions(str(old))['project_context']['id']
        new = self.root / 'after' / old.name
        new.parent.mkdir()
        old.rename(new)
        result = self.backend.sessions(str(new))
        self.assertEqual(result['sessions'], [])
        self.assertIn(str(old), result['migration_candidates'])
        self.assertNotEqual(result['project_context']['id'], pid)
        self.assertTrue(any(p['id'] == pid for p in result['missing_projects']))
        self.assertEqual(self.backend.projects.context(str(old))['current_path'], str(old))
        self.backend.relocate_project(str(new), str(old), apply=True)
        self.assertEqual(self.backend.sessions(str(new))['project_context']['id'], pid)

    def test_repeated_manual_move_preview_includes_every_earlier_directory(self):
        self.old.mkdir()
        claude = copy.deepcopy(self.adapter.data[('codex', 'original')])
        claude.source, claude.session_id = 'claude', 'old-claude'
        self.adapter.data[('claude', 'old-claude')] = claude
        pid = self.backend.sessions(str(self.old))['project_context']['id']
        self.old.rmdir()
        self.link()
        final = self.root / 'completely-different-name'
        self.current.rename(final)
        missing = self.backend.sessions(str(self.current))
        self.assertTrue(missing['recovery_required'])
        self.assertEqual(len(missing['sessions']), 2)
        preview = self.backend.relocate_project(str(final), str(self.current))
        self.assertEqual(preview['session_counts'], {'codex': 1, 'claude': 1})
        self.assertEqual(set(preview['retained_paths']), {str(self.old), str(self.current)})
        self.assertIsNone(self.backend.projects.context(str(final)))
        self.backend.relocate_project(str(final), str(self.current), apply=True)
        restarted = Backend(self.config, self.adapter)
        self.addCleanup(restarted.close)
        result = restarted.sessions(str(self.old))
        self.assertEqual(result['project_context']['id'], pid)
        self.assertEqual(result['project'], str(final))
        self.assertEqual(len(result['sessions']), 2)
        self.assertFalse(result['recovery_required'])

    def test_unknown_missing_path_does_not_invent_a_project(self):
        unknown = self.root / 'never-registered'
        with self.assertRaisesRegex(BridgeError, '项目目录不存在'):
            self.backend.sessions(str(unknown))
        self.assertIsNone(self.backend.projects.context(str(unknown)))

    def test_lightweight_status_reports_directory_loss_without_changing_identity(self):
        self.old.mkdir()
        pid = self.backend.sessions(str(self.old))['project_context']['id']
        self.old.rmdir()
        status = self.backend.project_status(str(self.old))['project']
        self.assertFalse(status['available'])
        self.assertEqual(status['id'], pid)

    def test_native_identity_tracks_multiple_moves_without_merging_namesakes(self):
        old = self.root / 'first'
        old.mkdir()
        self.backend.projects.observe([{'path': str(old), 'name': '同名项目', 'available': True}],
                                      [{'id': 'native-one', 'paths': [str(old)]}])
        pid = self.backend.projects.context(str(old))['id']
        moved = self.root / 'second'
        old.rename(moved)
        self.backend.projects.observe([{'path': str(moved), 'name': '同名项目', 'available': True}],
                                      [{'id': 'native-one', 'paths': [str(moved)]}])
        self.assertEqual(self.backend.projects.context(str(old))['current_path'], str(moved))
        self.assertEqual(self.backend.projects.context(str(moved))['id'], pid)
        final = self.root / 'third'
        moved.rename(final)
        self.backend.projects.observe([{'path': str(final), 'name': '同名项目', 'available': True}],
                                      [{'id': 'native-one', 'paths': [str(final)]}])
        self.assertEqual(set(self.backend.projects.context(str(final))['previous_paths']), {str(old), str(moved)})
        self.assertEqual(self.backend.projects.context(str(final))['id'], pid)
        self.backend.projects.observe([{'path': str(final), 'name': '已改名', 'available': True}],
                                      [{'id': 'native-one', 'paths': [str(final)]}])
        self.assertEqual(self.backend.projects.context(str(final))['name'], '已改名')
        self.backend.projects.observe([{'path': str(self.current), 'name': '同名项目', 'available': True}],
                                      [{'id': 'native-two', 'paths': [str(self.current)]}])
        self.assertNotEqual(self.backend.projects.context(str(self.current))['id'], pid)

    def test_multiple_active_roots_are_not_inferred_as_a_move(self):
        self.old.mkdir()
        self.backend.projects.observe([{'path': str(self.old), 'name': 'old', 'available': True}],
                                      [{'id': 'native', 'paths': [str(self.old)]}])
        self.backend.projects.observe([{'path': str(self.current), 'name': 'new', 'available': True}],
                                      [{'id': 'native', 'paths': [str(self.old), str(self.current)]}])
        self.assertNotEqual(self.backend.projects.context(str(self.current))['id'], self.backend.projects.context(str(self.old))['id'])

    def test_alias_cannot_be_taken_from_another_project_and_can_be_unlinked(self):
        self.link()
        other = self.root / 'other'
        other.mkdir()
        with self.assertRaisesRegex(BridgeError, '已关联到其他项目'):
            self.backend.relocate_project(str(other), str(self.old), apply=True)
        self.backend.unlink_project(str(self.current), str(self.old))
        self.assertEqual(self.backend.sessions(str(self.current))['sessions'], [])
        self.assertFalse(self.old.exists())

    def test_rejects_relative_equal_and_nested_migration_paths(self):
        for previous in ('relative', str(self.current), str(self.current / 'nested'), str(self.root)):
            with self.subTest(previous=previous), self.assertRaises(BridgeError):
                self.backend.relocate_project(str(self.current), previous, apply=True)
        with self.assertRaises(APIError):
            self.backend.relocate_project(str(self.current), str(self.old), apply=1)

    def test_file_reference_maps_exact_relative_path_and_rejects_escape(self):
        self.link()
        document = self.current / '中文 文件.md'
        document.write_text('current content')
        resolved = self.backend.resolve_project_file(str(self.current), str(self.old / document.name))
        self.assertEqual(resolved['path'], str(document))
        self.assertTrue(resolved['exists'])
        self.assertTrue(resolved['moved'])
        self.assertFalse(self.backend.resolve_project_file(str(self.current), str(self.old / 'missing.md'))['exists'])
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'secret').write_text('private')
        (self.current / 'escape').symlink_to(outside, target_is_directory=True)
        for path in (self.old / '../outside/secret', self.old / 'escape/secret', self.root / '旧目录-other/secret'):
            with self.subTest(path=path), self.assertRaises(APIError):
                self.backend.resolve_project_file(str(self.current), str(path))

    def test_codex_continuation_is_quoted_fork_command_and_never_executes_it(self):
        self.link()
        before = copy.deepcopy(self.adapter.data)
        binary = self.config.codex_bin  # resolved from PATH or the desktop app bundle
        with patch('session_bridge.backend.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='fork --cd')) as run:
            result = self.backend.continuation(str(self.current), str(self.old), 'codex', 'original')
            run.assert_called_once_with([binary, 'fork', '--help'], capture_output=True, text=True, timeout=10, check=True)
        words = shlex.split(result['shell_command'])
        self.assertEqual(words[:4], ['cd', '--', str(self.current), '&&'])
        self.assertEqual(words[-4:], ['fork', 'original', '--cd', str(self.current)])
        self.assertEqual(Path(words[-5]).name, 'codex')
        self.assertIn('CODEX_HOME='+str(self.config.codex_home), words)
        self.assertFalse(result['executed'])
        self.assertEqual(result['mode'], 'fork')
        self.assertEqual(self.adapter.data, before)

    def test_claude_continuation_uses_configured_home_and_new_session(self):
        session = copy.deepcopy(self.adapter.data[('codex', 'original')])
        session.source, session.session_id = 'claude', 'claude-old'
        self.adapter.data[('claude', 'claude-old')] = session
        self.link()
        with patch('session_bridge.backend.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='--resume --fork-session')):
            result = self.backend.continuation(str(self.current), str(self.old), 'claude', 'claude-old')
        words = shlex.split(result['shell_command'])
        self.assertEqual(words[-4:], ['claude', '--resume', 'claude-old', '--fork-session'])
        self.assertIn('CLAUDE_CONFIG_DIR='+str(self.config.claude_home), words)

    def test_continuation_rejects_unrelated_source_or_unsupported_cli(self):
        with self.assertRaises(APIError):
            self.backend.continuation(str(self.current), str(self.old), 'codex', 'original')
        self.link()
        with patch('session_bridge.backend.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='unsupported')):
            with self.assertRaises(APIError):
                self.backend.continuation(str(self.current), str(self.old), 'codex', 'original')

    def test_claude_cwd_transition_requires_saved_association_and_does_not_relax_conversion(self):
        from tests.test_bridge import claude_fixture, dump_lines
        from session_bridge.history import encoded_project
        native = Backend(self.config, NativeAdapter(self.config))
        self.addCleanup(native.close)
        rows = claude_fixture(self.old)
        rows[1]['cwd'] = str(self.current / 'subdirectory')
        path = self.config.claude_home / 'projects' / encoded_project(self.old) / (rows[0]['sessionId']+'.jsonl')
        dump_lines(path, rows)
        with self.assertRaises(BridgeError):
            native.session_history(str(self.old), 'claude', rows[0]['sessionId'])
        native.projects.link(str(self.current), str(self.old))
        result = native.session_history(str(self.old), 'claude', rows[0]['sessionId'])
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['history']['cwd'], str(self.old))
        endpoint = native.adapter.endpoint('claude', rows[0]['sessionId'], self.old)
        with self.assertRaises(BridgeError):
            native.adapter.read(endpoint, self.old)
        rows[1]['cwd'] = str(self.root / 'unrelated')
        dump_lines(path, rows)
        with self.assertRaises(BridgeError):
            native.session_history(str(self.old), 'claude', rows[0]['sessionId'])
