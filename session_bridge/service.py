"""Conversion transactions. Existing conversations are never overwritten."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from .history import (BridgeError, ClaudeContent, SessionBusy, encoded_project, quoted, read_claude,
                      read_codex_file, read_codex_thread)
from .claude_to_codex import import_parts
from .codex_to_claude import (has_content, new_transcript, records_from, rewrites_history, rollout_path,
                              split_user_message, tool_item_call, tool_item_parts)
from .rpc import AppServer


def digest(data):
    return hashlib.sha256(data).hexdigest()


def prefix_length(messages, expected):
    """n with message_hash(messages[:n]) == expected, or None. Linear in total size."""
    if not isinstance(expected, str):
        return None
    h = hashlib.sha256(b'[')
    for n in range(len(messages) + 1):
        done = h.copy()
        done.update(b']')
        if done.hexdigest() == expected:
            return n
        if n == len(messages):
            return None
        m = messages[n]
        h.update((', ' if n else '').encode() + json.dumps([m.role, m.text, m.kind], ensure_ascii=False).encode())


def message_hash(messages):
    # Vendor IDs, source timestamps and UI metadata do not change context.
    payload = [(m.role, m.text, m.kind) for m in messages]
    return digest(json.dumps(payload, ensure_ascii=False).encode())


def align_claude_baseline(endpoint, session):
    """Translate an old parent-chain checkpoint, only on an exact prefix match."""
    baseline = endpoint.get('baseline_hash')
    if not baseline or session.source != 'claude' or endpoint.get('parallel_results'):
        return
    messages = session.messages
    indices = [i for i, m in enumerate(messages)
               if not (isinstance(m.item, ClaudeContent) and m.item.parallel_result)]
    if len(indices) == len(messages):
        return
    if prefix_length(messages, baseline) is None:
        count = prefix_length([messages[i] for i in indices], baseline)
        if not count:
            return  # A real edit must still raise diverged_histories.
        # Never advance past the last acknowledged message into new turns.
        endpoint['baseline_hash'] = message_hash(messages[:indices[count - 1] + 1])
    endpoint['parallel_results'] = True


def stable_bytes(path):
    path = Path(path)
    before = path.stat()
    data = path.read_bytes()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise BridgeError('读取期间源文件变化，请等源会话空闲后重试。')
    return data


def append_existing(path, before, added):
    """Append to this exact file only. Never recreate a deleted conversation."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, 'ab', buffering=0) as handle:
        if stable_bytes(path) != before or not os.path.samestat(os.fstat(fd), path.stat()):
            raise SessionBusy('目标会话正在变化，等待安全追加。')
        if handle.write(added) != len(added):
            raise BridgeError('原生记录未完整写入，请检查磁盘空间和会话记录。')
        os.fsync(fd)
        if not os.path.samestat(os.fstat(fd), path.stat()):
            raise BridgeError('目标会话在追加时已被移走，请刷新会话。')


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def create_once(path, data):
    """Commit a fully written file without ever replacing an existing path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise BridgeError(f'目标已存在且内容不同，拒绝覆盖：{path}')
        return
    fd, temp = tempfile.mkstemp(prefix='.session-bridge-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temp, path)  # atomic create; no replace race
        except FileExistsError:
            if path.read_bytes() != data:
                raise BridgeError(f'目标被其他进程占用：{path}')
    finally:
        os.unlink(temp)


@contextmanager
def state_lock(state_dir):
    state_dir = Path(state_dir).expanduser().resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / 'conversion.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield state_dir


def project_path(project):
    project = Path(project).expanduser().resolve()
    if not project.is_dir():
        raise BridgeError(f'项目目录不存在：{project}')
    return project


def list_sessions(*, project=None, claude_home, codex_home, binary='codex', vendor='both',
                  env=None, scope='project', limit=None, project_paths=None, allow_missing_project=False,
                  desktop_only=False):
    from .discovery import discover
    return discover(project=project, claude_home=claude_home, codex_home=codex_home,
                    binary=binary, vendor=vendor, env=env, scope=scope, limit=limit, project_paths=project_paths,
                    allow_missing_project=allow_missing_project, desktop_only=desktop_only)


def load_codex(source=None, thread_id=None, binary='codex', codex_home=None):
    if (source is None) == (thread_id is None):
        raise BridgeError('source 和 thread_id 必须且只能提供一个。')
    if source:
        path = Path(source).expanduser().resolve()
        raw = stable_bytes(path)
        session = read_codex_file(path)
        if stable_bytes(path) != raw:
            raise BridgeError('源会话在解析期间发生变化。')
        return session, raw, str(path), path.suffix
    with AppServer(binary, codex_home) as rpc:
        thread = rpc.read_stable_thread(thread_id)
    return read_codex_thread(thread), json_bytes(thread), f'codex://{thread_id}', '.json'


def validate_claude_records(records):
    previous, seen = None, set()
    for record in records:
        if record.get('type') not in ('user', 'assistant'):
            continue
        rid = record['uuid']
        if rid in seen or record['parentUuid'] != previous:
            raise BridgeError('生成的 Claude 记录父链损坏。')
        if record['message']['role'] != record['type']:
            raise BridgeError('生成的 Claude 消息角色不一致。')
        seen.add(rid)
        previous = rid


def claude_records(session, session_id, sha, source_ref, version):
    records, parent = [], None
    provenance = {'schemaVersion': 1, 'source': session.source, 'sourceSessionId': session.session_id,
                  'sourceSha256': sha, 'sourceRef': source_ref,
                  'mode': 'claude-branch' if session.source == 'claude' else 'historical-text'}
    for i, message in enumerate(session.messages):
        text = message.text
        pieces = [(message.role, text, False, '', 'end_turn')]
        if session.source == 'claude':
            pieces = [(message.role, part, False, f':{n}', None)
                      for n, part in enumerate(import_parts(message))]
        elif session.source == 'codex' and message.role == 'user':
            # Codex machine preambles (AGENTS.md, environment, plugin catalogues)
            # are not what the user said; Claude reads its own project files.
            text, attachments = split_user_message(text)
            if attachments:
                text = (text + '\n\n' if text else '') + '\n'.join('[附件] ' + a for a in attachments)
            pieces = [('user', text, False, '', None)]
        elif session.source == 'codex' and message.kind == 'tool_history' and message.item is not None:
            # Same shape as the rollout path: a native tool_use/tool_result pair
            # when Codex recorded a result, assistant text when it did not.
            found = tool_item_call(message.item)
            if found:
                name, args, output, result = found
                rid = str(uuid.uuid5(uuid.UUID(session_id), f'message:{i}'))
                tool_id = 'toolu_' + uuid.UUID(rid).hex[:24]
                pieces = [('assistant', [{'type': 'tool_use', 'id': tool_id, 'name': name, 'input': args}],
                           False, '', 'tool_use'),
                          ('user', [{'type': 'tool_result', 'tool_use_id': tool_id, 'content': output}],
                           False, ':output', result)]
            else:
                call, output = tool_item_parts(message.item)
                pieces = [('assistant', call, False, '', 'end_turn'), ('user', output, True, ':output', None)]
        for role, content, meta, suffix, extra in pieces:
            if not content:
                continue
            rid = str(uuid.uuid5(uuid.UUID(session_id), f'message:{i}{suffix}'))
            record = {'type': role, 'uuid': rid, 'parentUuid': parent,
                      'sessionId': session_id, 'cwd': session.cwd, 'isSidechain': False,
                      'userType': 'external', 'version': version, 'gitBranch': session.git_branch,
                      'timestamp': message.at, 'sessionBridge': {**provenance, 'sourceMessageId': message.source_id}}
            if role == 'user':
                record['message'] = {'role': 'user', 'content': content}
                if meta:
                    record['isMeta'] = True
                if extra:
                    record['toolUseResult'] = extra
                if session.source == 'codex' and isinstance(content, list) and content[0].get('type') == 'tool_result':
                    record['sourceToolAssistantUUID'] = parent
            else:
                if isinstance(content, list) and any(isinstance(b, dict) and b.get('type') == 'tool_use' for b in content):
                    extra = 'tool_use'
                record['message'] = {'id': 'msg_' + uuid.UUID(rid).hex, 'type': 'message',
                                     'role': 'assistant', 'model': session.source + '-imported',
                                     'content': content if isinstance(content, list) else [{'type': 'text', 'text': content}],
                                     'stop_reason': extra or 'end_turn', 'stop_sequence': None,
                                     'usage': {'input_tokens': 0, 'output_tokens': 0}}
            records.append(record)
            parent = rid
    records.append({'type': 'custom-title', 'sessionId': session_id,
                    'customTitle': session.title or 'Codex imported history'})
    validate_claude_records(records)
    return records


def claude_version():
    try:
        result = subprocess.run(['claude', '--version'], capture_output=True, text=True, timeout=5)
        match = re.search(r'\b(\d+\.\d+\.\d+)\b', result.stdout)
        if result.returncode == 0 and match:
            return match[1]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return '2.1.0'


def desktop_template(support, project=None):
    support = Path(support).expanduser().resolve()
    config = json.loads((support / 'config.json').read_text())
    account = config.get('lastKnownAccountUuid')
    if not account or Path(account).name != account:
        raise BridgeError('Claude Desktop 没有有效的当前账户标识，不能选择会话注册目录。')
    cards = list((support / 'claude-code-sessions' / account).glob('*/local_*.json'))
    if not cards:
        raise BridgeError('当前 Claude 账户没有本地 Code 会话模板；请先在 Desktop 中创建一次本地项目会话。')
    if project:
        matching = []
        for path in cards:
            card = json.loads(path.read_text())
            if card.get('cwd') and Path(card['cwd']).resolve() == Path(project).resolve():
                matching.append(path)
        cards = matching or cards
    return max(cards, key=lambda path: path.stat().st_mtime_ns)


def find_desktop_template(project=None, support_parent=None):
    parent = Path(support_parent or Path.home() / 'Library/Application Support')
    candidates = []
    for name in ('Claude', 'Claude-3p'):
        support = parent / name
        if not (support / 'config.json').is_file():
            continue
        try:
            candidates.append(desktop_template(support, project))
        except (BridgeError, OSError, ValueError):
            continue
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise BridgeError('Claude 和 Claude-3p 均无当前账户的本地 Code 会话模板；请先创建原生会话，或指定 --desktop-support。')
    raise BridgeError('普通版和 3p 版均有 Code 会话，请用 --desktop-support 明确选择数据目录。')


def build_card(template, session, session_id):
    template = Path(template).expanduser().resolve()
    src = json.loads(template.read_text())
    if not src.get('sessionId', '').startswith('local_') or not src.get('cliSessionId'):
        raise BridgeError('模板不是有效的 Claude Desktop 本地 Code 会话卡片。')
    # Inherit only known account configuration. Never inherit old task state,
    # worktree paths, permission overrides, errors or old conversation identities.
    config_fields = {'model', 'effort'}
    card = {key: value for key, value in src.items() if key in config_fields}
    local_id = 'local_' + session_id
    at = int(datetime.fromisoformat(session.messages[-1].at.replace('Z', '+00:00')).timestamp() * 1000)
    created = int(datetime.fromisoformat(session.messages[0].at.replace('Z', '+00:00')).timestamp() * 1000)
    card.update({'sessionId': local_id, 'cliSessionId': session_id, 'cwd': session.cwd,
                 'originCwd': session.cwd, 'createdAt': created, 'lastActivityAt': at,
                 'lastFocusedAt': at, 'title': session.title or 'Codex imported history',
                 'titleSource': 'custom', 'isArchived': False,
                 'completedTurns': sum(m.role == 'user' for m in session.messages),
                 'permissionMode': 'default', 'bypassChosenInApp': False,
                 'autoChosenInApp': False, 'sessionPermissionUpdates': [],
                 'alwaysAllowedReasons': [], 'previousTitles': []})
    return template.parent / (local_id + '.json'), json_bytes(card)


def desktop_is_running():
    result = subprocess.run(['pgrep', '-f', r'^/Applications/Claude(-3p)?\.app/Contents/MacOS/Claude($| )'],
                            capture_output=True)
    return result.returncode == 0


def _claude_rebind_target(state, target, source_id, sha, confirm_deleted):
    """Skip only confirmed deletions. A deterministic successor makes retries
    converge even if the previous process stopped before saving the binding.
    """
    while not target.exists():
        receipt = state / 'receipts' / (target.stem + '.json')
        if not receipt.is_file():
            break
        old = json.loads(receipt.read_bytes())
        if (old.get('target_session_id') != target.stem or old.get('transcript') != str(target)
                or old.get('source_session_id') != source_id or old.get('source_sha256') != sha):
            raise BridgeError('历史转换收据与当前会话不一致，已停止重新绑定。')
        if not confirm_deleted(target.stem):
            raise BridgeError('无法确认原 Claude 会话已删除，请检查是否已移动或归档。')
        successor = uuid.uuid5(uuid.UUID(target.stem), 'local-session-bridge:rebind')
        target = target.with_name(str(successor) + '.jsonl')
    return target


def to_claude(*, project, state_dir, claude_home, source=None, thread_id=None,
              binary='codex', codex_home=None, apply=False, template=None,
              desktop_support=None, source_project=None, confirm_deleted=None):
    project = project_path(project)
    session, raw, source_ref, suffix = load_codex(source, thread_id, binary, codex_home)
    session.check(source_project or project)
    sha = digest(raw)
    # Deterministic fresh branch per source revision. Repeated clicks produce the
    # same session; new source turns produce a new branch, never overwrite a live one.
    claude_home = Path(claude_home).expanduser().resolve()
    session_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f'local-session-bridge:v1:{session.session_id}:{project}:{claude_home}:{sha}'))
    slug = encoded_project(project)
    if len(slug.encode()) > 240:
        raise BridgeError('项目目录编码过长；请使用较短的真实项目路径。')
    target = claude_home / 'projects' / slug / (session_id + '.jsonl')
    if confirm_deleted is not None:
        target = _claude_rebind_target(Path(state_dir).expanduser().resolve(), target, session.session_id,
                                        sha, confirm_deleted)
        session_id = target.stem
    selected_template = template
    if not selected_template and desktop_support:
        selected_template = find_desktop_template(project) if desktop_support == 'auto' else desktop_template(desktop_support, project)
    destination = replace(session, cwd=str(project))
    card = build_card(selected_template, destination, session_id) if selected_template else None
    rollout = rollout_source(source, suffix, raw, codex_home)
    report = {'direction': 'codex-to-claude', 'source_session_id': session.session_id,
              'target_session_id': session_id, 'project': str(project), 'source_sha256': sha,
              'transcript': str(target), 'desktop_card': str(card[0]) if card else None,
              'message_count': len(session.messages), 'warnings': list(dict.fromkeys(session.warnings)),
              'resume_command': ['claude', '--resume', session_id],
              'status': 'preview', 'strategy': 'new-session-per-source-revision',
              'converter': 'codex-rollout' if rollout else 'thread-text'}
    if not apply:
        return report
    if card and desktop_is_running():
        raise BridgeError('写入 Desktop 会话卡片前请退出 Claude Desktop，防止应用缓存覆盖卡片。纯预览可在运行时使用。')
    with state_lock(state_dir) as state:
        receipt = state / 'receipts' / (session_id + '.json')
        if receipt.exists():
            old = json.loads(receipt.read_text())
            if not target.exists():
                raise BridgeError('之前的目标会话已移走或删除；保留原收据，请检查后再操作。')
            # Native app may have legitimately appended new messages. Never compare
            # or overwrite it with the old imported snapshot on an idempotent retry.
            if card and not Path(old.get('desktop_card') or '').is_file():
                create_once(*card)
                old['desktop_card'] = str(card[0])
                _replace_json(receipt, old)
            return {**old, 'status': 'already-converted'}
        version = claude_version()
        if rollout:
            path, rollout_data, end = rollout
            provenance = {'schemaVersion': 1, 'source': 'codex', 'sourceSessionId': session.session_id,
                          'sourceSha256': sha, 'sourceRef': source_ref, 'mode': 'codex-rollout'}
            records, _ = new_transcript([r for _, r in records_from(rollout_data[:end])], session_id=session_id,
                                        cwd=destination.cwd, version=version, branch=session.git_branch,
                                        title=session.title, seed=session.session_id + ':0', provenance=provenance)
            report['codex_source'] = codex_source(session, path, rollout_data, end)
        else:
            records = claude_records(destination, session_id, sha, source_ref, version)
        data = b''.join((json.dumps(r, ensure_ascii=False) + '\n').encode() for r in records)
        snapshot = state / 'snapshots' / sha
        create_once(snapshot / ('source' + suffix), raw)
        create_once(snapshot / 'normalized.json', json_bytes(session.to_dict()))
        create_once(target, data)
        if card:
            create_once(*card)
        report.update(status='created', archive=str(snapshot))
        create_once(receipt, json_bytes(report))
    return report


def rollout_source(source, suffix, raw, codex_home):
    """(path, bytes, end) of the Codex rollout behind a snapshot, if it can be
    converted record by record; None falls back to the thread's text history."""
    if suffix == '.jsonl':
        path = Path(source).expanduser().resolve()
    elif codex_home:
        thread = json.loads(raw)
        path = rollout_path(thread.get('thread', thread), codex_home)
    else:
        path = None
    if path is None:
        return None
    data = raw if suffix == '.jsonl' else stable_bytes(path)
    recs = records_from(data)
    # A rolled-back thread's rollout still holds the abandoned turns.
    if not recs or rewrites_history(recs) or not has_content(recs):
        return None
    return path, data, recs[-1][0]


