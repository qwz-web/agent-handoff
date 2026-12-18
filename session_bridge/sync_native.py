"""Native sync writes: append to bound histories and preserve native identities."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import uuid

from . import codex_to_claude as c2c
from . import service
from .claude_to_codex import split_results
from .history import BridgeError, SessionBusy, claude_active_records, encoded_project, read_claude


def project_cards(config, project):
    """Desktop Code cards for `project` in each app's currently signed-in account."""
    parent = config.claude_home.parent / 'Library/Application Support'
    result = []
    for name in ('Claude', 'Claude-3p'):
        support = parent / name
        path = support / 'config.json'
        if not path.exists():
            continue
        account = json.loads(path.read_text()).get('lastKnownAccountUuid')
        if not isinstance(account, str) or account in ('', '.', '..') or Path(account).name != account:
            continue
        for path in (support / 'claude-code-sessions' / account).glob('*/local_*.json'):
            card = json.loads(path.read_text())
            if card.get('cwd') and Path(card['cwd']).resolve() == Path(project).resolve():
                result.append((path, card))
    return result


def claude_cards(config, endpoint, project):
    return [(path, card) for path, card in project_cards(config, project)
            if card.get('cliSessionId') == endpoint['session_id']]


def desktop_successor(config, endpoint, project):
    """The CLI session a Desktop card moved this endpoint to, or None.

    Desktop keeps one card per conversation but forks a new CLI transcript when a
    turn is retried or rewound, recording the old id in priorCliSessionIds.
    """
    sid = endpoint['session_id']
    cards = project_cards(config, project)
    if any(card.get('cliSessionId') == sid for _, card in cards):
        return None
    moved = {card['cliSessionId'] for _, card in cards
             if sid in (card.get('priorCliSessionIds') or []) and isinstance(card.get('cliSessionId'), str)}
    return next(iter(moved)) if len(moved) == 1 else None


def title_state(config, endpoint, project, snapshot):
    result = {'native': snapshot[0].title}
    if endpoint['vendor'] == 'claude':
        for path, card in claude_cards(config, endpoint, project):
            if isinstance(card.get('title'), str) and card['title']:
                result['desktop:' + str(path)] = card['title']
    return result


def check_claude_idle(config, endpoint, *, writing=False):
    """Only an explicit append can target an open, confirmed idle session."""
    open_idle = False
    for path in (config.claude_home / 'sessions').glob('*.json'):
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        if record.get('sessionId') != endpoint['session_id']:
            continue
        pid = record.get('pid')
        if type(pid) is not int or pid <= 0:
            raise SessionBusy('无法确认 Claude 会话进程状态，等待安全写入。')
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        if record.get('status') != 'idle':
            raise SessionBusy('Claude 会话仍在生成或状态未知，等待记录稳定。')
        open_idle = True
    if writing and open_idle:
        raise SessionBusy('Claude 会话仍在打开；关闭该会话后自动继续同步。')
    return open_idle


def rename(adapter, endpoint, project, title, snapshot):
    from .backend import history_hash
    from .rpc import AppServer
    config = adapter.config
    if not isinstance(title, str) or not title.strip():
        raise BridgeError('不能同步空标题。')
    adapter.check_ready(endpoint)
    current = adapter.read(endpoint, project)
    if history_hash(current[0]) != history_hash(snapshot[0]) or current[0].title != snapshot[0].title:
        raise SessionBusy('改名前会话已变化，等待重新检查。')
    archive = config.state_dir / 'sync-archive' / service.digest(current[1])
    service.create_once(archive / ('source' + current[2]), current[1])
    if endpoint['vendor'] == 'codex':
        with AppServer(config.codex_bin, config.codex_home, env=config.env) as rpc:
            rpc.call('thread/name/set', {'threadId': endpoint['session_id'], 'name': title})
        return
    check_claude_idle(config, endpoint, writing=True)
    cards = claude_cards(config, endpoint, project)
    if cards and service.desktop_is_running():
        raise SessionBusy('Claude Desktop 正在运行，退出后自动同步标题，避免其缓存覆盖。')
    path = Path(endpoint['path'])
    # Append native title metadata, never rewrite the user's transcript.
    payload = json.dumps({'type': 'custom-title', 'sessionId': endpoint['session_id'],
                          'customTitle': title, 'timestamp': datetime.now(timezone.utc).isoformat()},
                         ensure_ascii=False).encode() + b'\n'
    service.append_existing(path, current[1], (b'\n' if current[1] and not current[1].endswith(b'\n') else b'') + payload)
    for card_path, card in cards:
        raw = service.stable_bytes(card_path)
        if json.loads(raw) != card:
            raise SessionBusy('Claude Desktop 卡片已变化，等待重新检查。')
        service.create_once(archive / (service.digest(raw) + '.card.json'), raw)
        service._replace_json(card_path, {**card, 'title': title, 'titleSource': 'custom'})


