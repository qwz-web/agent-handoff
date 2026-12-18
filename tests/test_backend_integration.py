from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch

from session_bridge.backend import APIError, Backend, BackendConfig
from session_bridge.history import SessionBusy, encoded_project, read_jsonl
from session_bridge.http_server import make_server
from session_bridge.service import to_codex
from tests.test_bridge import claude_fixture, dump_lines


@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'set SESSION_BRIDGE_INTEGRATION=1 to test installed Codex')
class NativeBackendIntegration(unittest.TestCase):
    def test_directory_based_codex_project_reuses_import_after_retargeting(self):
        from session_bridge.rpc import AppServer
        from tests.test_codex_to_claude import event, turn

        with tempfile.TemporaryDirectory(prefix='session-bridge-desktop-project-') as temp:
            root = Path(temp).resolve()
            project = root / '项目'
            worktree = project / '.claude' / 'worktrees' / 'isolated'
            project.mkdir()
            git = ['git', '-C', str(project), '-c', 'core.hooksPath=/dev/null']
            subprocess.run(git + ['init', '--quiet', '--template='], check=True)
            subprocess.run(git + ['-c', 'user.name=Bridge Test', '-c', 'user.email=test@example.invalid',
                                  '-c', 'commit.gpgsign=false', 'commit', '--quiet', '--allow-empty', '-m', 'fixture'], check=True)
            subprocess.run(git + ['worktree', 'add', '--quiet', '--detach', str(worktree)], check=True)
            child = worktree / 'src'
            child.mkdir()
            code_home, claude_home = root / '.codex', root / '.claude'
            code_home.mkdir()
            (code_home / '.codex-global-state.json').write_text(json.dumps({
                'local-projects': {'desktop-project': {'name': project.name, 'rootPaths': [str(project)]}}}))
            binary = shutil.which('codex')
            child_env = {**os.environ, 'HOME': str(root), 'USERPROFILE': str(root)}
            rows = claude_fixture(worktree)
            rows[-1]['cwd'] = str(child)
            sid = rows[0]['sessionId']
            original = claude_home / 'projects' / encoded_project(worktree) / (sid + '.jsonl')
            dump_lines(original, rows)
            original_bytes = original.read_bytes()
            os.utime(original, (time.time() - 3, time.time() - 3))
            backend = Backend(BackendConfig(root / 'backend', code_home, claude_home, binary, env=child_env))
            try:
                bound = backend.bind(str(worktree), 'claude', sid)
                first = backend.switch(bound['id'], 'codex', 0, 'directory-project')
                tid = first['activation']['session_id']
                self.assertEqual(first['activation']['cwd'], str(project))
                self.assertEqual(first['activation']['project_assignment']['project_id'], 'desktop-project')
                self.assertEqual(first['conversation']['project'], str(worktree))
                self.assertEqual(backend.bind(str(project), 'codex', tid)['id'], bound['id'])
                self.assertEqual(original.read_bytes(), original_bytes)
                more = claude_fixture(child, sid)
                more[0]['parentUuid'] = rows[-1]['uuid']
                more[0]['message']['content'] = '工作副本中的下一轮。'
                dump_lines(original, rows + more)
                os.utime(original, (time.time() - 3, time.time() - 3))
                second = backend.switch(bound['id'], 'codex', first['conversation']['revision'], 'directory-append')
                self.assertEqual(second['activation']['session_id'], tid)
                self.assertTrue(second['conversation']['sync']['last_transfer']['in_place'])
                with AppServer(binary, code_home, env=child_env) as rpc:
                    thread = rpc.call('thread/read', {'threadId': tid, 'includeTurns': False})['thread']
                    self.assertEqual(thread['cwd'], str(project))
                messages = backend.history(bound['id'])['history']['messages']
                self.assertEqual([m['text'] for m in messages].count('工作副本中的下一轮。'), 1)
                self.assertEqual(len(messages), 4)
                question, answer = 'Codex 再查边界情况。', '边界情况已覆盖。'
                started, user, assistant, done = turn(42, question, answer)
                rollout = Path(thread['path'])
                self.assertTrue(rollout.resolve().is_relative_to(code_home))
                with rollout.open('a') as handle:
                    for row in (started, user, event('user_message', message=question), assistant,
                                event('agent_message', message=answer), done):
                        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
                old_bytes = original.read_bytes()
                third = backend.switch(bound['id'], 'claude', second['conversation']['revision'], 'worktree-return')
                self.assertEqual(third['activation']['session_id'], sid)
                self.assertEqual(third['activation']['cwd'], str(worktree))
                self.assertTrue(third['conversation']['sync']['last_transfer']['in_place'])
                self.assertTrue(original.read_bytes().startswith(old_bytes))
                self.assertEqual([m['text'] for m in backend.history(bound['id'])['history']['messages']],
                                 [m['text'] for m in messages] + [question, answer])

                registry = claude_home / 'sessions/desktop.json'
                registry.parent.mkdir()
                registry.write_text(json.dumps({'pid': os.getpid(), 'sessionId': sid,
                                                'status': 'idle', 'entrypoint': 'claude-desktop-3p'}))
                more_question, more_answer = '再加一个 Codex 边界用例。', '已增加用例。'
                started, user, assistant, done = turn(43, more_question, more_answer)
                with rollout.open('a') as handle:
                    for row in (started, user, event('user_message', message=more_question), assistant,
                                event('agent_message', message=more_answer), done):
                        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
                before_append = original.read_bytes()
                fourth = backend.switch(bound['id'], 'claude', third['conversation']['revision'], 'open-claude-return')
                self.assertEqual(fourth['activation']['cwd'], str(worktree))
                self.assertEqual(fourth['activation']['session_id'], sid)
                self.assertTrue(fourth['conversation']['sync']['last_transfer']['in_place'])
                self.assertTrue(original.read_bytes().startswith(before_append))
                self.assertEqual(list(original.parent.glob('*.jsonl')), [original])
                self.assertEqual([m['text'] for m in backend.history(bound['id'])['history']['messages']],
                                 [m['text'] for m in messages] + [question, answer, more_question, more_answer])
            finally:
                backend.close()

    def test_claude_worktree_import_joins_native_project_without_changing_cwd(self):
        from session_bridge.rpc import AppServer

        with tempfile.TemporaryDirectory(prefix='session-bridge-native-project-') as temp:
            root = Path(temp).resolve()
            project = root / '项目'
            worktree = project / '.claude' / 'worktrees' / 'isolated'
            worktree.mkdir(parents=True)
            other = root / 'other' / project.name
            other.mkdir(parents=True)
            code_home, claude_home = root / '.codex', root / '.claude'
            code_home.mkdir()
            binary = shutil.which('codex')
            child_env = {**os.environ, 'HOME': str(root), 'USERPROFILE': str(root)}
            with AppServer(binary, code_home, env=child_env) as rpc:
                projects = [rpc.call('project/create', {'name': path.name, 'roots': [{'path': str(path)}],
                                                        'idempotencyKey': key})['project']
                            for path, key in ((other, 'other'), (project, 'correct'))]
            other_id, project_id = (entry['id'] for entry in projects)
            rows = claude_fixture(worktree)
            sid = rows[0]['sessionId']
            original = claude_home / 'projects' / encoded_project(worktree) / (sid + '.jsonl')
            dump_lines(original, rows)
            original_bytes = original.read_bytes()
            os.utime(original, (time.time() - 3, time.time() - 3))
            backend = Backend(BackendConfig(root / 'backend', code_home, claude_home, binary, env=child_env))
            try:
                bound = backend.bind(str(worktree), 'claude', sid)
                result = backend.switch(bound['id'], 'codex', 0, 'assign-worktree')
                activation = result['activation']
                self.assertEqual(activation['project_assignment']['project_id'], project_id)
                self.assertEqual(activation['cwd'], str(worktree))
                tid = activation['session_id']
                with AppServer(binary, code_home, env=child_env) as rpc:
                    thread = rpc.call('thread/read', {'threadId': tid, 'includeTurns': False})['thread']
                    self.assertEqual(thread['cwd'], str(worktree))
                    self.assertEqual(thread['projectId'], project_id)
                    listed = list(rpc.pages('thread/list', {'projectId': project_id, 'limit': 100}))
                    self.assertIn(tid, {entry['id'] for entry in listed})
                    rpc.call('thread/metadata/update', {'threadId': tid, 'projectId': ''})
                # Existing imports can be grouped by reopening, without a new import.
                reopened = backend.open_desktop(bound['id'], 'codex')
                self.assertEqual(reopened['project_assignment']['project_id'], project_id)
                self.assertEqual(reopened['endpoints']['codex']['session_id'], tid)
                self.assertEqual(reopened['revision'], result['conversation']['revision'])
                with AppServer(binary, code_home, env=child_env) as rpc:
                    rpc.call('thread/metadata/update', {'threadId': tid, 'projectId': other_id})
                self.assertNotIn('project_assignment', backend.open_desktop(bound['id'], 'codex'))
                with AppServer(binary, code_home, env=child_env) as rpc:
                    self.assertEqual(rpc.call('thread/read', {'threadId': tid, 'includeTurns': False})['thread']['projectId'], other_id)
                self.assertEqual(original.read_bytes(), original_bytes)
            finally:
                backend.close()

    def test_paginated_codex_roundtrip_writer_lock_archive_and_delete(self):
        from session_bridge.rpc import AppServer
        from tests.test_codex_to_claude import claude_turn
        with tempfile.TemporaryDirectory(prefix='same-thread-') as temp:
            root = Path(temp).resolve()
            project = root / 'project'
            project.mkdir()
            code, claude = root / '.codex', root / '.claude'
            code.mkdir()
            binary = shutil.which('codex')
            env = {**os.environ, 'HOME': str(root), 'USERPROFILE': str(root), 'CODEX_HOME': str(code)}
            source = claude_fixture(project)
            path = claude / 'projects' / encoded_project(project) / (source[0]['sessionId'] + '.jsonl')
            dump_lines(path, source)
            seed = to_codex(source=path, project=project, state_dir=root / 'seed', codex_home=code,
                            binary=binary, env=env, apply=True)
            tid = seed['target_session_id']
            with AppServer(binary, code, env=env) as rpc:
                thread = rpc.read_thread(tid)
            rollout = Path(thread['path'])
            self.assertTrue(rollout.resolve().is_relative_to(code))
            if thread['historyMode'] == 'legacy':
                # Model the on-disk migration performed by Codex Desktop, then
                # ask the installed app-server to build its own paginated index.
                rows = read_jsonl(rollout)
                rows[0]['payload']['history_mode'] = 'paginated'
                for ordinal, row in enumerate(rows):
                    row['ordinal'] = ordinal
                    payload = row['payload']
                    if payload.get('type') not in ('user_message', 'agent_message'):
                        continue
                    user = payload['type'] == 'user_message'
                    item = {'id': 'item-' + str(ordinal), 'type': 'UserMessage' if user else 'AgentMessage',
                            'content': [{'type': 'text' if user else 'Text', 'text': payload['message']}]}
                    row['payload'] = {'type': 'item_completed', 'item': item, 'thread_id': tid,
                                      'turn_id': 'external-import-turn-1', 'completed_at_ms': 1794628800000}
                dump_lines(rollout, rows)
                with AppServer(binary, code, env=env) as rpc:
                    rpc.call('thread/resume', {'threadId': tid})
            backend = Backend(BackendConfig(root / 'backend', code, claude, binary, env=env))
            try:
                bound = backend.bind(str(project), 'codex', tid)
                one = backend.switch(bound['id'], 'claude', 0, 'initial')['conversation']
                sid = one['endpoints']['claude']['session_id']
                target = Path(one['endpoints']['claude']['path'])
                native = read_jsonl(target)
                more = claude_fixture(project, sid)
                more[0]['parentUuid'] = next(r['uuid'] for r in reversed(native) if r.get('type') == 'assistant')
                more[0]['message']['content'] = '分页会话中的新问题'
                more[1]['message']['content'] = [{'type': 'text', 'text': '分页会话中的新回答'}]
                dump_lines(target, native + more)
                os.utime(target, (time.time() - 3, time.time() - 3))
                with AppServer(binary, code, env=env) as rpc:
                    rpc.call('thread/resume', {'threadId': tid})
                    with self.assertRaises(SessionBusy):
                        backend.switch(bound['id'], 'codex', 1, 'back')
                    self.assertEqual(backend.get(bound['id'])['revision'], 1)
                before = rollout.read_bytes()
                # A process exit after the native append must not send the same
                # suffix again, even if Codex has already refreshed its index.
                with patch.object(backend, 'record_transfer', side_effect=RuntimeError('interrupted')):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        backend.switch(bound['id'], 'codex', 1, 'back')
                committed = rollout.read_bytes()
                self.assertGreater(len(committed), len(before))
                two = backend.switch(bound['id'], 'codex', 1, 'back')
                self.assertEqual(rollout.read_bytes(), committed)
                self.assertEqual(two['activation']['session_id'], tid)
                self.assertTrue(rollout.read_bytes().startswith(before))
                self.assertEqual(list(code.glob('sessions/**/*.jsonl')), [rollout])
                self.assertEqual([m['text'] for m in backend.history(bound['id'])['history']['messages']],
                                 ['请修复登录。', '已修复并补上测试。', '分页会话中的新问题', '分页会话中的新回答'])
                self.assertTrue(backend.switch(bound['id'], 'claude', 2, 'again')['reused_existing'])
                claude_turn(target, '检查目录', '已检查', tool=('pwd', 'directory result'))
                os.utime(target, (time.time() - 3,) * 2)
                more = backend.switch(bound['id'], 'codex', 3, 'tool-append')
                self.assertEqual(more['activation']['session_id'], tid)
                self.assertEqual(more['conversion']['strategy'], 'codex-native-append')
                with AppServer(binary, code, env=env) as rpc:
                    native = rpc.read_thread(tid)
                self.assertEqual(len(native['turns']), 3)
                last = native['turns'][-1]['items']
                self.assertEqual([m['type'] for m in last], ['userMessage', 'agentMessage', 'agentMessage', 'agentMessage'])
                self.assertIn('command: pwd', last[1]['text'])
                self.assertIn('[external_agent_tool_result]\ndirectory result', last[2]['text'])
                self.assertTrue(backend.switch(bound['id'], 'codex', 4, 'repeat-tools')['reused_existing'])
                saved = target.read_bytes()
                with AppServer(binary, code, env=env) as rpc:
                    rpc.call('thread/archive', {'threadId': tid})
                self.assertEqual(backend.get(bound['id'])['endpoints']['codex']['session_id'], tid)
                with AppServer(binary, code, env=env) as rpc:
                    rpc.call('thread/delete', {'threadId': tid})
                self.assertEqual(backend.conversations()['conversations'], [])
                self.assertEqual(target.read_bytes(), saved)
            finally:
                backend.close()

    def test_http_backend_switches_both_ways_with_real_native_data(self):
        with tempfile.TemporaryDirectory(prefix='session-bridge-backend-native-') as temp:
            root = Path(temp).resolve()
            project = root / '同一个 project'
            project.mkdir()
            code_home, claude_home = root / '.codex', root / '.claude'
            code_home.mkdir()
            child_env = {**os.environ, 'HOME': str(root), 'USERPROFILE': str(root)}
            rows = claude_fixture(project)
            for row in rows:
                row['timestamp'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            original = claude_home / 'projects' / encoded_project(project) / (rows[0]['sessionId'] + '.jsonl')
            dump_lines(original, rows)
            original_bytes = original.read_bytes()
            seed = to_codex(source=original, project=project, state_dir=root / 'seed',
                            codex_home=code_home, binary=shutil.which('codex'), env=child_env, apply=True)
            config = BackendConfig(root / 'backend', code_home, claude_home, shutil.which('codex'), env=child_env)
            backend = Backend(config)
            server, token = make_server(backend, 0)
            thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
            thread.start()
            def call(path, body=None):
                request = Request(f'http://127.0.0.1:{server.server_port}' + path,
                                  data=json.dumps(body).encode() if body is not None else None,
                                  headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
                try:
                    with urlopen(request, timeout=30) as response:
                        return json.loads(response.read())
                except HTTPError as exc:
                    raise AssertionError(f'HTTP {exc.code}: {exc.read().decode()}') from exc
            try:
                binding = call('/v1/conversations', {'project': str(project), 'source_vendor': 'codex', 'session_id': seed['target_session_id']})
                base = '/v1/conversations/' + binding['id']
                one = call(base + '/switch', {'target': 'claude', 'expected_revision': 0, 'request_id': 'native-one'})
                self.assertEqual(one['conversation']['active_vendor'], 'claude')
                self.assertEqual(one['conversation']['revision'], 1)
                target = Path(one['conversation']['endpoints']['claude']['path'])
                native = read_jsonl(target)
                last_uuid = next(row['uuid'] for row in reversed(native) if row.get('type') in ('user', 'assistant'))
                more = claude_fixture(project, one['activation']['session_id'])
                more[0]['parentUuid'] = last_uuid
                more[0]['message']['content'] = '再增加退出登录。'
                more[1]['message']['content'] = [{'type': 'text', 'text': '已补上退出登录。'}]
                dump_lines(target, native + more)
                # Simulate a completed native turn without adding a real delay.
                os.utime(target, (time.time() - 3, time.time() - 3))
                two = call(base + '/switch', {'target': 'codex', 'expected_revision': 1, 'request_id': 'native-two'})
                self.assertEqual(two['conversation']['revision'], 2)
                self.assertEqual(two['activation']['session_id'], seed['target_session_id'])
                self.assertEqual(two['conversation']['active_vendor'], 'codex')
                texts = [m['text'] for m in call(base + '/history')['history']['messages']]
                self.assertEqual(texts.count('请修复登录。'), 1)
                self.assertEqual(texts.count('已修复并补上测试。'), 1)
                self.assertEqual(texts.count('再增加退出登录。'), 1)
                self.assertEqual(texts.count('已补上退出登录。'), 1)
                self.assertEqual(len(texts), 4)
                self.assertEqual(original.read_bytes(), original_bytes)
                retry = call(base + '/switch', {'target': 'codex', 'expected_revision': 1, 'request_id': 'native-two'})
                self.assertTrue(retry['replayed'])
                later = claude_fixture(project, one['activation']['session_id'])
                later[0]['parentUuid'] = more[-1]['uuid']
                later[0]['message']['content'] = '再检查登录超时。'
                later[1]['message']['content'] = [{'type': 'text', 'text': '已验证登录超时。'}]
                dump_lines(target, native + more + later)
                os.utime(target, (time.time() - 3, time.time() - 3))
                self.assertEqual(call(base + '/history')['history']['messages'][-1]['text'], '已补上退出登录。')
                three = call(base + '/switch', {'target': 'codex', 'expected_revision': 2, 'request_id': 'native-three'})
                self.assertEqual(three['activation']['session_id'], two['activation']['session_id'])
                self.assertTrue(three['conversation']['sync']['last_transfer']['in_place'])
                self.assertEqual([m['text'] for m in call(base + '/history')['history']['messages']],
                                 texts + ['再检查登录超时。', '已验证登录超时。'])
                # Remove only the isolated rollout, leaving its metadata row.
                rollout = next(code_home.glob('sessions/**/*-' + seed['target_session_id'] + '.jsonl'))
                rollout.unlink()
                self.assertEqual(backend.conversations()['conversations'], [])
                self.assertTrue(target.is_file())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                backend.close()

@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'set SESSION_BRIDGE_INTEGRATION=1 to test installed Codex')
class NativeSyncIntegration(unittest.TestCase):
    def test_real_titles_and_on_demand_history_revisions(self):
        from session_bridge.history import read_claude
        from session_bridge.rpc import AppServer
        import copy
        import uuid
        work = Path(__file__).resolve().parents[1] / 'work'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='native-sync-', dir=work) as temp:
            root = Path(temp).resolve()
            project = root / '临时项目'
            project.mkdir()
            code_home, claude_home = root / '.codex', root / '.claude'
            code_home.mkdir()
            child_env = {**os.environ, 'HOME': str(root), 'USERPROFILE': str(root)}
            binary = shutil.which('codex')
            rows = claude_fixture(project)
            for row in rows:
                row['timestamp'] = datetime.now(timezone.utc).isoformat()
            original = claude_home / 'projects' / encoded_project(project) / (rows[0]['sessionId'] + '.jsonl')
            dump_lines(original, rows)
            common = dict(source=original, project=project, state_dir=root / 'seed',
                          codex_home=code_home, binary=binary, env=child_env, apply=True)
            seed = to_codex(**common)
            tid = seed['target_session_id']
            with AppServer(binary, code_home, env=child_env) as rpc:
                rpc.call('thread/name/set', {'threadId': tid, 'name': '原始名称'})
            backend = Backend(BackendConfig(root / 'backend', code_home, claude_home, binary, env=child_env))
            def settle(cid):
                # Native writers require a stable file, no real chat is touched.
                for endpoint in backend.get(cid)['endpoints'].values():
                    if endpoint.get('path'):
                        os.utime(endpoint['path'], (time.time() - 3, time.time() - 3))
                backend.sync_once(cid)
                value = backend.sync_once(cid)
                self.assertEqual(value['sync']['status'], 'synced', value['sync'])
                return value
            def handoff(value, target):
                endpoint = value['endpoints']['claude']
                os.utime(endpoint['path'], (time.time() - 3, time.time() - 3))
                return backend.switch(value['id'], target, value['revision'], str(uuid.uuid4()))['conversation']
            try:
                bound = backend.bind(str(project), 'codex', tid)
                paired = backend.switch(bound['id'], 'claude', 0, 'initial-pair')['conversation']
                first_claude = Path(paired['endpoints']['claude']['path'])
                with AppServer(binary, code_home, env=child_env) as rpc:
                    rpc.call('thread/name/set', {'threadId': tid, 'name': 'Codex 修改后的名称'})
                value = settle(bound['id'])
                self.assertEqual(read_claude(first_claude).title, 'Codex 修改后的名称')
                self.assertEqual(value['title'], 'Codex 修改后的名称')
                with first_claude.open('a') as handle:
                    handle.write(json.dumps({'type': 'custom-title', 'sessionId': paired['endpoints']['claude']['session_id'],
                                             'customTitle': 'Claude 修改后的名称'}, ensure_ascii=False) + '\n')
                value = settle(bound['id'])
                with AppServer(binary, code_home, env=child_env) as rpc:
                    self.assertEqual(rpc.read_thread(tid)['name'], 'Claude 修改后的名称')
                self.assertEqual(value['endpoints']['codex']['session_id'], tid)
                self.assertEqual(value['endpoints']['claude']['path'], str(first_claude))
                # Simulate an equal-length native edit in the isolated fixture.
                # The real app-server must read the revised persisted messages.
                # No user rollout or GUI session is rewritten by this test.
                with AppServer(binary, code_home, env=child_env) as rpc:
                    thread = rpc.read_thread(tid)
                rollout = Path(thread['path'])
                self.assertTrue(rollout.resolve().is_relative_to(root))
                original_text = text = rollout.read_text()
                text = text.replace('请修复登录。', '中间问题已经修改')
                text = text.replace('已修复并补上测试。', '根据修改后的问题重新回答')
                rollout.write_text(text)
                old_claude_bytes = first_claude.read_bytes()
                with self.assertRaises(APIError) as ctx:
                    handoff(value, 'claude')
                self.assertEqual(ctx.exception.code, 'diverged_histories')
                self.assertEqual(first_claude.read_bytes(), old_claude_bytes)
                # Restore only the isolated fixture and exercise a regeneration
                # in the other direction. Neither case may create a new chat.
                rollout.write_text(original_text)
                native_rows = read_jsonl(first_claude)
                answer = copy.deepcopy(next(r for r in native_rows if r.get('type') == 'assistant'))
                answer['uuid'] = str(uuid.uuid4())
                answer['message']['content'] = [{'type': 'text', 'text': '末轮重新生成的最终答案'}]
                dump_lines(first_claude, native_rows + [answer])
                claude_files = set(claude_home.glob('projects/*/*.jsonl'))
                for _ in range(2):
                    with self.assertRaises(APIError) as ctx:
                        handoff(value, 'codex')
                    self.assertEqual(ctx.exception.code, 'diverged_histories')
                self.assertEqual(backend.get(bound['id'])['endpoints'], value['endpoints'])
                self.assertEqual(backend.session_history(str(project), 'codex', tid)['total'], 2)
                self.assertEqual(set(claude_home.glob('projects/*/*.jsonl')), claude_files)
                self.assertEqual(list(code_home.glob('sessions/**/*.jsonl')), [rollout])

                standalone = claude_fixture(project)
                replacement = copy.deepcopy(standalone[-1])
                replacement['uuid'] = str(uuid.uuid4())
                replacement['message']['content'] = [{'type': 'text', 'text': '首次接力采用最新回答'}]
                standalone_path = claude_home / 'projects' / encoded_project(project) / (standalone[0]['sessionId'] + '.jsonl')
                dump_lines(standalone_path, standalone + [replacement])
                first = backend.bind(str(project), 'claude', standalone[0]['sessionId'])
                first = handoff(first, 'codex')
                messages = backend.history(first['id'])['history']['messages']
                self.assertEqual([m['text'] for m in messages], ['请修复登录。', '首次接力采用最新回答'])
            finally:
                backend.close()


if __name__ == '__main__':
    unittest.main()