def codex_source(session, path, data, end):
    """Where a Claude transcript's Codex history ends, for later suffix appends."""
    return {'thread_id': session.session_id, 'rollout': str(path), 'bytes': end,
            'sha256': digest(data[:end]), 'message_count': len(session.messages),
            'messages_sha': message_hash(session.messages)}


def _replace_json(path, data):
    fd, temp = tempfile.mkstemp(prefix='.session-bridge-', dir=Path(path).parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(json_bytes(data))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def ledger_thread(codex_home, source_path, sha):
    path = Path(codex_home) / 'external_agent_session_imports.json'
    if not path.exists():
        return None
    ledger = json.loads(path.read_text())
    for entry in ledger.get('records', []):
        if entry.get('content_sha256') == sha and Path(entry.get('source_path', '')).resolve() == source_path:
            return entry.get('imported_thread_id')
    return None


def ledger_has_source(codex_home, source_path):
    """Whether the official importer has any record of this Claude source."""
    path = Path(codex_home) / 'external_agent_session_imports.json'
    if not path.exists():
        return False
    return any(Path(r.get('source_path', '')).resolve() == Path(source_path).resolve()
               for r in json.loads(path.read_text()).get('records', []))


def ledger_source_import(codex_home, source_path):
    """Return only an unambiguous official source checkpoint."""
    path = Path(codex_home) / 'external_agent_session_imports.json'
    if not path.exists():
        return None
    records = [r for r in json.loads(path.read_text()).get('records', [])
               if Path(r.get('source_path', '')).resolve() == Path(source_path).resolve()]
    checkpoints = {(r.get('imported_thread_id'), r.get('content_sha256')) for r in records}
    if len(checkpoints) != 1:
        return None
    target, sha = next(iter(checkpoints))
    return records[0] if isinstance(target, str) and target and isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{64}', sha) else None


def ledger_source_thread(codex_home, source_path):
    record = ledger_source_import(codex_home, source_path)
    return record['imported_thread_id'] if record else None


def to_codex(*, source, project, state_dir, codex_home, binary='codex', apply=False,
             env=None, expected_thread_id=None, expected_raw=None):
    source = Path(source).expanduser().resolve()
    project = project_path(project)
    codex_home = Path(codex_home).expanduser().resolve()
    raw = stable_bytes(source)
    if expected_raw is not None and raw != expected_raw:
        raise SessionBusy('Claude 记录在选择导入分支后变化，等待重新检查。')
    session = read_claude(source, project=project)
    if stable_bytes(source) != raw:
        raise BridgeError('源 Claude 会话在解析期间变化。')
    sha = digest(raw)
    report = {'direction': 'claude-to-codex', 'source_session_id': session.session_id,
              'project': str(project), 'source_sha256': sha, 'source': str(source),
              'warnings': list(dict.fromkeys(session.warnings)), 'status': 'preview',
              'strategy': 'official-external-agent-importer'}
    if not apply:
        return report
    with state_lock(state_dir) as state:
        mapped = ledger_source_thread(codex_home, source)
        if expected_thread_id is not None and mapped != expected_thread_id:
            raise BridgeError('Claude 来源不再对应选定的 Codex 导入会话，已停止追加并保留原记录。')
        snapshot = state / 'snapshots' / sha
        create_once(snapshot / 'source.jsonl', raw)
        create_once(snapshot / 'normalized.v2.json', json_bytes(session.to_dict()))
        existing = ledger_thread(codex_home, source, sha)
        with AppServer(binary, codex_home, env=env) as rpc:
            if existing:
                rpc.call('thread/read', {'threadId': existing, 'includeTurns': False})
                thread_id = existing
                status = 'already-converted'
            else:
                # Use detect to respect the installed official importer's allowed
                # source roots. Do not manufacture or write a Codex rollout/index.
                detected = rpc.call('externalAgentConfig/detect', {
                    'includeHome': True, 'cwds': [], 'migrationSource': 'claude',
                    'maxSessions': 10000, 'maxSessionAgeDays': 36500})
                selected = None
                for item in detected.get('items', []):
                    if item.get('itemType') != 'SESSIONS':
                        continue
                    for candidate in (item.get('details') or {}).get('sessions', []):
                        if Path(candidate['path']).resolve() == source:
                            selected = {**item, 'details': {'sessions': [candidate]}}
                if selected is None:
                    raise BridgeError('官方导入器没有发现该会话。源文件必须位于该用户的 ~/.claude/projects 中，cwd 必须存在；普通 Claude Chat 导出不适用。')
                if stable_bytes(source) != raw:
                    raise BridgeError('检测期间源 Claude 会话变化，已停止导入。')
                started = rpc.call('externalAgentConfig/import', {
                    'migrationItems': [selected], 'migrationSource': 'claude',
                    'source': 'local-session-bridge'})
                result = rpc.wait_import(started['importId'])
                results = [r for r in result.get('itemTypeResults', []) if r.get('itemType') == 'SESSIONS']
                failures = [f for r in results for f in r.get('failures', [])]
                if failures:
                    raise BridgeError('Codex 官方导入失败：' + quoted(failures))
                thread_id = ledger_thread(codex_home, source, sha)
                if not thread_id:
                    if mapped and stable_bytes(source) == raw:
                        raise SessionBusy('Codex 官方导入器暂未允许追加：目标会话可能仍被打开，或其历史已与来源分叉。原会话和记录均已保留，等待可安全追加后重试。')
                    raise BridgeError('官方接口已返回，但未找到与本次源内容匹配的导入账本；请检查源文件是否仍在变化。')
                if expected_thread_id is not None and thread_id != expected_thread_id:
                    raise BridgeError('官方导入目标发生变化，未更新原绑定；请检查导入账本。')
                rpc.call('thread/read', {'threadId': thread_id, 'includeTurns': False})
                status = 'appended' if mapped == thread_id else 'created'
        report.update(status=status, target_session_id=thread_id,
                      resume_command=['codex', 'resume', thread_id], archive=str(snapshot))
        _replace_json(state / f'codex-{sha}.json', report)
    return report