def claude_single_branch(raw):
    """Whether Codex can import the original file without replay or role loss."""
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    active = {id(r) for r in claude_active_records(rows)}
    return all(id(r) in active and len(split_results(r['type'], r.get('message', {}).get('content'))) <= 1
               for r in rows if r.get('type') in ('user', 'assistant')
               and not r.get('isSidechain') and not r.get('isMeta'))


def direct_import_ready(config, endpoint, session, raw):
    """Whether the official importer can import this Claude file as it is.

    Only a never-imported session that simply grew since the last sync, with no
    abandoned branch (edit, retry, rewind) left in the file: the importer reads
    every record in file order, not Claude's current branch.
    """
    if service.ledger_has_source(config.codex_home, Path(endpoint['path']).resolve()):
        return False
    count = service.prefix_length(session.messages, endpoint.get('baseline_hash'))
    if not count or count >= len(session.messages):
        return False
    return claude_single_branch(raw)


def convert(adapter, endpoint, project, snapshot, target, *, generation):
    """Freeze the selected branch before invoking either native importer."""
    config = adapter.config
    session, raw, suffix = snapshot
    archive = config.state_dir / 'sync-archive' / service.digest(raw)
    service.create_once(archive / ('source' + suffix), raw)
    normalized = 'normalized.v2.json' if target == 'codex' else 'normalized.json'
    serialized = service.json_bytes(session.to_dict())
    service.create_once(archive / normalized, serialized)
    if target == 'claude':
        thread = json.loads(raw)
        thread['_sessionBridgeSyncGeneration'] = generation
        return adapter.convert(endpoint, project, (session, service.json_bytes(thread), '.json'), target)
    native = Path(endpoint['path']).resolve()
    if direct_import_ready(config, endpoint, session, raw):
        # Never imported: let the official importer import the Claude session
        # itself. Its ledger then ties this thread to the session, so later
        # Claude turns append to the same Codex thread (append_imported).
        return service.to_codex(source=native, project=project, state_dir=config.state_dir / 'conversions',
                                codex_home=config.codex_home, binary=config.codex_bin, env=config.env,
                                apply=True, expected_raw=raw)
    # Freeze only the selected chain, retaining native tool blocks. A distinct
    # identity prevents reuse of older snapshots that flattened them to text.
    revision = service.digest(serialized)
    sid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'session-bridge-sync:v2:' + generation + ':' + session.session_id + ':' + revision))
    source = config.claude_home / 'projects' / encoded_project(project) / (sid + '.jsonl')
    records = service.claude_records(session, sid, service.digest(raw), str(endpoint.get('path', '')), service.claude_version())
    data = transcript_bytes(records)
    service.create_once(archive / (sid + '.import.jsonl'), data)
    service.create_once(source, data)
    try:
        return service.to_codex(source=source, project=project, state_dir=config.state_dir / 'conversions',
                                codex_home=config.codex_home, binary=config.codex_bin, env=config.env,
                                apply=True, expected_raw=data)
    finally:
        # Only our byte-identical temporary import source is removed. Its full
        # archive remains, and retries recreate it before consulting the ledger.
        # Otherwise every sync would expose a spurious extra Claude conversation.
        if source.exists() and service.stable_bytes(source) == data:
            source.unlink()


