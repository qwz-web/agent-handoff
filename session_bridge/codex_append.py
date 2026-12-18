"""Append visible, inert Claude history to a bound Codex thread without an import mapping."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import uuid

from . import service
from .claude_to_codex import append_messages
from .history import BridgeError, SessionBusy, WriterBusy
from .rpc import AppServer


@contextmanager
def writer_lock(config, tid):
    # The app-server holds this same exclusive lock for a resumed thread.
    folder = config.codex_home / 'thread-writer-locks'
    folder.mkdir(exist_ok=True)
    lock = folder / (tid + '.lock')
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WriterBusy('原 Codex 会话正被占用。请关闭这条会话，释放后再同步。')
        if not os.path.samestat(os.fstat(handle.fileno()), lock.stat()):
            raise SessionBusy('Codex 会话正在释放，等待重新检查。')
        yield


def records(tid, messages, key, ordinal):
    """Store the model-visible message and its UI event in the native turn format."""
    rows = []

    def emit(kind, payload):
        row = {'type': kind, 'payload': payload, 'timestamp': stamp}
        if ordinal is not None:
            row['ordinal'] = ordinal + len(rows)
        rows.append(row)

    turn = None
    for index, message in enumerate(messages):
        stamp = message.at
        seconds = int(datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp())
        user = message.role == 'user'
        if not turn or user:
            if turn:
                emit('event_msg', {'type': 'task_complete', 'turn_id': turn, 'last_agent_message': None})
            turn = str(uuid.uuid5(uuid.NAMESPACE_URL, f'bridge:{key}:{index}'))
            emit('event_msg', {'type': 'task_started', 'turn_id': turn, 'started_at': seconds,
                               'collaboration_mode_kind': 'default'})
        if ordinal is None:
            event = ({'type': 'user_message', 'local_images': [], 'local_audio': [], 'text_elements': []}
                     if user else {'type': 'agent_message'})
            emit('event_msg', {**event, 'message': message.text})
        else:
            item = {'id': f'bridge-{key}-{index}', 'type': 'UserMessage' if user else 'AgentMessage',
                    'content': [{'type': 'text' if user else 'Text', 'text': message.text}]}
            emit('event_msg', {'type': 'item_completed', 'thread_id': tid, 'turn_id': turn,
                               'item': item, 'completed_at_ms': seconds * 1000})
        emit('response_item', {'type': 'message', 'role': message.role,
                               'content': [{'type': 'input_text' if user else 'output_text', 'text': message.text}]})
    emit('event_msg', {'type': 'task_complete', 'turn_id': turn, 'last_agent_message': None})
    return b''.join((json.dumps(row, ensure_ascii=False) + '\n').encode() for row in rows)


def receipt_path(config, source, destination, expected):
    tid = destination['session_id']
    key = service.digest(service.json_bytes([tid, source['session_id'], destination['baseline_hash'], expected]))
    return config.state_dir / 'sync-archive' / 'appends' / tid / (key + '.json')


def recover(config, source, destination, snapshot, target_snapshot):
    expected = service.message_hash(target_snapshot[0].messages)
    receipt = receipt_path(config, source, destination, expected)
    if receipt.exists():
        saved = json.loads(receipt.read_bytes())
        if saved.get('source_sha256') == service.digest(snapshot[1]):
            return saved['report']


def append(adapter, source, destination, project, snapshot, target_snapshot):
    config = adapter.config
    tid = destination['session_id']
    thread = json.loads(target_snapshot[1])
    mode = thread.get('historyMode')
    path = Path(thread.get('path') or '').resolve()
    if (thread.get('id') != tid or mode not in ('legacy', 'paginated')
            or not path.is_relative_to(config.codex_home / 'sessions')
            or not path.name.endswith('-' + tid + '.jsonl')):
        raise BridgeError('无法确认原 Codex 会话的本地记录格式或位置，已停止追加。')
    offset = service.prefix_length(snapshot[0].messages, source['baseline_hash'])
    if not offset or offset >= len(snapshot[0].messages):
        return None
    messages = list(append_messages(snapshot[0].messages[offset:]))
    if not messages:
        return None
    expected = service.message_hash(target_snapshot[0].messages + messages)
    receipt = receipt_path(config, source, destination, expected)
    archive = receipt.parent
    report = {'direction': 'claude-to-codex', 'status': 'appended', 'strategy': 'codex-native-append',
              'source_session_id': source['session_id'], 'target_session_id': tid,
              'resume_command': ['codex', 'resume', tid], 'expected_hash': expected, 'receipt': str(receipt)}
    service.create_once(archive / (service.digest(snapshot[1]) + '.source.jsonl'), snapshot[1])
    with writer_lock(config, tid):
        data = service.stable_bytes(path)
        if not data.endswith(b'\n'):
            raise SessionBusy('Codex 原生会话尾部尚未写完。')
        first = json.loads(data[:data.index(b'\n')])
        meta = first['payload']
        if (first['type'] != 'session_meta' or meta.get('id') != tid
                or meta.get('history_mode', 'legacy') != mode):
            raise BridgeError('Codex 原生记录与绑定的线程不匹配，已停止追加。')
        if service.stable_bytes(source['path']) != snapshot[1]:
            raise SessionBusy('Claude 来源已更新，等待重新读取。')
        # A paginated index can lag the file after an interrupted append. In
        # that case only rebuild the projection, never append the same turn twice.
        saved = json.loads(receipt.read_bytes()) if receipt.exists() else None
        if saved:
            written = data[:saved['after_bytes']]
            if service.digest(written) != saved['after_sha256'] and service.digest(data) != saved['before_sha256']:
                raise BridgeError('上次追加后 Codex 记录已变化，请核对原会话。')
        if not saved or service.digest(data) == saved['before_sha256']:
            current = adapter.read(destination, project)
            if (service.message_hash(current[0].messages) != destination['baseline_hash']
                    or json.loads(current[1]).get('path') != thread['path']):
                raise SessionBusy('Codex 目标在追加前变化，等待重新检查。')
            ordinal = None
            if mode == 'paginated':
                last = json.loads(data.rstrip().rsplit(b'\n', 1)[-1])
                if first.get('ordinal') != 0 or type(last.get('ordinal')) is not int:
                    raise BridgeError('Codex 分页记录不完整，已停止追加。')
                ordinal = last['ordinal'] + 1
            added = records(tid, messages, receipt.stem, ordinal)
            service.create_once(receipt.with_suffix('.jsonl'), added)
            service.create_once(receipt, service.json_bytes({
                'source': source['session_id'], 'before_sha256': service.digest(data),
                'after_sha256': service.digest(data + added), 'after_bytes': len(data) + len(added),
                'source_sha256': service.digest(snapshot[1]), 'report': report}))
            service.append_existing(path, data, added)
    if mode == 'paginated':
        # Let Codex project the new events itself. Never edit its SQLite indexes.
        with AppServer(config.codex_bin, config.codex_home, env=config.env) as rpc:
            rpc.call('thread/resume', {'threadId': tid, 'excludeTurns': True})
    return report
