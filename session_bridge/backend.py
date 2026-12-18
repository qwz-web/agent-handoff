"""Persistent conversation routing shared by HTTP and MCP clients."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
from pathlib import Path
import re
import shlex
import subprocess
import sqlite3
import threading
import time
import uuid

from .history import BridgeError, SessionBusy, WriterBusy, encoded_project, preview_messages, read_claude
from . import service
from .projects import ProjectRegistry, absolute_path


class APIError(BridgeError):
    def __init__(self, code, message, status=400, **details):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details

    def to_dict(self):
        return {'code': self.code, 'message': str(self), **self.details}


def required_string(value, name, max_length=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise APIError('invalid_argument', f'{name} 必须是非空字符串，长度不超过 {max_length}。')
    return value


def vendor_name(value):
    if value not in ('codex', 'claude'):
        raise APIError('invalid_argument', '助手必须是 codex 或 claude。')
    return value


def session_identifier(value):
    value = required_string(value, 'session_id', 160)
    if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise APIError('invalid_argument', 'session_id 含有非法字符。')
    return value


def history_hash(session):
    return service.message_hash(session.messages)


# Context injection was removed; its old bindings stay readable but inert.
RETIRED_LIVE = '上下文接续功能已移除，此任务不再同步；请从原会话重新创建共享任务。'


@dataclass
class BackendConfig:
    state_dir: Path
    codex_home: Path
    claude_home: Path
    codex_bin: str = 'codex'
    desktop_support: str = None
    env: dict = None  # For isolated embedded/test runtimes; never accepted over HTTP.
    codex_desktop: bool = False

    def __post_init__(self):
        from .rpc import resolve_codex_bin
        for name in ('state_dir', 'codex_home', 'claude_home'):
            setattr(self, name, Path(getattr(self, name)).expanduser().resolve())
        # Default `codex` often is not on a terminal or GUI-launched PATH, while
        # the desktop app ships the same CLI inside its bundle.
        self.codex_bin = resolve_codex_bin(self.codex_bin)


class NativeAdapter:
    def __init__(self, config):
        self.config = config
        self.rollout_paths = {}

    def endpoint(self, vendor, session_id, project):
        endpoint = {'vendor': vendor_name(vendor), 'session_id': session_identifier(session_id)}
        if vendor == 'claude':
            path = self.config.claude_home / 'projects' / encoded_project(project) / (session_id + '.jsonl')
            if not path.resolve().is_relative_to(self.config.claude_home / 'projects'):
                raise APIError('invalid_path', 'Claude 会话路径超出配置的数据目录。')
            endpoint['path'] = str(path)
        return endpoint

    def read(self, endpoint, project):
        if endpoint['vendor'] == 'claude':
            return self._read_claude(endpoint, project)
        # Keep the parent process environment untouched during isolated tests.
        from .rpc import AppServer
        from .history import read_codex_thread
        with AppServer(self.config.codex_bin, self.config.codex_home, env=self.config.env) as rpc:
            thread = rpc.read_stable_thread(endpoint['session_id'])
        if thread.get('path'):
            self.rollout_paths[thread['id']] = Path(thread['path'])
        session = read_codex_thread(thread)
        cwd = endpoint.get('cwd', project)
        if Path(session.cwd).resolve() != Path(cwd).resolve():
            from .discovery import claude_worktree_project
            from .sync_native import round_trip_source
            root = claude_worktree_project(project)
            # Recover a handoff interrupted after Codex persisted its new cwd
            # but before the bridge saved the target endpoint.
            if (root != Path(project).resolve() and root == Path(session.cwd).resolve()
                    and round_trip_source(self.config.codex_home, endpoint['session_id'])):
                cwd = root
        return session.check(cwd), service.json_bytes(thread), '.json'

    def _read_claude(self, endpoint, project, *, display_only=False, project_paths=None, include_tools=False):
        path = Path(endpoint['path'])
        raw = service.stable_bytes(path)
        if display_only:
            session = read_claude(path, allow_directory_changes=True, dialogue_only=True,
                                  project_paths=project_paths, preview_tools=include_tools).check(project)
        else:
            session = read_claude(path, project=project)
        if session.session_id != endpoint['session_id']:
            raise APIError('invalid_source', 'Claude 文件中的 sessionId 与选定会话不一致。')
        if service.stable_bytes(path) != raw:
            raise APIError('source_changed', '读取期间 Claude 会话变化，请刷新内容重试。', 409)
        return session, raw, '.jsonl'

    def title_state(self, endpoint, project, snapshot):
        from .sync_native import title_state
        return title_state(self.config, endpoint, project, snapshot)

    def check_ready(self, endpoint):
        # A read snapshot only. Native writes have separate destination guards
        # (e.g. rename's writing=True check).
        if endpoint['vendor'] != 'claude':
            return
        # Stream-JSON SDK processes omit idle/running in the registry. A final
        # assistant record plus a stable file is sufficient for a read snapshot;
        # this exception never authorizes native transcript or title writes.
        from .history import claude_active_records, read_jsonl
        for path in (self.config.claude_home / 'sessions').glob('*.json'):
            record = json.loads(path.read_text())
            if (record.get('sessionId') == endpoint['session_id'] and record.get('entrypoint') == 'sdk-cli'
                    and record.get('status') is None):
                records = claude_active_records(read_jsonl(endpoint['path']))
                last = next((r for r in reversed(records) if r.get('type') in ('user', 'assistant') and not r.get('isMeta')), {})
                if last.get('type') != 'assistant' or (last.get('message') or {}).get('stop_reason') not in ('end_turn', 'stop_sequence', 'max_tokens'):
                    raise SessionBusy('Claude 当前轮次尚未完成，等待接续。')
                if time.time() - Path(endpoint['path']).stat().st_mtime < 1:
                    raise SessionBusy('Claude 记录刚刚更新，等待稳定。')
                return
        from .sync_native import check_claude_idle
        check_claude_idle(self.config, endpoint)
        if time.time() - Path(endpoint['path']).stat().st_mtime < 1:
            raise SessionBusy('Claude 源文件刚刚更新，等待写入稳定。')

    def rename(self, endpoint, project, title, snapshot):
        from .sync_native import rename
        return rename(self, endpoint, project, title, snapshot)

    def sync_convert(self, endpoint, project, snapshot, target, *, generation):
        from .sync_native import convert
        return convert(self, endpoint, project, snapshot, target, generation=generation)

    def sync_append(self, endpoint, destination, project, snapshot, target_snapshot, *, explicit=False):
        from . import codex_append
        from .sync_native import append_codex, append_imported
        if endpoint['vendor'] == 'codex':
            return append_codex(self, endpoint, destination, project, snapshot, target_snapshot, explicit=explicit)
        if explicit and (self.config.codex_home / 'thread-writer-locks' / (destination['session_id'] + '.lock')).exists():
            # The official importer cannot update a loaded thread either.
            with codex_append.writer_lock(self.config, destination['session_id']):
                pass
        report = append_imported(self, endpoint, destination, project, snapshot, target_snapshot)
        if report is not None:
            return report
        return codex_append.append(self, endpoint, destination, project, snapshot, target_snapshot)

    def recover_append(self, source, destination, snapshot, target_snapshot):
        from . import codex_append, sync_native
        recover = sync_native.recover_claude_append if destination['vendor'] == 'claude' else codex_append.recover
        return recover(self.config, source, destination, snapshot, target_snapshot)

    def deleted_endpoint(self, binding):
        from .native_presence import deleted_endpoint
        return deleted_endpoint(self.config, binding, self.rollout_paths)

    def desktop_registration(self, endpoint, project, *, open_app=False):
        from .desktop import registration
        return registration(self.config, endpoint, project, open_app=open_app)

    def open_codex_desktop(self, endpoint):
        from .desktop import open_codex_session
        return open_codex_session(self.config, endpoint['session_id'])

    def assign_codex_project(self, endpoint, claude, cwd, registry):
        """Place an imported chat in its actual Codex project."""
        from .discovery import claude_desktop_catalog, claude_worktree_project, codex_desktop_catalog, project_roots
        from .rpc import AppServer
        from .sync_native import round_trip_source

        thread_id = endpoint['session_id']
        try:
            if not round_trip_source(self.config.codex_home, thread_id):
                return None
            desktop_projects, assignments, errors = codex_desktop_catalog(self.config.codex_home)
            if thread_id in assignments:
                return None
            if errors:
                raise BridgeError('无法读取现有 Codex Desktop 项目归属。')
            desktop, _ = claude_desktop_catalog(self.config.claude_home)
            cwd = str(Path(cwd).resolve())
            origin = desktop.get((claude['session_id'], cwd), {}).get('project_root')
            worktree_root = str(claude_worktree_project(cwd))
            root = str(claude_worktree_project(origin)) if origin else worktree_root
            project = registry.context(root)
            root = project['current_path'] if project else root
            with AppServer(self.config.codex_bin, self.config.codex_home, timeout=8, env=self.config.env) as rpc:
                thread = rpc.call('thread/read', {'threadId': thread_id, 'includeTurns': False})['thread']
                native_cwd = str(Path(thread['cwd']).resolve())
                if thread.get('projectId') or native_cwd not in (cwd, root):
                    return None
                desktop_matches = [p for p in desktop_projects if root in project_roots(p)]
                if desktop_matches:
                    if len(desktop_matches) != 1 or (cwd != root and root != worktree_root):
                        return {'status': 'unmatched', 'message': '当前目录未匹配到唯一的 Codex 项目。'}
                    match = desktop_matches[0]
                    if native_cwd != root:
                        # This Desktop builds its sidebar from the native cwd.
                        # Resume the existing thread without starting a turn.
                        resumed = rpc.call('thread/resume', {'threadId': thread_id, 'cwd': root,
                                                             'excludeTurns': True})['thread']
                        if resumed['id'] != thread_id or str(Path(resumed['cwd']).resolve()) != root:
                            raise BridgeError('Codex 未确认续聊目录。')
                    return {'status': 'assigned', 'cwd': root, 'project_id': match['id'],
                            'project_name': match['name'], 'message': f"已归入 Codex 项目「{match['name']}」。"}
                matches = [p for p in rpc.pages('project/list', {'limit': 100}) if root in project_roots(p)]
                if len(matches) != 1:
                    return {'status': 'unmatched', 'message': '当前目录未匹配到唯一的 Codex 项目。'}
                match = matches[0]
                placed = rpc.call('thread/metadata/update', {'threadId': thread_id, 'projectId': match['id']})['thread']
                if placed.get('projectId') != match['id']:
                    raise BridgeError('Codex 未确认项目归属。')
            name = match['name']
            return {'status': 'assigned', 'project_id': match['id'], 'project_name': name,
                    'message': f'已归入 Codex 项目「{name}」。'}
        except (BridgeError, OSError, ValueError):
            return {'status': 'unavailable', 'message': 'Codex 项目归属暂未确认，可再次打开会话重试。'}

    def follow_endpoint(self, endpoint, project):
        """The same Desktop conversation under its current CLI session id."""
        if endpoint['vendor'] != 'claude':
            return endpoint
        from .sync_native import desktop_successor
        sid = desktop_successor(self.config, endpoint, project)
        if not sid:
            return endpoint
        moved = {**endpoint, **self.endpoint('claude', sid, project)}
        return moved if Path(moved['path']).is_file() else endpoint

    def preview(self, endpoint, project, project_paths=None, *, include_tools=False):
        """Read display history without binding or relaxing conversion checks."""
        if endpoint['vendor'] == 'claude':
            session, _, _ = self._read_claude(endpoint, project, display_only=True, project_paths=project_paths,
                                              include_tools=include_tools)
            return session, False
        from .rpc import AppServer
        from .history import read_codex_thread
        with AppServer(self.config.codex_bin, self.config.codex_home, env=self.config.env) as rpc:
            thread = rpc.read_thread(endpoint['session_id'])
        running = any(t.get('status') in ('inProgress', 'in_progress') for t in thread.get('turns', []))
        return read_codex_thread(thread, allow_running=True).check(project, require_user=False), running

    def describe(self, endpoint, project):
        if endpoint['vendor'] == 'claude':
            for session in self.sessions(project, 'claude')['sessions']:
                if session['session_id'] == endpoint['session_id'] and Path(session['cwd']).resolve() == Path(project).resolve():
                    return {'title': session.get('title') or Path(project).name}
            raise APIError('invalid_source', '未在所选目录找到 Claude 会话。')
        from .rpc import AppServer
        with AppServer(self.config.codex_bin, self.config.codex_home, env=self.config.env) as rpc:
            thread = rpc.call('thread/read', {'threadId': endpoint['session_id'], 'includeTurns': False})['thread']
        if Path(thread['cwd']).resolve() != Path(project).resolve():
            raise APIError('project_mismatch', '所选 Codex 会话属于其他项目。')
        return {'title': thread.get('name') or thread.get('preview') or Path(project).name}

    def sessions(self, project, vendor, scope='project', project_paths=None, allow_missing_project=False):
        return service.list_sessions(project=project, vendor=vendor, claude_home=self.config.claude_home,
                                     codex_home=self.config.codex_home, binary=self.config.codex_bin,
                                     env=self.config.env, scope=scope, project_paths=project_paths,
                                     allow_missing_project=allow_missing_project,
                                     desktop_only=bool(self.config.desktop_support))

    def convert(self, endpoint, project, snapshot, target, dry_run=False):
        common = dict(project=project, state_dir=self.config.state_dir / 'conversions',
                      codex_home=self.config.codex_home, binary=self.config.codex_bin, apply=not dry_run)
        if target == 'codex':
            from .sync_native import claude_single_branch
            if not dry_run and not claude_single_branch(snapshot[1]):
                return self.sync_convert(endpoint, project, snapshot, target,
                                         generation='first-handoff:' + endpoint['session_id'])
            return service.to_codex(**common, source=endpoint['path'], env=self.config.env, expected_raw=snapshot[1])
        # The official read above produced a consistent complete snapshot. Feed
        # exactly that snapshot to the writer instead of reading the source twice.
        session, raw, suffix = snapshot
        if dry_run:
            return {'status': 'preview', 'direction': 'codex-to-claude',
                    'source_session_id': session.session_id, 'message_count': len(session.messages),
                    'desktop_registration': 'requested' if self.config.desktop_support else 'not-requested'}
        path = self.config.state_dir / 'frozen' / (service.digest(raw) + suffix)
        service.create_once(path, raw)
        # Desktop registration is a separate durable step. A running Desktop
        # must not prevent the native transcript from being prepared.
        return self._to_claude(**common, source=path, source_project=endpoint.get('cwd', session.cwd))

    def _to_claude(self, *, project, **kwargs):
        # Only the initial handoff of an unpaired task may replace a deleted
        # target. Bound appends and standalone conversions keep their guards.
        from .native_presence import confirm_claude_deletion

        def deleted(sid):
            return confirm_claude_deletion(self.config, project, self.endpoint('claude', sid, project))

        return service.to_claude(project=project, claude_home=self.config.claude_home,
                                 confirm_deleted=deleted, **kwargs)


class Backend:
    def __init__(self, config, adapter=None):
        self.config = config
        self.adapter = adapter or NativeAdapter(config)
        self.stopping = threading.Event()
        self.workers = {}
        self.worker_lock = threading.Lock()
        self.slots = threading.Semaphore(4)
        config.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = config.state_dir / 'backend.sqlite3'
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations (
                    conversation_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    signature TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (conversation_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    request_id TEXT NOT NULL, signature TEXT NOT NULL, payload TEXT NOT NULL,
                    UNIQUE (conversation_id, request_id)
                );
            ''')
        self.db_path.chmod(0o600)
        self.projects = ProjectRegistry(self.db)
        from .sync import SyncEngine
        self.sync_engine = SyncEngine(self)
        with self.db() as db:
            pending = [json.loads(row[0]) for row in db.execute('SELECT payload FROM jobs')]
        for job in pending:
            if job['status'] not in ('succeeded', 'failed'):
                self._start_job(job['id'])

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _get(self, conversation_id):
        session_identifier(conversation_id)
        with self.db() as db:
            row = db.execute('SELECT payload FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if not row:
            raise APIError('not_found', '没有找到绑定的任务。', 404)
        return json.loads(row[0])

    def get(self, conversation_id):
        return self._checked(self._get(conversation_id))

    def _checked(self, binding, *, locked=False):
        """Recheck under the same lock as native writes before dropping a pair."""
        if binding.get('live', {}).get('enabled') or not hasattr(self.adapter, 'deleted_endpoint'):
            return binding
        vendor = self.adapter.deleted_endpoint(binding)
        if not vendor:
            return binding
        cid = binding['id']
        if not locked:
            with service.state_lock(self.config.state_dir / 'locks' / cid):
                return self._checked(self._get(cid), locked=True)
        self._unlink_locked(cid)
        name = 'Claude' if vendor == 'claude' else 'Codex'
        raise APIError('binding_removed', f'{name} 本地会话已删除，已自动解除共享。另一端的记录已保留。', 404)

    def _unlink_locked(self, conversation_id):
        with self.db() as db:
            db.execute('DELETE FROM conversations WHERE id=?', (conversation_id,))
            db.execute('DELETE FROM jobs WHERE conversation_id=?', (conversation_id,))
            db.execute('DELETE FROM operations WHERE conversation_id=?', (conversation_id,))

    def unlink(self, conversation_id):
        conversation_id = session_identifier(conversation_id)
        with service.state_lock(self.config.state_dir / 'locks' / conversation_id):
            self._unlink_locked(conversation_id)
        return {'status': 'unlinked', 'conversation_id': conversation_id}

    def start_sync(self, interval=3):
        self.sync_engine.start(interval)

    def sync_once(self, conversation_id):
        return self.sync_engine.reconcile(conversation_id)

    def follow_claude(self, binding):
        endpoint = binding['endpoints'].get('claude')
        if not endpoint or not hasattr(self.adapter, 'follow_endpoint'):
            return False
        current = self.adapter.follow_endpoint(endpoint, binding['project'])
        if current['session_id'] == endpoint['session_id']:
            return False
        binding.setdefault('endpoint_history', []).append({
            **endpoint, 'replaced_at': time.time(), 'reason': 'desktop-fork',
            'replacement_session_id': current['session_id']})
        binding['endpoints']['claude'] = current
        return True

    def open_desktop(self, conversation_id, vendor='claude'):
        vendor_name(vendor)
        with service.state_lock(self.config.state_dir / 'locks' / session_identifier(conversation_id)):
            binding = self._checked(self._get(conversation_id), locked=True)
            if vendor == 'codex':
                endpoint = binding['endpoints'].get('codex')
                if not endpoint or not hasattr(self.adapter, 'open_codex_desktop'):
                    raise APIError('invalid_argument', '此任务还没有可打开的 Codex 会话。')
                assignment = self._assign_codex_project(binding)
                if assignment and assignment.get('cwd') and endpoint.get('cwd') != assignment['cwd']:
                    endpoint['cwd'] = assignment['cwd']
                    self.sync_engine.save(binding)
                result = {**binding, 'codex_desktop': self.adapter.open_codex_desktop(endpoint)}
                if assignment is not None:
                    result['project_assignment'] = assignment
                return result
            if 'claude' not in binding['endpoints'] or not hasattr(self.adapter, 'desktop_registration'):
                raise APIError('invalid_argument', '此任务还没有 Claude 会话。')
            if self.follow_claude(binding):
                binding['revision'] += 1
                binding['updated_at'] = time.time()
            binding['desktop'] = self.adapter.desktop_registration(binding['endpoints']['claude'], binding['project'], open_app=True)
            self.sync_engine.save(binding)
            return binding

    def _assign_codex_project(self, binding):
        endpoints = binding['endpoints']
        if 'claude' in endpoints and hasattr(self.adapter, 'assign_codex_project'):
            return self.adapter.assign_codex_project(endpoints['codex'], endpoints['claude'],
                                                     binding['project'], self.projects)
        return None

    def title_state(self, endpoint, project, snapshot):
        if hasattr(self.adapter, 'title_state'):
            return self.adapter.title_state(endpoint, project, snapshot)
        return {'native': snapshot[0].title}

    def _bindings(self):
        with self.db() as db:
            rows = db.execute('SELECT payload FROM conversations ORDER BY rowid DESC').fetchall()
        return [json.loads(row[0]) for row in rows]

    def conversations(self):
        result = []
        for binding in self._bindings():
            try:
                result.append(self._checked(binding))
            except APIError as exc:
                if exc.code not in ('binding_removed', 'not_found'):
                    raise
        return {'conversations': result}

    def sessions(self, project=None, vendor='both', scope='project'):
        if vendor not in ('codex', 'claude', 'both'):
            raise APIError('invalid_argument', 'vendor 必须是 codex、claude 或 both。')
        if scope not in ('project', 'recent'):
            raise APIError('invalid_argument', 'scope 必须是 project 或 recent。')
        context = None
        requested = None
        if scope == 'project' or project is not None:
            path = absolute_path(required_string(project, 'project'))
            requested = path
            context = self.projects.context(path)
            target = context['current_path'] if context else path
            if not Path(target).is_dir():
                # Native apps may already know the new location. Refresh their
                # catalog before deciding that a remembered project is lost.
                catalog = self.adapter.sessions(None, vendor, scope='recent')
                self.projects.observe(catalog.get('project_choices', []), catalog.get('native_projects', []))
                context = self.projects.context(path)
                target = context['current_path'] if context else path
            if not context:
                service.project_path(target)  # Unknown missing paths stay invalid.
            project = Path(target)
        paths = [str(project), *(context['previous_paths'] if context else [])] if project else []
        result = self.adapter.sessions(project, vendor, scope=scope, project_paths=paths,
                                       allow_missing_project=bool(context and not context['available']))
        choices = list(result.get('project_choices', []))
        if project and not any(c['path'] == str(project) for c in choices):
            choices.append({'path': str(project), 'name': context['name'] if context else project.name or str(project),
                            'available': project.is_dir()})
        self.projects.observe(choices, result.get('native_projects', []))
        if project:
            context = self.projects.context(str(project))
            updated_paths = [context['current_path'], *context['previous_paths']]
            if set(updated_paths) != set(paths):
                result = self.adapter.sessions(Path(context['current_path']), vendor, scope=scope, project_paths=updated_paths,
                                               allow_missing_project=not context['available'])
            result['project'] = context['current_path']
        canonical = {}
        entries = self.projects.entries()
        for entry in entries:
            canonical[entry['current_path']] = {'path': entry['current_path'], 'name': entry['name'],
                                               'available': entry['available'], 'project_id': entry['id'],
                                               'previous_paths': entry['previous_paths'],
                                               'sidebar_hidden': entry['sidebar_hidden']}
        result['project_choices'] = sorted(canonical.values(), key=lambda c: (c['name'], c['path']))
        result['projects'] = sorted(canonical)
        result['project_context'] = context
        result['requested_project'] = requested
        result['recovery_required'] = bool(scope == 'project' and context and not context['available'])
        result['missing_projects'] = [entry for entry in entries if not entry['available']]
        candidates = set()
        for item in result.get('sessions', []) + result.get('related_sessions', []):
            cwd = item.get('cwd')
            item['original_directory_exists'] = bool(cwd and Path(cwd).is_dir())
            current = context if scope == 'project' and item.get('matches_project', True) else self.projects.context(item.get('project_root') or cwd) if cwd else None
            if current:
                item['current_project_path'] = current['current_path']
                item['current_directory_exists'] = current['available']
                item['bridge_project_id'] = current['id']
                item['previous_project_paths'] = current['previous_paths']
            if context and cwd and not item['original_directory_exists'] and not item.get('is_worktree') and cwd not in context['previous_paths'] and cwd != context['current_path']:
                if not Path(cwd).is_relative_to(context['current_path']) and not Path(context['current_path']).is_relative_to(cwd):
                    candidates.add(cwd)
        if context and context['available']:
            for entry in result['missing_projects']:
                # A matching name is only a suggestion for user review. It is
                # never evidence for saving or merging project identities.
                names = {entry['name'].casefold(), Path(entry['current_path']).name.casefold()}
                if entry['id'] != context['id'] and names.intersection((context['name'].casefold(), Path(context['current_path']).name.casefold())):
                    old = entry['current_path']
                    if not Path(old).is_relative_to(context['current_path']) and not Path(context['current_path']).is_relative_to(old):
                        candidates.add(old)
        result['migration_candidates'] = sorted(candidates)
        return result

    def project_status(self, project):
        return {'project': self.projects.context(absolute_path(project))}

    def set_project_sidebar(self, project_id, hidden):
        project_id = session_identifier(project_id)
        if type(hidden) is not bool:
            raise APIError('invalid_argument', 'hidden 必须是布尔值。')
        if not self.projects.set_sidebar_hidden(project_id, hidden):
            raise APIError('not_found', '项目列表已变化，请刷新后重试。', 404)
        return {'project_id': project_id, 'sidebar_hidden': hidden}

    def relocate_project(self, current_path, previous_path, apply=False):
        if type(apply) is not bool:
            raise APIError('invalid_argument', 'apply 必须是布尔值。')
        current, previous = absolute_path(current_path), absolute_path(previous_path)
        current = str(service.project_path(current))
        if current == previous or Path(current).is_relative_to(previous) or Path(previous).is_relative_to(current):
            raise APIError('invalid_argument', '请选择不同且互不包含的新旧项目目录。')
        context = self.projects.context(current)
        existing = self.projects.context(previous)
        if existing and existing['current_path'] != previous and (not context or existing['id'] != context['id']):
            raise APIError('project_conflict', '该旧目录已关联到其他项目，请先解除原关联。', 409)
        if Path(previous).is_file():
            raise APIError('invalid_path', '旧项目路径不能是普通文件。')
        paths = [current, previous, *(context['previous_paths'] if context else []),
                 *(existing['previous_paths'] if existing else [])]
        # Preview every affected native identity before saving any association.
        result = self.adapter.sessions(Path(current), 'both', scope='project', project_paths=paths)
        if result.get('errors'):
            raise APIError('discovery_failed', '部分会话来源未能读取，请刷新后再检查关联。', 409)
        sessions = result.get('sessions', [])
        counts = {v: len({s['session_id'] for s in sessions if s['source'] == v}) for v in ('codex', 'claude')}
        if apply:
            context = self.projects.link(current, previous)
        return {'project': context, 'current_path': current, 'previous_path': previous,
                'session_counts': counts, 'applied': apply,
                'retained_paths': sorted(set(paths) - {current}),
                'examples': [{'source': s['source'], 'title': s.get('title') or s['session_id']}
                             for vendor in ('codex', 'claude') for s in [s for s in sessions if s['source'] == vendor][:3]]}

    def unlink_project(self, current_path, previous_path):
        return {'project': self.projects.unlink(current_path, previous_path)}

    def resolve_project_file(self, project, original_path):
        context = self.projects.context(absolute_path(project))
        if not context:
            raise APIError('not_found', '请先打开对应项目。', 404)
        original = Path(absolute_path(original_path))
        roots = sorted([context['current_path'], *context['previous_paths']], key=len, reverse=True)
        origin = next((Path(p) for p in roots if original.is_relative_to(p)), None)
        if origin is None:
            raise APIError('invalid_path', '该引用不属于当前项目的目录范围。')
        root = Path(context['current_path']).resolve()
        target = (root / original.relative_to(origin)).resolve()
        if not target.is_relative_to(root):
            raise APIError('invalid_path', '引用经过符号链接后超出了当前项目目录。')
        return {'original_path': str(original), 'path': str(target), 'exists': target.exists(),
                'is_directory': target.is_dir(), 'moved': target != original}

    def continuation(self, project, original_cwd, source_vendor, session_id):
        current = str(service.project_path(absolute_path(project)))
        original = absolute_path(original_cwd)
        vendor_name(source_vendor); session_identifier(session_id)
        choices = self.sessions(current, source_vendor)['sessions']
        if not any(s['source'] == source_vendor and s['session_id'] == session_id and s.get('cwd') == original for s in choices):
            raise APIError('project_mismatch', '所选会话不属于当前项目。')
        self.session_history(original, source_vendor, session_id, limit=1)
        binary = self.config.codex_bin if source_vendor == 'codex' else 'claude'
        try:
            help_text = subprocess.run([binary, 'fork', '--help'] if source_vendor == 'codex' else [binary, '--help'],
                                       capture_output=True, text=True, timeout=10, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            raise APIError('unsupported_continuation', '无法确认本机助手的接续能力，请先检查 CLI 安装。', 503)
        if source_vendor == 'codex':
            if '--cd' not in help_text or 'fork' not in help_text.lower():
                raise APIError('unsupported_continuation', '当前 Codex CLI 不支持在指定目录创建历史分支。', 409)
            argv = [binary, 'fork', session_id, '--cd', current]
        else:
            if '--fork-session' not in help_text or '--resume' not in help_text:
                raise APIError('unsupported_continuation', '当前 Claude CLI 不支持从历史创建分支。', 409)
            argv = ['claude', '--resume', session_id, '--fork-session']
        environment = ['env', ('CODEX_HOME=' + str(self.config.codex_home)) if source_vendor == 'codex' else ('CLAUDE_CONFIG_DIR=' + str(self.config.claude_home))]
        return {'cwd': current, 'source_vendor': source_vendor, 'source_session_id': session_id,
                'mode': 'fork', 'executed': False,
                'shell_command': 'cd -- ' + shlex.quote(current) + ' && ' + shlex.join(environment + argv)}

    def bind(self, project, source_vendor, session_id, title=None):
        project = service.project_path(required_string(project, 'project'))
        source_vendor = vendor_name(source_vendor)
        if title is not None:
            required_string(title, 'title', 200)
        endpoint = self.adapter.endpoint(source_vendor, session_id, project)
        # Repeated binding from either endpoint finds the same logical task.
        with service.state_lock(self.config.state_dir / 'locks' / 'bind'):
            for old in self._bindings():
                known = old['endpoints'].get(source_vendor)
                if not known or known.get('cwd', old['project']) != str(project) or old.get('live', {}).get('enabled'):
                    continue
                if known['session_id'] == session_id:
                    return self._checked(old)
                if source_vendor == 'claude' and self.follow_claude(old) and old['endpoints']['claude']['session_id'] == session_id:
                    # Let the requested switch save the new endpoint and its revision together.
                    return self._get(old['id'])
            try:
                snapshot = self.adapter.read(endpoint, project)
                session = snapshot[0]
                baseline, inferred_title = history_hash(session), session.title
                endpoint['baseline_title_sources'] = self.title_state(endpoint, project, snapshot)
            except SessionBusy:
                # Binding only records identity. The queued handoff waits for history to settle.
                metadata = self.adapter.describe(endpoint, project)
                baseline, inferred_title = None, metadata['title']
            endpoint['baseline_title'] = inferred_title
            endpoint['baseline_hash'] = baseline
            value = {'id': str(uuid.uuid4()), 'project': str(project),
                     'title': title or inferred_title or project.name, 'active_vendor': source_vendor,
                     'revision': 0, 'endpoints': {source_vendor: endpoint},
                     'sync': {'status': 'unpaired', 'message': '选择另一位助手作为同步目标。'},
                     'created_at': time.time(), 'updated_at': time.time()}
            with self.db() as db:
                db.execute('INSERT INTO conversations VALUES (?,?)', (value['id'], json.dumps(value, ensure_ascii=False)))
            return value

    def session_history(self, project, source_vendor, session_id, offset=0, limit=50, *, include_tools=False):
        """Read one explicitly selected native chat; no persistent task needed."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise APIError('invalid_argument', 'offset 必须 >= 0，limit 必须在 1..500 之间。')
        # History lives in the assistants' data directories. A moved/deleted
        # original cwd is still a valid identity for reading that saved chat.
        project = Path(required_string(project, 'project')).expanduser()
        if not project.is_absolute():
            raise APIError('invalid_argument', '历史预览需要会话原始工作目录的绝对路径。')
        project = project.resolve()
        vendor_name(source_vendor)
        session_identifier(session_id)
        endpoint = self.adapter.endpoint(source_vendor, session_id, project)
        if hasattr(self.adapter, 'preview'):
            context = self.projects.context(str(project))
            paths = [context['current_path'], *context['previous_paths']] if context else None
            session, running = self.adapter.preview(endpoint, project, project_paths=paths, include_tools=include_tools)
        else:
            session, _, _ = self.adapter.read(endpoint, project)
            running = False
        if session.session_id != session_id or session.source != source_vendor:
            raise APIError('invalid_source', '读取的原生会话与所选会话不一致。')
        session.check(project, require_user=False)
        value = session.to_dict()
        messages = list(preview_messages(session, value['messages'], include_tools))
        # Preview metadata (including tool output) is outside the conversion hash.
        snapshot = service.digest(service.json_bytes(messages)) if include_tools else history_hash(session)
        total = len(messages)
        value['messages'] = messages[offset:offset + limit]
        return {'source_vendor': source_vendor, 'session_id': session_id, 'is_running': running,
                'source_hash': snapshot, 'offset': offset, 'total': total,
                'next_offset': offset + limit if offset + limit < total else None, 'history': value}

    def history(self, conversation_id, offset=0, limit=100):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise APIError('invalid_argument', 'offset 必须 >= 0，limit 必须在 1..500 之间。')
        with service.state_lock(self.config.state_dir / 'locks' / session_identifier(conversation_id)):
            binding = self._checked(self._get(conversation_id), locked=True)
            session, _, _ = self.adapter.read(binding['endpoints'][binding['active_vendor']], binding['project'])
            value = session.to_dict()
            total = len(value['messages'])
            value['messages'] = value['messages'][offset:offset + limit]
            return {'conversation_id': conversation_id, 'revision': binding['revision'],
                    'active_vendor': binding['active_vendor'], 'source_hash': history_hash(session),
                    'offset': offset, 'total': total, 'next_offset': offset + limit if offset + limit < total else None,
                    'history': value}

    def append_bound(self, source, destination, project, snapshot, target_snapshot, *, explicit=False, dry_run=False):
        count = service.prefix_length(snapshot[0].messages, source.get('baseline_hash'))
        if not count or count >= len(snapshot[0].messages):
            raise APIError('diverged_histories', '已同步的历史发生了修改，无法只追加新消息。两端原会话和绑定均已保留。', 409)
        if dry_run:
            return {'status': 'preview', 'strategy': 'append', 'target_session_id': destination['session_id'],
                    'message_count': len(snapshot[0].messages) - count}
        report = self.adapter.sync_append(source, destination, project, snapshot, target_snapshot,
                                          explicit=explicit) if hasattr(self.adapter, 'sync_append') else None
        if not report or report.get('target_session_id') != destination['session_id']:
            raise APIError('append_unavailable', '无法安全追加到绑定的会话，已停止同步并保留原绑定。', 409)
        return report

    def record_transfer(self, source, destination, target_snapshot, report):
        if report.get('expected_hash') and history_hash(target_snapshot[0]) != report['expected_hash']:
            raise APIError('append_unverified', '追加后的原生记录未通过回读校验，已停止同步，请核对原会话。', 409)
        claude = source if source['vendor'] == 'claude' else destination
        claude['parallel_results'] = True  # Never apply legacy prefix rules to a new checkpoint.
        if report.get('codex_source'):
            destination['codex_source'] = report['codex_source']
        if destination['vendor'] == 'codex':
            # Codex now contains Claude's messages too. A later return must
            # start after these records, even without an official import marker.
            session, raw, suffix = target_snapshot
            rollout = service.rollout_source(None, suffix, raw, self.config.codex_home)
            if rollout:
                source['codex_source'] = service.codex_source(session, *rollout)
            else:
                source['codex_source'] = {'thread_id': session.session_id, 'message_count': len(session.messages),
                                          'messages_sha': history_hash(session)}

    def switch(self, conversation_id, target, expected_revision, request_id, dry_run=False):
        vendor_name(target)
        required_string(request_id, 'request_id', 160)
        if type(expected_revision) is not int or expected_revision < 0 or type(dry_run) is not bool:
            raise APIError('invalid_argument', 'expected_revision 必须是非负整数，dry_run 必须是布尔值。')
        signature = json.dumps([target, expected_revision, dry_run])
        with service.state_lock(self.config.state_dir / 'locks' / session_identifier(conversation_id)):
            binding = self._checked(self._get(conversation_id), locked=True)
            # Check retry receipts before the revision check: a successful reply
            # may have been lost after the transaction committed.
            with self.db() as db:
                previous = db.execute('SELECT signature,payload FROM operations WHERE conversation_id=? AND request_id=?',
                                      (conversation_id, request_id)).fetchone()
            if previous:
                if previous[0] != signature:
                    raise APIError('request_id_reused', 'request_id 已用于不同参数。', 409)
                return {**json.loads(previous[1]), 'replayed': True}
            if binding['revision'] != expected_revision:
                raise APIError('stale_revision', '任务已经被另一个客户端切换，请重新读取任务状态。', 409,
                               current_revision=binding['revision'])
            if binding.get('live', {}).get('enabled'):
                raise APIError('retired_binding', RETIRED_LIVE, 409)
            previous_vendor = binding['active_vendor']
            followed = self.follow_claude(binding)
            source_vendor = 'claude' if target == 'codex' else 'codex'
            source = binding['endpoints'].get(source_vendor)
            report = None
            in_place = False
            reused = source is None
            if source:
                if hasattr(self.adapter, 'check_ready'):
                    self.adapter.check_ready(source)
                snapshot = self.adapter.read(source, binding['project'])
                service.align_claude_baseline(source, snapshot[0])
                source_hash = history_hash(snapshot[0])
                other = binding['endpoints'].get(target)
                source_changed = source_hash != source['baseline_hash']
                if other:
                    other_snapshot = self.adapter.read(other, binding['project'])
                    service.align_claude_baseline(other, other_snapshot[0])
                    other_changed = history_hash(other_snapshot[0]) != other['baseline_hash']
                    if source_changed and other_changed:
                        if hasattr(self.adapter, 'recover_append'):
                            report = self.adapter.recover_append(source, other, snapshot, other_snapshot)
                        if not report:
                            raise APIError('diverged_histories', 'Codex 和 Claude 都有未同步的更改，两端对话已保留。', 409)
                    reused = not source_changed
                if not reused:
                    if other:
                        report = report or self.append_bound(source, other, binding['project'], snapshot, other_snapshot,
                                                             explicit=True, dry_run=dry_run)
                    else:
                        report = self.adapter.convert(source, binding['project'], snapshot, target, dry_run)
                    if not dry_run:
                        in_place = bool(other)
                        new_endpoint = other or self.adapter.endpoint(target, report['target_session_id'], binding['project'])
                        target_snapshot = self.adapter.read(new_endpoint, binding['project'])
                        self.record_transfer(source, new_endpoint, target_snapshot, report)
                        # For an append the committed prefix is the new baseline.
                        # Any source messages arriving later are for the next click.
                        if not other and history_hash(self.adapter.read(source, binding['project'])[0]) != source_hash:
                            raise APIError('source_changed', '转换期间源会话新增内容，绑定未切换，请等本轮完成后重试。', 409)
                        source['baseline_hash'] = source_hash
                        new_endpoint['baseline_hash'] = history_hash(target_snapshot[0])
                        new_endpoint['baseline_title'] = target_snapshot[0].title
                        new_endpoint['baseline_title_sources'] = self.title_state(new_endpoint, binding['project'], target_snapshot)
                        source.setdefault('baseline_title', snapshot[0].title)
                        source.setdefault('baseline_title_sources', self.title_state(source, binding['project'], snapshot))
                        binding['endpoints'][target] = new_endpoint
            if dry_run:
                return {'status': 'preview', 'conversation': binding, 'target': target,
                        'will_reuse_existing': reused, 'conversion': report}
            binding['active_vendor'] = target
            if previous_vendor != target or not reused or followed:
                binding['revision'] += 1
                binding['updated_at'] = time.time()
            destination = binding['endpoints'][target]
            resume_command = [target, '--resume' if target == 'claude' else 'resume', destination['session_id']]
            now = time.time()
            binding['sync'] = {'status': 'synced', 'last_synced_at': now,
                               'message': '已复用已有目标会话。' if reused else '已同步到目标原生会话。',
                               'last_transfer': {'source': source_vendor if source else target, 'target': target,
                                                 'session_id': destination['session_id'], 'resume_command': resume_command,
                                                 'in_place': in_place, 'reused_existing': reused, 'at': now}}
            if in_place:
                name = 'Claude' if target == 'claude' else 'Codex'
                binding['sync']['message'] = f'新增消息已追加到原 {name} 会话。'
                if report.get('reopen_claude'):
                    binding['sync']['message'] += '请重新打开这条 Claude 会话，确认新消息可见后再继续。'
            if 'claude' in binding['endpoints'] and hasattr(self.adapter, 'desktop_registration'):
                # Switching to Claude brings the session up in Desktop, importing it
                # there on first use; Desktop does not have to be quit.
                binding['desktop'] = self.adapter.desktop_registration(
                    binding['endpoints']['claude'], binding['project'], open_app=target == 'claude')
            result = {'status': 'already-active' if previous_vendor == target and reused else 'switched',
                      'conversation': binding, 'conversion': report, 'reused_existing': reused,
                      'replayed': False, 'activation': {
                          'vendor': target, 'session_id': destination['session_id'],
                          'cwd': binding['project'],
                          'resume_command': resume_command,
                          'ui_switched': False,
                          'desktop_card': report.get('desktop_card') if report else None}}
            if target == 'codex' and hasattr(self.adapter, 'open_codex_desktop'):
                assignment = self._assign_codex_project(binding)
                if assignment is not None:
                    result['activation']['project_assignment'] = assignment
                    if assignment.get('cwd'):
                        destination['cwd'] = assignment['cwd']
                result['activation']['cwd'] = destination.get('cwd', binding['project'])
                # The desktop resolves the imported thread on its own connection.
                result['activation']['desktop'] = self.adapter.open_codex_desktop(destination)
            with self.db() as db:
                db.execute('UPDATE conversations SET payload=? WHERE id=?',
                           (json.dumps(binding, ensure_ascii=False), conversation_id))
                db.execute('INSERT INTO operations VALUES (?,?,?,?)',
                           (conversation_id, request_id, signature, json.dumps(result, ensure_ascii=False)))
            return result

    def queue_switch(self, conversation_id, target, expected_revision, request_id):
        conversation_id = session_identifier(conversation_id)
        vendor_name(target)
        required_string(request_id, 'request_id', 160)
        if type(expected_revision) is not int or expected_revision < 0:
            raise APIError('invalid_argument', 'expected_revision 必须是非负整数。')
        signature = json.dumps([target, expected_revision])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM conversations WHERE id=?', (conversation_id,)).fetchone():
                raise APIError('not_found', '没有找到绑定的任务。', 404)
            previous = db.execute('SELECT signature,payload FROM jobs WHERE conversation_id=? AND request_id=?',
                                  (conversation_id, request_id)).fetchone()
            if previous:
                if previous[0] != signature:
                    raise APIError('request_id_reused', 'request_id 已用于不同的切换任务。', 409)
                job = json.loads(previous[1])
            else:
                job = {'id': str(uuid.uuid4()), 'conversation_id': conversation_id, 'target': target,
                       'expected_revision': expected_revision, 'request_id': request_id,
                       'status': 'queued', 'created_at': time.time(), 'updated_at': time.time()}
                db.execute('INSERT INTO jobs VALUES (?,?,?,?,?)',
                           (job['id'], conversation_id, request_id, signature, json.dumps(job)))
        self._start_job(job['id'])
        return job

    def _read_job(self, job_id):
        with self.db() as db:
            row = db.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def job(self, job_id):
        value = self._read_job(session_identifier(job_id))
        if value is None:
            raise APIError('not_found', '没有找到切换任务。', 404)
        if value['status'] not in ('succeeded', 'failed') and not self.stopping.is_set():
            self._start_job(job_id)
        return value

    def _update_job(self, job, **updates):
        job.update(updates, updated_at=time.time())
        with self.db() as db:
            result = db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(job, ensure_ascii=False), job['id']))
            return result.rowcount > 0

    def _start_job(self, job_id):
        with self.worker_lock:
            if job_id in self.workers and self.workers[job_id].is_alive():
                return
            thread = threading.Thread(target=self._run_job, args=(job_id,), daemon=True)
            self.workers[job_id] = thread
            thread.start()

    def _run_job(self, job_id):
        # A file lock makes HTTP and two separately spawned MCP servers share one
        # worker per durable job. The OS releases it if a process dies.
        lock_path = self.config.state_dir / 'job-locks' / (job_id + '.lock')
        lock_path.parent.mkdir(exist_ok=True)
        with self.slots, lock_path.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            job = self._read_job(job_id)
            if job is None or job['status'] in ('succeeded', 'failed'):
                return
            deadline = job['created_at'] + 300
            # Return the MCP tool result before examining its source transcript.
            if self.stopping.wait(0.2):
                return
            while not self.stopping.is_set():
                try:
                    if not self._update_job(job, status='running'):
                        return
                    result = self.switch(job['conversation_id'], job['target'], job['expected_revision'], job['request_id'])
                    self._update_job(job, status='succeeded', result=result)
                    return
                except WriterBusy as exc:
                    self._update_job(job, status='failed', error={'code': 'target_in_use', 'message': str(exc)})
                    return
                except SessionBusy as exc:
                    if time.time() >= deadline:
                        self._update_job(job, status='failed', error={'code': 'source_busy_timeout', 'message': str(exc)})
                        return
                    self._update_job(job, status='waiting-for-source', reason=str(exc))
                    self.stopping.wait(0.5)
                except APIError as exc:
                    self._update_job(job, status='failed', error=exc.to_dict())
                    return
                except (BridgeError, OSError, ValueError, KeyError) as exc:
                    self._update_job(job, status='failed', error={'code': 'conversion_failed', 'message': str(exc)})
                    return
                except Exception:
                    self._update_job(job, status='failed', error={'code': 'internal_error', 'message': '后台任务发生内部错误；请检查绑定状态。'})
                    return

    def close(self):
        self.stopping.set()
        if self.sync_engine.thread:
            self.sync_engine.thread.join(timeout=2)
        with self.worker_lock:
            workers = list(self.workers.values())
        for worker in workers:
            worker.join(timeout=2)