def append_imported(adapter, endpoint, destination, project, snapshot, target_snapshot):
    """Extend the exact official import mapping, never an arbitrary native chat."""
    if endpoint['vendor'] != 'claude' or destination['vendor'] != 'codex':
        return None
    config = adapter.config
    path = Path(endpoint['path']).resolve()
    imported = service.ledger_source_import(config.codex_home, path)
    if not imported or imported['imported_thread_id'] != destination['session_id']:
        return None
    source, raw, _ = snapshot
    previous = target_snapshot[0]
    checkpoint = config.state_dir / 'conversions/snapshots' / imported['content_sha256'] / 'source.jsonl'
    if checkpoint.is_file():
        if service.digest(service.stable_bytes(checkpoint)) != imported['content_sha256']:
            raise BridgeError('Claude 导入源归档与官方检查点不一致，已停止追加。')
        previous = read_claude(checkpoint, project=project, native_path=path)
        if previous.session_id != source.session_id:
            raise BridgeError('Claude 导入源归档的会话 ID 不一致，已停止追加。')
    if endpoint.get('baseline_hash') and service.message_hash(previous.messages) != endpoint['baseline_hash']:
        # The two assistants have taken turns since the last official import.
        # Re-importing the entire file would echo Codex's own turns.
        return None
    # Compare source revisions, not text rendered by two different native
    # parsers (the importer may join content blocks with extra newlines).
    old = [(m.role, m.text, m.kind) for m in previous.messages]
    new = [(m.role, m.text, m.kind) for m in source.messages]
    if not old or len(new) <= len(old) or new[:len(old)] != old:
        return None
    if not claude_single_branch(raw):
        # Importing this whole file would also replay any abandoned suffix.
        return None
    if service.stable_bytes(path) != raw:
        raise SessionBusy('Claude 记录在追加前变化，等待重新检查。')
    # The native importer rechecks exact model history and live writer ownership.
    # A loaded or diverged target waits; it must not silently fall back to a clone.
    return service.to_codex(source=path, project=project, state_dir=config.state_dir / 'conversions',
                            codex_home=config.codex_home, binary=config.codex_bin, env=config.env,
                            apply=True, expected_thread_id=destination['session_id'], expected_raw=raw)


def round_trip_source(codex_home, thread_id):
    """The Claude transcript a Codex thread was officially imported from, if any."""
    path = Path(codex_home) / 'external_agent_session_imports.json'
    if not path.exists():
        return None
    sources = {Path(r.get('source_path', '')).resolve() for r in json.loads(path.read_text()).get('records', [])
               if r.get('imported_thread_id') == thread_id and r.get('source_path')}
    return next(iter(sources)) if len(sources) == 1 else None


def codex_suffix(config, endpoint, destination, snapshot):
    """(rollout, bytes, start) of Codex records the Claude transcript lacks.

    None when the change is not a pure append onto history Claude already holds:
    a different thread, a rewritten or rolled-back rollout, or no known origin.
    """
    session, raw, _ = snapshot
    thread = json.loads(raw)
    rollout = c2c.rollout_path(thread.get('thread', thread), config.codex_home)
    if rollout is None:
        return None
    data = service.stable_bytes(rollout)
    recs = c2c.records_from(data)
    source = destination.get('codex_source') or {}
    start = None
    if (source.get('thread_id') == endpoint['session_id'] and Path(source.get('rollout', '')).resolve() == rollout
            and isinstance(source.get('bytes'), int) and 0 < source['bytes'] <= len(data)
            and service.digest(data[:source['bytes']]) == source.get('sha256')):
        # Codex only appends to a rollout; also require the conversation it
        # describes to still begin with what was synced (no rollback since).
        count = source.get('message_count')
        if (type(count) is not int or len(session.messages) < count
                or service.message_hash(session.messages[:count]) != source.get('messages_sha')):
            return None
        start = source['bytes']
    elif not source and round_trip_source(config.codex_home, endpoint['session_id']) == Path(destination['path']).resolve():
        start = 0  # Codex's copy of this Claude session; only its own turns are new
    if start is None:
        return None
    imported = c2c.external_import_end(recs)
    if imported:
        start = max(start, imported)
    elif start == 0:
        return None
    suffix = [r for r in recs if r[0] > start]
    if c2c.rewrites_history(suffix) or not c2c.has_content(suffix):
        return None
    return rollout, data, start


