"""Desktop card identity, branch history and isolated handoff."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from session_bridge.backend import Backend, BackendConfig, NativeAdapter
from session_bridge.history import BridgeError, encoded_project, read_claude, read_jsonl
from tests.test_bridge import claude_fixture, dump_lines
from tests.test_codex_to_claude import claude_turn


class DesktopBranchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        home = self.root / '.codex'
        home.mkdir()
        self.config = BackendConfig(self.root / 'state', home, self.root / '.claude', desktop_support='auto',
                                    env=dict(HOME=str(self.root), USERPROFILE=str(self.root),
                                             CODEX_HOME=str(home), PATH=os.environ['PATH']))
        self.adapter = NativeAdapter(self.config)
        self.support = self.root / 'Library/Application Support/Claude-3p'

    def transcript(self, cwd=None, parent=None):
        cwd = cwd or self.project
        rows = claude_fixture(cwd)
        path = self.config.claude_home / 'projects' / encoded_project(cwd) / (rows[0]['sessionId'] + '.jsonl')
        if parent:
            inherited = read_jsonl(parent)
            rows[0]['parentUuid'] = inherited[-1]['uuid']
            rows[0]['message']['content'] = '分支的新问题'
            rows = inherited + rows
        dump_lines(path, rows)
        os.utime(path, (time.time() - 5,) * 2)
        return path

    def card(self, path, name, *, cwd=None, prior=(), parent=None, archived=False, account='active'):
        directory = self.support / 'claude-code-sessions' / account / 'workspace'
        directory.mkdir(parents=True, exist_ok=True)
        (self.support / 'config.json').write_text('{"lastKnownAccountUuid":"active"}')
        card = dict(sessionId='local_' + name, cliSessionId=path.stem, title='相同标题',
                    priorCliSessionIds=[p.stem for p in prior], cwd=str(cwd or self.project),
                    originCwd=str(cwd or self.project), isArchived=archived)
        if parent:
            card['forkedFromSessionId'] = 'local_' + parent
        target = directory / ('local_' + name + '.json')
        target.write_text(json.dumps(card))
        return target

    def listing(self, scope='project'):
        return self.adapter.sessions(self.project, 'claude', scope)['sessions']

    def test_project_and_recent_match_visible_cards_without_modifying_old_files(self):
        old, retried, current, other = [self.transcript() for _ in range(4)]
        self.card(current, 'current', prior=[old, retried])
        self.card(other, 'separate')
        self.card(self.transcript(), 'archived', archived=True)
        self.card(self.transcript(), 'other-account', account='other')
        self.transcript()  # a CLI transcript without a Desktop card
        before = {p: p.read_bytes() for p in old.parent.glob('*.jsonl')}
        for scope in ['project', 'recent']:
            items = self.listing(scope)
            self.assertCountEqual([i['session_id'] for i in items], [current.stem, other.stem])
            self.assertEqual({i['title'] for i in items}, {'相同标题'})
            row = next(i for i in items if i['session_id'] == current.stem)
            self.assertCountEqual(row['prior_session_ids'], [old.stem, retried.stem])
        self.assertEqual({p: p.read_bytes() for p in old.parent.glob('*.jsonl')}, before)

    def test_independent_card_takes_priority_over_a_prior_id_and_ambiguous_aliases(self):
        shared, original, first, second = [self.transcript() for _ in range(4)]
        self.card(original, 'original')
        self.card(first, 'first', prior=[shared, original])
        self.card(second, 'second', prior=[shared])
        items = self.listing()
        self.assertCountEqual([i['session_id'] for i in items], [original.stem, first.stem, second.stem])
        self.assertFalse(any(i.get('prior_session_ids') for i in items))

    def test_empty_desktop_does_not_resurrect_removed_transcripts(self):
        one = self.transcript()
        self.assertEqual(self.listing()[0]['session_id'], one.stem)  # no Desktop installed
        card = self.card(one, 'only')
        card.unlink()
        self.assertEqual(self.listing(), [])
        self.config.desktop_support = None
        self.assertEqual(self.listing()[0]['session_id'], one.stem)

    def test_open_from_an_old_binding_follows_the_current_desktop_card(self):
        old, current = self.transcript(), self.transcript()
        self.card(old, 'conversation')
        backend = Backend(self.config)
        self.addCleanup(backend.close)
        task = backend.bind(str(self.project), 'claude', old.stem)
        self.card(current, 'conversation', prior=[old])
        self.assertEqual(backend.sessions(str(self.project), 'claude')['sessions'][0]['session_id'], current.stem)
        self.assertEqual(backend.get(task['id'])['endpoints']['claude']['session_id'], old.stem)
        with patch.object(backend.adapter, 'desktop_registration', return_value={'status': 'registered'}) as open_card:
            result = backend.open_desktop(task['id'])
        self.assertEqual(open_card.call_args.args[0]['session_id'], current.stem)
        self.assertEqual(result['endpoint_history'][-1]['session_id'], old.stem)
        self.assertEqual(backend.get(task['id'])['endpoints']['claude']['session_id'], current.stem)

    def test_inherited_worktree_fork_keeps_own_id_history_and_directory(self):
        cwd = self.project / '.claude/worktrees/demo'
        cwd.mkdir(parents=True)
        parent = self.transcript(cwd)
        fork = self.transcript(cwd, parent)
        self.card(parent, 'original', cwd=cwd)
        self.card(fork, 'child', cwd=cwd, parent='original')
        items = self.listing()
        self.assertCountEqual([i['session_id'] for i in items], [parent.stem, fork.stem])
        for item in items:
            self.assertEqual(item['cwd'], str(cwd))
            self.assertEqual(item['project_root'], str(self.project))
            self.assertTrue(item['is_worktree'])
            self.assertEqual(item['is_fork'], item['session_id'] == fork.stem)
            endpoint = self.adapter.endpoint('claude', item['session_id'], cwd)
            self.assertEqual(item['path'], endpoint['path'])
            preview, _ = self.adapter.preview(endpoint, cwd, include_tools=True)
            session = self.adapter.read(endpoint, cwd)[0]
            self.assertEqual(session.session_id, item['session_id'])
            self.assertEqual(session.messages, preview.messages)
            self.assertEqual(len(session.messages), 4 if item['is_fork'] else 2)

    def test_reject_unrelated_or_disconnected_history_even_with_matching_filenames(self):
        parent = self.transcript()
        fork = self.transcript(parent=parent)
        self.card(parent, 'original', account='other')
        self.card(fork, 'child', parent='original')
        with self.assertRaisesRegex(BridgeError, '多个 sessionId'):
            read_claude(fork)
        self.card(parent, 'original', cwd=self.root / 'wrong')
        with self.assertRaisesRegex(BridgeError, '多个 sessionId'):
            read_claude(fork)
        self.card(parent, 'original')
        rows = read_jsonl(fork)
        rows[2]['parentUuid'] = None
        dump_lines(fork, rows)
        with self.assertRaisesRegex(BridgeError, '多个 sessionId'):
            read_claude(fork)

    @unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'requires installed Codex')
    def test_official_import_and_append_on_child_leave_the_parent_untouched(self):
        parent = self.transcript()
        fork = self.transcript(parent=parent)
        self.card(parent, 'original')
        self.card(fork, 'child', parent='original')
        before = parent.read_bytes()
        backend = Backend(self.config)
        self.addCleanup(backend.close)
        task = backend.bind(str(self.project), 'claude', fork.stem)
        first = backend.switch(task['id'], 'codex', 0, 'first')
        self.assertEqual(first['conversion']['source_session_id'], fork.stem)
        self.assertEqual(backend.history(task['id'])['total'], 4)
        claude_turn(fork, '继续分支', '分支完成')
        os.utime(fork, (time.time() - 5,) * 2)
        second = backend.switch(task['id'], 'codex', first['conversation']['revision'], 'next')
        self.assertEqual(first['activation']['session_id'], second['activation']['session_id'])
        self.assertEqual(backend.history(task['id'])['total'], 6)
        self.assertEqual(second['conversation']['endpoints']['claude']['session_id'], fork.stem)
        self.assertEqual(parent.read_bytes(), before)
