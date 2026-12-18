"""Bounded newline JSON-RPC client for the installed official Codex app-server."""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

from .history import BridgeError, SessionBusy, read_codex_thread


class ThreadMissing(BridgeError):
    """The native reader cannot locate this id. Check local storage as well."""


# Codex ships its CLI inside the desktop app on macOS; a terminal-started
# server often has no `codex` on PATH even though the app is installed.
APP_BUNDLES = ('ChatGPT', 'Codex')


def resolve_codex_bin(value='codex', *, roots=None):
    """A runnable path to the Codex CLI, or `value` unchanged when none exists.

    An explicit path is kept as given so a wrong one still reports itself.
    """
    candidate = str(value or 'codex')
    if os.sep in candidate:
        return str(Path(candidate).expanduser())
    found = shutil.which(candidate)
    if found:
        return found
    roots = (Path('/Applications'), Path.home() / 'Applications') if roots is None else roots
    for root in roots:
        for app in APP_BUNDLES:
            path = Path(root) / f'{app}.app/Contents/Resources/codex-cli/bin' / candidate
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    return candidate


class AppServer:
    def __init__(self, binary='codex', codex_home=None, timeout=90, env=None):
        child_env = dict(os.environ if env is None else env)
        if codex_home:
            child_env['CODEX_HOME'] = str(Path(codex_home).expanduser().resolve())
        self.process = subprocess.Popen([resolve_codex_bin(binary), 'app-server', '--listen', 'stdio://'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=child_env)
        self.inbox = queue.Queue()
        self.pending = []
        self.timeout, self.next_id = timeout, 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    self.inbox.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.inbox.put(None)

    def __enter__(self):
        try:
            self.call('initialize', {'clientInfo': {'name': 'local_session_bridge', 'version': '0.1.0'},
                                     'capabilities': {'experimentalApi': True}})
            self.send({'method': 'initialized'})
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join(timeout=2)
        self.process.stdout.close()

    def send(self, message):
        try:
            self.process.stdin.write((json.dumps(message, ensure_ascii=False) + '\n').encode())
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise BridgeError('Codex app-server 连接已经关闭。') from exc

    def _receive(self, deadline):
        try:
            message = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as exc:
            raise BridgeError('等待 Codex app-server 超时；操作可能已完成，请先重试检测，不要直接重复写入。') from exc
        if message is None:
            raise BridgeError(f'Codex app-server 提前退出（exit={self.process.poll()}）。')
        if 'method' in message and 'id' in message:
            # Import/read must never request approval or start model work.
            self.send({'id': message['id'], 'error': {'code': -32601, 'message': 'History-only client'}})
        return message

    def call(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self.send({'id': request_id, 'method': method, 'params': params})
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self._receive(deadline)
            if msg.get('id') == request_id and 'method' not in msg:
                if 'error' in msg:
                    error = msg['error']
                    if (method == 'thread/read' and error.get('code') == -32600
                            and error.get('message') == 'thread not loaded: ' + params['threadId']):
                        raise ThreadMissing(error['message'])
                    raise BridgeError(f'{method}: {error}')
                return msg.get('result', {})
            if 'method' in msg and 'id' not in msg:
                self.pending.append(msg)

    def wait_import(self, import_id):
        deadline = time.monotonic() + self.timeout
        while True:
            for i, msg in enumerate(self.pending):
                if msg.get('method') == 'externalAgentConfig/import/completed' and msg.get('params', {}).get('importId') == import_id:
                    return self.pending.pop(i)['params']
            self.pending.append(self._receive(deadline))

    def pages(self, method, params):
        seen = set()
        while True:
            page = self.call(method, params)
            yield from page.get('data', [])
            cursor = page.get('nextCursor')
            if cursor is None:
                return
            if cursor in seen:
                raise BridgeError('Codex 分页游标重复，已停止以避免不完整导出。')
            seen.add(cursor)
            params = {**params, 'cursor': cursor}

    def read_thread(self, thread_id):
        thread = self.call('thread/read', {'threadId': thread_id, 'includeTurns': False})['thread']
        if thread.get('historyMode') == 'paginated':
            turns = list(self.pages('thread/turns/list', {'threadId': thread_id, 'sortDirection': 'asc', 'itemsView': 'notLoaded', 'limit': 100}))
            by_id = {turn['id']: turn for turn in turns}
            for turn in turns:
                turn['items'] = []
            for entry in self.pages('thread/items/list', {'threadId': thread_id, 'sortDirection': 'asc', 'limit': 100}):
                if entry['turnId'] not in by_id:
                    raise BridgeError('读取期间会话新增了轮次，请等待源会话空闲后重试。')
                item = dict(entry['item'])
                item['completedAtMs'] = entry.get('completedAtMs') or item.get('completedAtMs')
                by_id[entry['turnId']]['items'].append(item)
            for turn in turns:
                turn['itemsView'] = 'full'
            thread['turns'] = turns
        else:
            thread = self.call('thread/read', {'threadId': thread_id, 'includeTurns': True})['thread']
        return thread

    def read_stable_thread(self, thread_id):
        thread = self.read_thread(thread_id)
        current = self.call('thread/read', {'threadId': thread_id, 'includeTurns': False})['thread']
        if (current.get('updatedAt'), current.get('status')) != (thread.get('updatedAt'), thread.get('status')):
            # An official read may repair the index and change updatedAt without
            # adding a message. Compare a second full semantic snapshot before
            # treating that metadata repair as a competing conversation change.
            second = self.read_thread(thread_id)
            before = [(m.role, m.text, m.kind) for m in read_codex_thread(thread).messages]
            after = [(m.role, m.text, m.kind) for m in read_codex_thread(second).messages]
            if before != after:
                raise SessionBusy('读取期间 Codex 对话内容变化，等待本轮完成后重试。')
            return second
        return thread