def append_codex(adapter, endpoint, destination, project, snapshot, target_snapshot, *, explicit=False):
    """Continue the bound Claude transcript with the Codex turns it lacks.

    Prefers the rollout's own records; a paginated thread (history split over
    several rollout files) is appended from the official thread's messages,
    as long as what was synced last is still an exact prefix of it.
    """
    config = adapter.config
    session = snapshot[0]
    found = codex_suffix(config, endpoint, destination, snapshot)
    if found is None:
        known = destination.get('codex_source') or {}
        if known and known.get('thread_id') != session.session_id:
            return None
        count = service.prefix_length(session.messages, endpoint.get('baseline_hash'))
        if not count or count >= len(session.messages):
            return None
        source = {'kind': 'messages', 'start': count,
                  'codex_source': {'thread_id': session.session_id, 'message_count': len(session.messages),
                                   'messages_sha': service.message_hash(session.messages)}}
    else:
        rollout, data, start = found
        end = c2c.records_from(data, start)[-1][0]
        source = {'kind': 'rollout', 'rollout': rollout, 'data': data, 'start': start, 'end': end,
                  'codex_source': service.codex_source(session, rollout, data, end)}
    target, session_id = Path(destination['path']), destination['session_id']
    raw = target_snapshot[1]
    check_claude_idle(config, destination, writing=not explicit)
    if service.stable_bytes(target) != raw:
        raise SessionBusy('Claude 记录在追加前变化，等待重新检查。')
    rows = [json.loads(line) for line in raw.decode('utf-8').splitlines() if line.strip()]
    active = [r for r in claude_active_records(rows)
              if r.get('type') in ('user', 'assistant') and not r.get('isSidechain') and not r.get('isMeta')]
    leaf = active[-1]['uuid'] if active and active[-1].get('uuid') else None
    if leaf is None:
        return None
    provenance = {'schemaVersion': 1, 'source': 'codex', 'sourceSessionId': session.session_id}
    common = dict(session_id=session_id, cwd=str(Path(project).resolve()),
                  version=service.claude_version(), branch=session.git_branch, parent=leaf)
    if source['kind'] == 'rollout':
        conv = c2c.Converter(**common, seed=f'{endpoint["session_id"]}:{source["start"]}',
                             provenance={**provenance, 'sourceRef': str(source['rollout']),
                                         'sourceBytes': [source['start'], source['end']], 'mode': 'codex-rollout-append'})
        out = conv.run([r for _, r in c2c.records_from(source['data'], source['start'])])
    else:
        conv = c2c.Converter(**common, seed=f'{endpoint["session_id"]}:m{source["start"]}',
                             provenance={**provenance, 'sourceMessages': [source['start'], len(session.messages)],
                                         'mode': 'codex-thread-append'})
        out = conv.run_messages(session.messages[source['start']:])
    report = {'direction': 'codex-to-claude', 'status': 'appended',
              'strategy': 'codex-rollout-append' if source['kind'] == 'rollout' else 'codex-thread-append',
              'source_session_id': session.session_id, 'target_session_id': session_id,
              'transcript': str(target), 'resume_command': ['claude', '--resume', session_id],
              'codex_source': source['codex_source'], 'appended': conv.stats}
    if not out:
        # Only machine preambles were new. Keep the current Claude endpoint.
        return {**report, 'status': 'unchanged'}
    if c2c.delivered_item_ids(out) & c2c.delivered_item_ids(rows):
        # Some of these Codex items are already in this transcript: the byte or
        # message baseline is off. Stop instead of sending any item twice.
        return None
    errs = c2c.validate(out, root=leaf)
    if errs:
        raise BridgeError('追加的 Claude 记录父链损坏：' + '; '.join(errs[:3]))
    payload = transcript_bytes(out + [c2c.last_prompt(out, session_id)])
    joined = raw + (b'\n' if raw and not raw.endswith(b'\n') else b'') + payload
    archive = config.state_dir / 'sync-archive' / 'appends' / session_id
    # Check the exact result Claude will read before touching the real file.
    archive.mkdir(parents=True, exist_ok=True)
    fd, check = tempfile.mkstemp(prefix='.claude-append-', suffix='.jsonl', dir=archive)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(joined)
        after = read_claude(check, project=project, native_path=target)
    finally:
        os.unlink(check)
    expected = target_snapshot[0].messages
    if (after.session_id != session_id or after.messages[:len(expected)] != expected
            or len(after.messages) <= len(expected)):
        raise BridgeError('追加后的 Claude 当前分支与预期不一致，已停止写入。')
    # The receipt identifies the appended bytes without copying the transcript.
    added = joined[len(raw):]
    receipt = archive / (service.digest(raw) + '.json')
    service.create_once(archive / (service.digest(added) + '.jsonl'), added)
    report['expected_hash'] = service.message_hash(after.messages)
    report['reopen_claude'] = check_claude_idle(config, destination, writing=not explicit)
    # A crash between the file append and the binding transaction must be
    # recoverable only for this exact pair, source revision and resulting bytes.
    service._replace_json(receipt, {'transcript': str(target), 'before_bytes': len(raw),
                                    'before_sha256': service.digest(raw), 'appended_sha256': service.digest(added),
                                    'after_sha256': service.digest(joined), 'report': report})
    service.append_existing(target, raw, added)
    report['receipt'] = str(receipt)
    report['desktop_cards'] = touch_cards(config, destination, project, out)
    return report


