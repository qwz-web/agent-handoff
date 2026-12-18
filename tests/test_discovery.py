import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from session_bridge.discovery import discover
from session_bridge.history import BridgeError, encoded_project, read_claude
from tests.test_bridge import claude_fixture, dump_lines


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.code_project = self.root / '代码目录'
        self.chat_project = self.root / '旧的会话目录'
        self.code_project.mkdir()
        self.chat_project.mkdir()
        self.kw = dict(project=self.code_project, claude_home=self.root / '.claude',
                       codex_home=self.root / '.codex', env={'CODEX_THREAD_ID': 'current-chat'})
        self.current = {'id': 'current-chat', 'cwd': str(self.chat_project), 'name': '本次对话',
                        'historyMode': 'paginated', 'updatedAt': 10}

    def rpc(self, rows=(), projects=()):
        patched = patch('session_bridge.discovery.AppServer')
        constructor = patched.start()
        self.addCleanup(patched.stop)
        rpc = constructor.return_value.__enter__.return_value
        rpc.pages.side_effect = lambda method, params: iter(projects if method == 'project/list' else rows)
        rpc.call.return_value = {'thread': self.current}
        return rpc

    def test_current_chat_is_not_hidden_by_code_directory_filter(self):
        rpc = self.rpc()
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'], [])
        self.assertEqual(result['current_session']['session_id'], 'current-chat')
        self.assertEqual(result['related_sessions'][0]['cwd'], str(self.chat_project))
        self.assertFalse(result['related_sessions'][0]['matches_project'])
        self.assertEqual(result['projects'], [])
        self.assertNotIn('cwd', rpc.pages.call_args.args[1])

    def desktop_state(self, assignments, hosts=None):
        home = self.kw['codex_home']
        home.mkdir(exist_ok=True)
        state = {'local-projects': {
            'this-project': {'name': '代码项目', 'rootPaths': [str(self.code_project)]},
            'other-project': {'name': '其他项目', 'rootPaths': [str(self.chat_project)]}},
            'thread-project-assignments': {tid: {'projectKind': 'local', 'projectId': pid}
                                           for tid, pid in assignments.items()},
            'thread-project-membership-host-ids': hosts or {}}
        (home / '.codex-global-state.json').write_text(json.dumps(state, ensure_ascii=False))

    def test_moved_desktop_chat_keeps_name_and_original_cwd(self):
        self.desktop_state({'current-chat': 'this-project'})
        self.current['name'] = 'one_step'
        self.rpc([self.current])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(len(result['sessions']), 1)
        item = result['sessions'][0]
        self.assertEqual(item['title'], 'one_step')
        self.assertEqual(item['cwd'], str(self.chat_project))
        self.assertTrue(item['matches_project'])
        self.assertTrue(item['original_directory_differs'])
        self.assertEqual(result['related_sessions'], [])
        self.assertIn({'name': '代码项目', 'path': str(self.code_project), 'available': True}, result['project_choices'])

    def test_explicit_membership_excludes_chat_moved_to_another_project(self):
        self.desktop_state({'current-chat': 'other-project'})
        self.current['cwd'] = str(self.code_project)
        self.rpc([self.current])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'], [])
        self.assertFalse(result['related_sessions'][0]['matches_project'])

    def test_official_project_membership_includes_originally_different_directory(self):
        self.current['projectId'] = 'runtime-project'
        self.rpc([self.current], projects=[{'id': 'runtime-project', 'name': '运行时项目',
                                          'roots': [{'path': str(self.code_project)}]}])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'][0]['session_id'], 'current-chat')
        self.assertTrue(result['sessions'][0]['original_directory_differs'])
        self.assertEqual(result['sessions'][0]['cwd'], str(self.chat_project))
        self.assertEqual(result['projects'], [str(self.code_project)])

    def test_project_folder_uses_its_own_name_over_another_projects_extra_root(self):
        self.rpc(projects=[
            {'id': 'extra-root', 'name': '其他项目', 'roots': [{'path': str(self.code_project)}]},
            {'id': 'own-project', 'name': self.code_project.name, 'roots': [{'path': str(self.code_project)}]}])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['project_choices'][0]['name'], self.code_project.name)

    def test_remote_membership_cannot_add_a_local_chat_to_this_project(self):
        self.desktop_state({'current-chat': 'this-project'}, {'current-chat': 'remote-machine'})
        self.rpc([self.current])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'], [])

    def test_project_list_is_not_truncated_at_eighty_conversations(self):
        rows = [{'id': 'chat-' + str(i), 'name': '任务 ' + str(i),
                 'cwd': str(self.code_project), 'updatedAt': i} for i in range(125)]
        self.rpc(rows)
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(len(result['sessions']), 125)
        recent = discover(**self.kw, vendor='codex', scope='recent')
        self.assertEqual(len([s for s in recent['sessions'] if not s['is_current']]), 80)

    def test_broken_optional_desktop_state_falls_back_to_directory(self):
        self.kw['codex_home'].mkdir()
        (self.kw['codex_home'] / '.codex-global-state.json').write_text('{')
        row = {'id': 'local-chat', 'name': '目录对话', 'cwd': str(self.code_project)}
        self.rpc([row])
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'][0]['title'], '目录对话')
        self.assertEqual(result['errors'][0]['source'], 'codex-projects')

    def test_older_runtime_can_use_desktop_membership(self):
        self.desktop_state({'current-chat': 'this-project'})
        rpc = self.rpc([self.current])
        def pages(method, params):
            if method == 'project/list':
                raise BridgeError('Method not found')
            return iter([self.current])
        rpc.pages.side_effect = pages
        result = discover(**self.kw, vendor='codex')
        self.assertEqual(result['sessions'][0]['session_id'], 'current-chat')
        self.assertEqual(result['errors'], [])

    def test_recent_has_no_cwd_filter_and_pins_current_chat(self):
        rpc = self.rpc([{'id': 'other', 'cwd': str(self.code_project), 'name': '更新的其他对话', 'updatedAt': 100}])
        result = discover(**self.kw, vendor='codex', scope='recent')
        self.assertNotIn('cwd', rpc.pages.call_args.args[1])
        self.assertEqual([s['session_id'] for s in result['sessions']], ['current-chat', 'other'])
        self.assertTrue(result['sessions'][0]['is_current'])
        self.assertEqual(result['related_sessions'], [])

    def test_current_chat_in_page_is_not_added_twice(self):
        rpc = self.rpc([self.current])
        result = discover(**self.kw, vendor='codex', scope='recent')
        self.assertEqual(len(result['sessions']), 1)
        rpc.call.assert_not_called()

    def test_missing_runtime_chat_is_not_fabricated(self):
        rpc = self.rpc()
        rpc.call.side_effect = BridgeError('thread does not exist in this home')
        result = discover(**self.kw, vendor='codex', scope='recent')
        self.assertEqual(result['sessions'], [])
        self.assertIsNone(result['current_session'])
        self.assertEqual(result['errors'], [])

    def test_recent_works_without_project_path(self):
        self.rpc([self.current])
        result = discover(**{**self.kw, 'project': None}, vendor='codex', scope='recent')
        self.assertIsNone(result['project'])
        self.assertEqual(result['sessions'][0]['session_id'], 'current-chat')

    def test_project_scope_still_requires_an_existing_project(self):
        with self.assertRaisesRegex(BridgeError, '指定项目目录'):
            discover(**{**self.kw, 'project': None}, vendor='codex')
        with self.assertRaisesRegex(BridgeError, '项目目录不存在'):
            discover(**{**self.kw, 'project': self.root / 'does-not-exist'}, vendor='codex')

    def claude_path(self, project):
        rows = claude_fixture(project)
        path = self.kw['claude_home'] / 'projects' / encoded_project(project) / (rows[0]['sessionId'] + '.jsonl')
        dump_lines(path, rows)
        return path

    def test_claude_recent_crosses_project_directories(self):
        one = self.claude_path(self.code_project)
        two = self.claude_path(self.chat_project)
        result = discover(**{**self.kw, 'project': None}, vendor='claude', scope='recent')
        self.assertEqual({s['path'] for s in result['sessions']}, {str(one), str(two)})
        self.assertEqual(set(result['projects']), {str(self.code_project), str(self.chat_project)})

    def test_claude_project_scope_does_not_merge_unrelated_chats(self):
        one = self.claude_path(self.code_project)
        self.claude_path(self.chat_project)
        result = discover(**self.kw, vendor='claude')
        self.assertEqual([s['path'] for s in result['sessions']], [str(one)])
        self.assertEqual(set(result['projects']), {str(self.code_project), str(self.chat_project)})

    def test_claude_project_includes_worktree_even_with_main_project_folder(self):
        main = self.claude_path(self.code_project)
        worktree = self.code_project / '.claude/worktrees/test-branch'
        worktree.mkdir(parents=True)
        branch = self.claude_path(worktree)
        result = discover(**self.kw, vendor='claude')
        self.assertEqual({s['path'] for s in result['sessions']}, {str(main), str(branch)})
        item = next(s for s in result['sessions'] if s['path'] == str(branch))
        self.assertEqual(item['cwd'], str(worktree))
        self.assertEqual(item['project_root'], str(self.code_project))
        self.assertTrue(item['is_worktree'])
        self.assertTrue(item['matches_project'])
        self.assertTrue(item['original_directory_differs'])
        self.assertEqual(result['projects'], [str(self.code_project)])
        self.assertNotIn(str(worktree), [p['path'] for p in result['project_choices']])

    def test_claude_worktree_does_not_merge_sibling_projects_or_regular_subfolders(self):
        other = self.chat_project / '.claude/worktrees/test-branch'
        other.mkdir(parents=True)
        self.claude_path(other)
        self.claude_path(self.code_project / 'ordinary-subfolder')
        self.assertEqual(discover(**self.kw, vendor='claude')['sessions'], [])

    def test_registered_old_directory_includes_claude_worktrees_and_deduplicates_ids(self):
        old = self.root / 'old-root'
        main = self.claude_path(old)
        branch = self.claude_path(old / '.claude/worktrees/branch')
        original = read_claude(main)
        rows = claude_fixture(self.code_project, sid=original.session_id)
        current = self.kw['claude_home'] / 'projects' / encoded_project(self.code_project) / main.name
        dump_lines(current, rows)
        result = discover(**self.kw, vendor='claude', project_paths=[str(old)])
        self.assertEqual(len(result['sessions']), 2)
        self.assertEqual(len({s['session_id'] for s in result['sessions']}), 2)
        self.assertIn(str(branch), [s['path'] for s in result['sessions']])
        self.assertFalse(old.exists())

    def test_registered_old_directory_does_not_override_unrelated_codex_membership(self):
        old = self.root / 'old-root'
        self.current['cwd'] = str(old)
        self.desktop_state({'current-chat': 'other-project'})
        self.rpc([self.current])
        result = discover(**self.kw, vendor='codex', project_paths=[str(old)])
        self.assertEqual(result['sessions'], [])

    def test_registered_old_directory_finds_codex_with_no_native_membership(self):
        old = self.root / 'old-root'
        self.current['cwd'] = str(old)
        self.rpc([self.current])
        result = discover(**self.kw, vendor='codex', project_paths=[str(old)])
        self.assertEqual(len(result['sessions']), 1)
        self.assertEqual(result['sessions'][0]['cwd'], str(old))
        self.assertFalse(result['sessions'][0]['original_directory_exists'])

    def test_explicit_readonly_missing_project_keeps_the_complete_history_list(self):
        old = self.root / 'removed-project'
        rows = [{'id': 'saved-'+str(i), 'cwd': str(old), 'name': 'saved '+str(i)} for i in range(125)]
        self.rpc(rows)
        kwargs = {**self.kw, 'project': old}
        with self.assertRaisesRegex(BridgeError, '项目目录不存在'):
            discover(**kwargs, vendor='codex')
        result = discover(**kwargs, vendor='codex', allow_missing_project=True)
        self.assertEqual(len(result['sessions']), 125)
        self.assertFalse(old.exists())

    def desktop_claude_card(self, transcript, cwd, origin, account='active', **updates):
        support = self.root / 'Library/Application Support/Claude-3p'
        folder = support / ('claude-code-sessions/' + account + '/workspace')
        folder.mkdir(parents=True, exist_ok=True)
        (support / 'config.json').write_text('{"lastKnownAccountUuid":"active"}')
        card = {'cliSessionId': transcript.stem, 'cwd': str(cwd), 'originCwd': str(origin),
                'worktreePath': str(cwd), 'title': 'Desktop 中的名字', 'isArchived': False, **updates}
        path = folder / ('local_' + transcript.stem + '.json')
        path.write_text(json.dumps(card, ensure_ascii=False))
        return path

    def test_claude_desktop_origin_groups_custom_worktree_and_keeps_display_name(self):
        transcript = self.claude_path(self.chat_project)
        self.desktop_claude_card(transcript, self.chat_project, self.code_project)
        result = discover(**self.kw, vendor='claude')
        item = result['sessions'][0]
        self.assertEqual(item['title'], 'Desktop 中的名字')
        self.assertEqual(item['cwd'], str(self.chat_project))
        self.assertEqual(item['project_root'], str(self.code_project))
        self.assertTrue(item['is_worktree'])

    def test_claude_desktop_does_not_use_another_accounts_origin(self):
        transcript = self.claude_path(self.chat_project)
        self.desktop_claude_card(transcript, self.chat_project, self.code_project, account='other')
        self.assertEqual(discover(**self.kw, vendor='claude')['sessions'], [])

    def test_claude_desktop_stale_cwd_cannot_reassign_another_transcript(self):
        transcript = self.claude_path(self.chat_project)
        self.desktop_claude_card(transcript, self.root / 'old-worktree', self.code_project)
        self.assertEqual(discover(**self.kw, vendor='claude')['sessions'], [])

    def test_claude_desktop_archived_chat_is_hidden(self):
        transcript = self.claude_path(self.code_project)
        self.desktop_claude_card(transcript, self.code_project, self.code_project, isArchived=True)
        self.assertEqual(discover(**self.kw, vendor='claude')['sessions'], [])

    def test_claude_project_choices_survive_combined_discovery(self):
        self.rpc()
        self.claude_path(self.code_project)
        result = discover(**self.kw, vendor='both')
        self.assertIn(str(self.code_project), [p['path'] for p in result['project_choices']])

    def test_streaming_partial_tail_does_not_hide_existing_claude_chat(self):
        path = self.claude_path(self.code_project)
        with path.open('a') as handle:
            handle.write('{"type":"assistant","message":')
        result = discover(**self.kw, vendor='claude')
        self.assertEqual(len(result['sessions']), 1)
        self.assertEqual(result['errors'], [])
        # Actual conversion must still reject incomplete data instead of silently
        # pretending a partial conversation is complete.
        with self.assertRaises(BridgeError):
            read_claude(path)

    def test_project_metadata_is_authoritative_over_folder_name(self):
        path = self.claude_path(self.chat_project)
        misleading = self.kw['claude_home'] / 'projects' / encoded_project(self.code_project) / path.name
        misleading.parent.mkdir(parents=True)
        path.rename(misleading)
        result = discover(**self.kw, vendor='claude')
        self.assertEqual(result['sessions'], [])

    def test_invalid_limit_is_rejected(self):
        for value in [0, 201, True]:
            with self.assertRaises(BridgeError):
                discover(**self.kw, vendor='claude', limit=value)
