"""Durable, per-binding reconciliation of native titles and full histories."""
import json
import threading
import time

from . import service
from .history import BridgeError, SessionBusy


class SyncEngine:
    def __init__(self, backend):
        self.backend = backend
        self.thread = None

    def start(self, interval=3):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._run, args=(interval,), daemon=True)
        self.thread.start()

    def _run(self, interval):
        while not self.backend.stopping.wait(interval):
            for item in self.backend.conversations()['conversations']:
                if self.backend.stopping.is_set():
                    return
                try:
                    self.reconcile(item['id'])
                except Exception:
                    # A broken binding must not stop other independent chats.
                    self._error(item['id'], 'error', '同步发生内部错误，请检查本地服务。')

    def save(self, binding):
        with self.backend.db() as db:
            db.execute('UPDATE conversations SET payload=? WHERE id=?',
                       (json.dumps(binding, ensure_ascii=False), binding['id']))

    def _error(self, conversation_id, status, message):
        from .backend import APIError
        with service.state_lock(self.backend.config.state_dir / 'locks' / conversation_id):
            try:
                binding = self.backend._get(conversation_id)
            except APIError as exc:
                if exc.code == 'not_found':
                    return
                raise
            binding['sync'] = {**binding.get('sync', {}), 'status': status,
                               'message': message, 'checked_at': time.time()}
            self.save(binding)
            return binding

    def reconcile(self, conversation_id):
        from .backend import APIError, history_hash, session_identifier
        conversation_id = session_identifier(conversation_id)
        backend, adapter = self.backend, self.backend.adapter
        with service.state_lock(backend.config.state_dir / 'locks' / conversation_id):
            binding = backend._checked(backend._get(conversation_id), locked=True)
            state = binding.setdefault('sync', {})
            try:
                if binding.get('live', {}).get('enabled'):
                    from .backend import RETIRED_LIVE
                    state.update(status='retired', message=RETIRED_LIVE)
                    return binding
                backend.follow_claude(binding)
                if 'claude' in binding['endpoints'] and hasattr(adapter, 'desktop_registration'):
                    binding['desktop'] = adapter.desktop_registration(binding['endpoints']['claude'], binding['project'])
                if len(binding['endpoints']) < 2:
                    state.update(status='unpaired', message='首次接力后自动同步两端。')
                    return binding
                snapshots = {}
                for vendor, endpoint in binding['endpoints'].items():
                    if hasattr(adapter, 'check_ready'):
                        adapter.check_ready(endpoint)
                    snapshots[vendor] = adapter.read(endpoint, binding['project'])
                    service.align_claude_baseline(endpoint, snapshots[vendor][0])
                hashes = {v: history_hash(s[0]) for v, s in snapshots.items()}
                title_sources = {v: backend.title_state(binding['endpoints'][v], binding['project'], s)
                                 for v, s in snapshots.items()}
                titles = {}
                endpoints = binding['endpoints']
                # Upgrade old bindings without guessing which historic title won.
                for v, endpoint in endpoints.items():
                    endpoint.setdefault('baseline_title', snapshots[v][0].title)
                    previous = endpoint.setdefault('baseline_title_sources', dict(title_sources[v]))
                    for key, value in title_sources[v].items():
                        previous.setdefault(key, value)
                    edited = {value for key, value in title_sources[v].items() if value != previous.get(key, value)}
                    if len(edited) > 1:
                        raise APIError('diverged_titles', '同一 Claude 会话的原生记录和 Desktop 标题同时发生不同修改，请统一后重试。', 409)
                    titles[v] = next(iter(edited)) if edited else endpoint['baseline_title']
                changed = [v for v in snapshots if hashes[v] != endpoints[v]['baseline_hash']]
                renamed = [v for v in snapshots if titles[v] != endpoints[v]['baseline_title']]
                if len(changed) > 1:
                    raise APIError('diverged_histories', '两端历史都已修改，自动同步已暂停；请保留两条分支并选择要接续的会话。', 409)
                if len(renamed) > 1 and titles['codex'] != titles['claude']:
                    raise APIError('diverged_titles', '两端改成了不同的标题，自动同步已暂停；请将两端标题改成一致后继续。', 409)
                if not changed and not renamed:
                    state.pop('observed', None)
                    state.pop('error_code', None)
                    state.update(status='synced', message='两端已同步。')
                    return binding
                fingerprint = json.dumps([hashes, title_sources], ensure_ascii=False, sort_keys=True)
                if state.get('observed') != fingerprint:
                    state.update(status='pending', message='检测到修改，等待记录稳定后同步。', observed=fingerprint)
                    return binding
                # Both sides must still match the observed snapshots immediately
                # before writing. A title-only change must never trigger import.
                for v in snapshots:
                    current = adapter.read(endpoints[v], binding['project'])
                    if (history_hash(current[0]) != hashes[v]
                            or backend.title_state(endpoints[v], binding['project'], current) != title_sources[v]):
                        raise SessionBusy('同步前会话又有变化，等待记录稳定。')
                title = titles[renamed[0]] if renamed else binding['title']
                if renamed:
                    for v in snapshots:
                        if any(value != title for value in title_sources[v].values()):
                            adapter.rename(endpoints[v], binding['project'], title, snapshots[v])
                    # Save title baselines independently: a blocked content import
                    # must not turn our own rename into a competing user edit.
                    updated_sources = {}
                    for v in snapshots:
                        updated = adapter.read(endpoints[v], binding['project'])
                        updated_sources[v] = backend.title_state(endpoints[v], binding['project'], updated)
                        if any(value != title for value in updated_sources[v].values()):
                            raise SessionBusy('原生标题尚未一致，等待重新检查。')
                    binding['title'] = title
                    for v in snapshots:
                        endpoints[v]['baseline_title'] = title
                        endpoints[v]['baseline_title_sources'] = updated_sources[v]
                        title_sources[v] = updated_sources[v]
                    self.save(binding)
                if changed:
                    source = changed[0]
                    target = 'claude' if source == 'codex' else 'codex'
                    snapshot = adapter.read(endpoints[source], binding['project'])
                    if history_hash(snapshot[0]) != hashes[source]:
                        raise SessionBusy('转换前源历史已变化，等待记录稳定。')
                    new_endpoint = endpoints[target]
                    report = backend.append_bound(endpoints[source], new_endpoint, binding['project'],
                                                  snapshot, snapshots[target])
                    target_snapshot = adapter.read(new_endpoint, binding['project'])
                    backend.record_transfer(endpoints[source], new_endpoint, target_snapshot, report)
                    new_endpoint.update(baseline_hash=history_hash(target_snapshot[0]),
                                        baseline_title=target_snapshot[0].title)
                    new_endpoint['baseline_title_sources'] = backend.title_state(new_endpoint, binding['project'], target_snapshot)
                    endpoints[source].update(baseline_hash=hashes[source], baseline_title=snapshot[0].title)
                    endpoints[source]['baseline_title_sources'] = backend.title_state(endpoints[source], binding['project'], snapshot)
                    if target == 'claude' and hasattr(adapter, 'desktop_registration'):
                        binding['desktop'] = adapter.desktop_registration(new_endpoint, binding['project'])
                    binding['revision'] += 1
                    binding['updated_at'] = time.time()
                    binding['title'] = snapshot[0].title
                    state['last_transfer'] = {'source': source, 'target': target,
                                              'session_id': new_endpoint['session_id'],
                                              'resume_command': report['resume_command'],
                                              'in_place': True,
                                              'strategy': report.get('strategy'),
                                              'at': time.time()}
                state.pop('observed', None)
                state.pop('error_code', None)
                state.update(status='synced', message=(
                                 '新增消息已追加到原 {} 会话，原记录和会话 ID 已保留。'.format('Claude' if target == 'claude' else 'Codex')
                                 if changed else '两端已同步。'),
                             last_synced_at=time.time())
                return binding
            except SessionBusy as exc:
                state.update(status='waiting', message=str(exc))
                return binding
            except APIError as exc:
                state.update(status='conflict' if exc.code.startswith('diverged_') else 'error',
                             message=str(exc), error_code=exc.code)
                return binding
            except (BridgeError, OSError, ValueError, KeyError) as exc:
                state.update(status='error', message=str(exc))
                return binding
            finally:
                state['checked_at'] = time.time()
                self.save(binding)