def recover_claude_append(config, source, destination, snapshot, target_snapshot):
    raw = target_snapshot[1]
    archive = config.state_dir / 'sync-archive' / 'appends' / destination['session_id']
    after_sha = service.digest(raw)
    source_sha = service.message_hash(snapshot[0].messages)
    for receipt in archive.glob('*.json'):
        entry = json.loads(receipt.read_bytes())
        report = entry.get('report') or {}
        if (report.get('source_session_id') == source['session_id']
                and report.get('target_session_id') == destination['session_id']
                and report['codex_source']['messages_sha'] == source_sha
                and entry['after_sha256'] == after_sha):
            return report


def transcript_bytes(rows):
    return b''.join((json.dumps(row, ensure_ascii=False) + '\n').encode() for row in rows)


def touch_cards(config, endpoint, project, out):
    """Move the Desktop row's activity time up. Cosmetic, so skipped while the app
    runs: it caches cards in memory and would overwrite the change anyway."""
    if service.desktop_is_running():
        return 'skipped-desktop-running'
    stamps = [r['timestamp'] for r in out if r.get('timestamp', '').startswith('2')]
    try:
        last = int(datetime.fromisoformat(stamps[-1].replace('Z', '+00:00')).timestamp() * 1000) if stamps else None
    except ValueError:
        last = None
    turns = sum(r['type'] == 'user' and not r.get('isMeta') and not c2c.is_tool_result(r) for r in out)
    touched = 0
    for path, card in claude_cards(config, endpoint, project):
        raw = service.stable_bytes(path)
        service.create_once(config.state_dir / 'sync-archive' / service.digest(raw) / 'card.json', raw)
        updated = {**card, 'completedTurns': (card.get('completedTurns') or 0) + turns}
        if last:
            for key in ('lastActivityAt', 'lastFocusedAt'):
                updated[key] = max(card.get(key) or 0, last)
        service._replace_json(path, updated)
        touched += 1
    return touched
