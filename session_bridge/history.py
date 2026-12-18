"""Vendor readers and a small, explicit interchange format.

Tool activity reaches the other agent as history, never as something to execute:
Codex → Claude writes native tool_use/tool_result pairs, Claude → Codex quotes it
as text. The original input is archived separately by the conversion service.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from collections import Counter
import json
from pathlib import Path
from typing import Any


class BridgeError(Exception):
    pass


class SessionBusy(BridgeError):
    """A queued backend switch may retry once the source stops writing."""


class WriterBusy(SessionBusy):
    """A loaded native writer requires the user to release the destination."""


def timestamp(value=None):
    if isinstance(value, (float, int)):
        if value > 100_000_000_000:
            value /= 1000
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')
    # Unknown source time must be deterministic across retries, not "now".
    return value or '1970-01-01T00:00:00Z'


def encoded_project(cwd):
    # Claude Code's native project directory encoding (including spaces/Unicode).
    return ''.join(c if c.isascii() and (c.isalnum() or c == '-') else '-' for c in str(cwd))


def read_jsonl(path):
    records = []
    try:
        for n, line in enumerate(Path(path).read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError('record is not an object')
            records.append(value)
    except (ValueError, UnicodeError) as exc:
        raise BridgeError(f'{path}: JSONL 第 {n} 行损坏；停止转换以免静默丢失记录：{exc}') from exc
    return records


def quoted(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def content_text(content, warnings):
    if isinstance(content, str):
        return content
    if content is None:
        return ''
    if not isinstance(content, list):
        return quoted(content)
    pieces = []
    for block in content:
        if not isinstance(block, dict):
            pieces.append(str(block))
            continue
        kind = block.get('type', '')
        if kind in ('text', 'Text', 'input_text', 'output_text', 'summary_text'):
            pieces.append(block.get('text', ''))
        elif kind in ('thinking', 'redacted_thinking'):
            warnings.append('私有思考/签名不转入目标模型上下文；原始记录保留在归档中。')
        else:
            warnings.append(f'{kind or "unknown"} 内容作为文字历史保存；附件本体没有复制。')
            pieces.append(f'[历史内容：{kind or "unknown"}]\n{quoted(block)}')
    return '\n'.join(pieces)


@dataclass
class Message:
    role: str
    text: str
    at: str
    source_id: str = ''
    kind: str = 'message'
    # Native content or preview metadata. Excluded from conversion hashes.
    item: Any = field(default=None, compare=False, repr=False)


@dataclass
class ClaudeContent:
    blocks: list
    parallel_result: bool = False


@dataclass
class Session:
    source: str
    session_id: str
    cwd: str
    messages: list[Message] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    title: str = ''
    git_branch: str = ''

    def to_dict(self):
        value = asdict(self)
        for message in value['messages']:
            message.pop('item')  # the archived source already holds it
        value['schema_version'] = 1
        value['warnings'] = list(dict.fromkeys(self.warnings))
        if any(m.at == '1970-01-01T00:00:00Z' for m in self.messages):
            value['warnings'].append('源记录缺少时间时使用 1970-01-01 占位，不推断真实发送时间。')
        return value

    def check(self, project, *, require_user=True):
        if not self.cwd or not Path(self.cwd).is_absolute():
            raise BridgeError('会话没有绝对 cwd，不能确定所属项目。')
        if Path(self.cwd).resolve() != Path(project).expanduser().resolve():
            raise BridgeError(f'项目不匹配：会话 cwd={self.cwd}，指定项目={project}。不同 worktree 也必须明确选择。')
        if not self.messages or (require_user and not any(m.role == 'user' for m in self.messages)):
            raise BridgeError('没有可转换的用户对话。')
        self.cwd = str(Path(self.cwd).resolve())
        return self


def _parallel_results(dialogue, chain):
    """Recover sibling results of parallel calls, never an abandoned chat turn."""
    calls, results, batches = {}, Counter(), Counter()
    batch = 0
    candidates = []
    for index, row in enumerate(dialogue):
        content = row['message'].get('content') if isinstance(row.get('message'), dict) else None
        blocks = content if isinstance(content, list) else []
        ids = [b.get('tool_use_id') for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_result'
               and isinstance(b.get('tool_use_id'), str) and b['tool_use_id']]
        results.update(ids)
        if id(row) not in chain:
            if row['type'] == 'user' and ids and len(ids) == len(blocks):
                candidates.append((index, row, ids))
            continue
        if row['type'] == 'user':
            # A result on the main chain closes the preceding group of
            # calls. Sequential calls in the same turn are not parallel.
            batch += 1
            continue
        uses = [b['id'] for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_use'
                and isinstance(b.get('id'), str) and b['id']]
        if not uses and (not blocks or any(isinstance(b, dict) and b.get('type') == 'text' for b in blocks)):
            batch += 1
        for key in uses:
            calls[key] = (row['uuid'], batch, index) if key not in calls else None
            batches[batch] += 1

    def matches(key, parent, index):
        if results[key] != 1 or not calls.get(key):
            return False
        caller, group, position = calls[key]
        return caller == parent and position < index and batches[group] > 1

    for index, row, ids in candidates:
        # Claude may chain A → B → result B while also writing A → result A.
        # Require an unambiguous ID, its actual parent, and another live call.
        if all(matches(key, row['parentUuid'], index) for key in ids):
            yield id(row)


def claude_active_records(records, *, parallel=None):
    """Read the latest main-branch parent chain, including edits and retries.

    Legacy flat exports without parent links keep their original linear order.
    Native logs retain abandoned branches; file order alone would replay them.
    """
    dialogue = [r for r in records if r.get('type') in ('user', 'assistant')
                and not r.get('isSidechain') and not r.get('isMeta')]
    if not dialogue or not any('parentUuid' in r for r in dialogue):
        return records
    if not all(r.get('uuid') and 'parentUuid' in r for r in dialogue):
        raise BridgeError('Claude 当前分支父链不完整，停止同步。')
    by_id = {r['uuid']: r for r in records if r.get('uuid') and not r.get('isSidechain')}
    active, seen = set(), set()
    current = dialogue[-1]['uuid']
    while current:
        if current in seen:
            raise BridgeError('Claude 当前分支父链循环，停止同步。')
        seen.add(current)
        if current not in by_id:
            raise BridgeError('Claude 当前分支缺少父记录，停止同步以免丢失历史。')
        active.add(id(by_id[current]))
        current = by_id[current].get('parentUuid')
    if any(id(r) not in active for r in dialogue):
        siblings = set(_parallel_results(dialogue, active))
        active.update(siblings)
        if parallel is not None:
            parallel.update(siblings)
    return [r for r in records if r.get('type') not in ('user', 'assistant') or id(r) in active]


def _within_claude_workspace(cwd, project):
    if not cwd.is_relative_to(project):
        return False
    parts = cwd.relative_to(project).parts
    if any(parts[i:i + 2] == ('.claude', 'worktrees') for i in range(len(parts))):
        return False
    # A nested repository or Git worktree is a separate workspace, even
    # when physically inside the selected one.
    return not any((child / '.git').exists() for child in (cwd, *cwd.parents)
                   if child != project and child.is_relative_to(project))


def _tool_text(value):
    if value is None:
        return ''
    return value if isinstance(value, str) else quoted(value)


def _claude_preview_blocks(record, content):
    """Split only the read-only preview. A user record may contain results and real text."""
    role, at, rid = record['type'], timestamp(record.get('timestamp')), record.get('uuid', '')
    bridge = record.get('sessionBridge')
    source = 'codex' if isinstance(bridge, dict) and bridge.get('source') == 'codex' else 'claude'
    lines = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get('type')
        if kind == 'text':
            lines.append(block.get('text', ''))
            continue
        if kind in ('tool_use', 'server_tool_use'):
            phase, key, body = 'call', block.get('id'), block.get('input')
        elif kind == 'tool_result' or (isinstance(kind, str) and kind.endswith('_tool_result')):
            phase, key, body = 'result', block.get('tool_use_id'), block.get('content')
            if isinstance(body, list):
                body = content_text(body, [])
        else:
            continue
        text = '\n'.join(lines)
        if text.strip():
            yield Message(role, text, at, rid)
        lines.clear()
        yield Message(role, _tool_text(body), at, rid, 'tool_history',
                      {'source': source, 'phase': phase, 'call_id': key or '', 'name': block.get('name'),
                       'is_error': bool(block.get('is_error'))})
    text = '\n'.join(lines)
    if text.strip():
        yield Message(role, text, at, rid)


def _desktop_fork_id(path, cwd, ids, records, active):
    """Accept inherited history only for a verified native Desktop branch."""
    from .discovery import claude_desktop_catalog

    path = Path(path).resolve()
    if (not cwd or path.stem not in ids or path.parent.name != encoded_project(cwd)
            or path.parent.parent.name != 'projects' or path.suffix != '.jsonl'):
        return None
    catalog, _ = claude_desktop_catalog(path.parent.parent.parent)
    card = catalog.get((path.stem, cwd))
    if not card or not (ids - {path.stem}).issubset(card['ancestors'] | card['prior_ids']):
        return None
    # A concatenation of unrelated transcripts, even of two related cards,
    # has no parent chain from the new leaf back into the inherited messages.
    chain = [r for r in records if id(r) in active and r.get('type') in ('user', 'assistant')
             and not r.get('isMeta') and not r.get('isSidechain')]
    if not chain or not all(r.get('uuid') and 'parentUuid' in r for r in chain):
        return None
    chain_ids = [r.get('sessionId') for r in chain]
    if set(chain_ids) != ids or chain_ids[-1] != path.stem:
        return None
    if any(sid != path.stem for sid in chain_ids[chain_ids.index(path.stem):]):
        return None
    return path.stem


def read_claude(path, *, project=None, allow_directory_changes=False, dialogue_only=False, project_paths=None,
                preview_tools=False, native_path=None):
    records = read_jsonl(path)
    parallel = set()
    active_records = {id(r) for r in claude_active_records(records, parallel=parallel)}
    session = Session('claude', '', '')
    ids, cwds = set(), set()
    first_cwd = None
    for record in records:
        if record.get('isSidechain'):
            continue
        if record.get('sessionId'):
            ids.add(record['sessionId'])
        if record.get('cwd'):
            cwd = str(Path(record['cwd']).resolve())
            cwds.add(cwd)
            first_cwd = first_cwd or cwd
        if record.get('type') in ('custom-title', 'ai-title'):
            session.title = record.get('customTitle') or record.get('aiTitle') or session.title
        if record.get('type') not in ('user', 'assistant') or record.get('isMeta') or id(record) not in active_records:
            continue
        msg = record.get('message', {})
        content = msg.get('content', '')
        session.git_branch = record.get('gitBranch', session.git_branch)
        if dialogue_only and isinstance(content, list):
            if preview_tools:
                session.messages.extend(_claude_preview_blocks(record, content))
                continue
            content = [block for block in content if isinstance(block, dict) and block.get('type') == 'text']
        text = content_text(content, session.warnings)
        if text.strip():
            # Retain the original block types for import. text is still the
            # stable comparison key used by existing bindings and receipts.
            item = None
            if not dialogue_only and isinstance(content, list):
                blocks = [b for b in content if not isinstance(b, dict)
                          or b.get('type') not in ('thinking', 'redacted_thinking')]
                item = ClaudeContent(blocks, id(record) in parallel)
            session.messages.append(Message(record['type'], text, timestamp(record.get('timestamp')),
                                            record.get('uuid', ''), item=item))
    roots = [Path(first_cwd)] if first_cwd else []
    if allow_directory_changes:
        roots.extend(Path(p).resolve() for p in (project_paths or []))
    directory_changes_allowed = (allow_directory_changes and first_cwd and
                                 all(any(Path(cwd).is_relative_to(root) for root in roots) for cwd in cwds))
    if project is not None and len(cwds) > 1:
        root = Path(project).expanduser().resolve()
        directory_changes_allowed = first_cwd == str(root) and all(_within_claude_workspace(Path(cwd), root) for cwd in cwds)
    if len(ids) > 1:
        fork = _desktop_fork_id(native_path or path, first_cwd, ids, records, active_records)
        if not fork:
            raise BridgeError('Claude 文件包含多个 sessionId，不能隐式合并。')
        ids = {fork}
    if len(cwds) > 1 and not directory_changes_allowed:
        raise BridgeError('Claude 会话记录包含超出本次接力范围的工作目录。')
    session.session_id = next(iter(ids), Path(path).stem)
    session.cwd = first_cwd or ''
    if len(cwds) > 1:
        session.warnings.append('会话记录包含工作目录变化。')
    session.title = session.title or next((m.text[:100] for m in session.messages
                                           if m.role == 'user' and m.kind == 'message'), '')
    session.warnings.append('Claude → Codex 由官方导入器决定分支和内容处理；工具结果可能截断，私有思考不会迁移。')
    return session.check(project) if project is not None else session


def _codex_preview_tool(item):
    """Only project known tool items. Other Codex activities can include internal context."""
    kind = item.get('type', '')
    kind = kind[:1].lower() + kind[1:]
    output = None
    failed = item.get('status') in ('failed', 'declined') or item.get('success') is False
    phase = 'call'
    if kind == 'commandExecution':
        name, body = '命令', item.get('command')
        output = item.get('aggregatedOutput', item.get('aggregated_output'))
        code = item.get('exitCode', item.get('exit_code'))
        if code is not None:
            failed = failed or code != 0
            output = f'退出码 {code}\n{output or ""}'
        elif output is None and item.get('status') in ('completed', 'failed', 'declined'):
            output = ''
    elif kind in ('mcpToolCall', 'dynamicToolCall', 'collabAgentToolCall'):
        name = ' / '.join(str(item[k]) for k in ('server', 'namespace', 'tool') if item.get(k)) or kind
        body = item.get('arguments', item.get('prompt'))
        output = item.get('result', item.get('contentItems', item.get('agentsStates')))
        if item.get('error'):
            failed, output = True, item['error']
        elif isinstance(output, dict) and output.get('isError'):
            failed = True
    elif kind == 'fileChange':
        name, body = '文件变更', item.get('changes')
    elif kind == 'webSearch':
        name, body, output = '网页搜索', item.get('query') or item.get('action'), item.get('results')
    elif kind == 'imageView':
        name, body = '查看图片', item.get('path')
    elif kind == 'imageGeneration':
        name, body = '生成图片', item.get('revisedPrompt')
        output = item.get('failure') or item.get('savedPath')
    elif kind in ('function_call', 'custom_tool_call'):
        name, body = item.get('name'), item.get('arguments', item.get('input'))
    elif kind in ('functionCallOutput', 'function_call_output', 'custom_tool_call_output'):
        phase, name, body = 'result', item.get('name'), item.get('output')
    else:
        return None
    tool = {'source': 'codex', 'phase': phase, 'call_id': item.get('call_id') or item.get('id') or '',
            'name': name, 'is_error': failed}
    if output is not None:
        tool['phase'] = 'call_result'
        tool['output'] = _tool_text(output)
    return tool, _tool_text(body)


def preview_messages(session, rows, include_tools):
    """Resolve names before pagination without moving a result next to its call."""
    names = {}
    for message, row in zip(session.messages, rows):
        if message.kind == 'message':
            yield row
        elif include_tools and message.kind == 'tool_history' and message.item:
            if session.source == 'codex':
                card = _codex_preview_tool(message.item)
                if card is None:
                    continue
                tool, row['text'] = card
            else:
                tool = dict(message.item)
            key = tool['call_id'] if isinstance(tool['call_id'], str) else ''
            tool['call_id'] = key
            if key and tool['phase'] == 'call':
                names[key] = tool['name']
            tool['name'] = tool['name'] or names.get(key) or '工具'
            yield {**row, 'tool': tool}


def add_display_item(session, item, at):
    kind = item.get('type', '')
    key = kind[:1].lower() + kind[1:]
    source_id = item.get('id', '')
    if key == 'userMessage':
        text = content_text(item.get('content', []), session.warnings)
        role, category = 'user', 'message'
    elif key == 'agentMessage':
        text = item.get('text') or content_text(item.get('content', []), session.warnings)
        if text == '<EXTERNAL SESSION IMPORTED>':
            return  # Official importer's UI marker, not a conversation message.
        role, category = 'assistant', 'message'
    elif key == 'reasoning':
        # Only public summaries; neither encrypted payload nor private reasoning content.
        text = content_text(item.get('summary', []), session.warnings)
        role, category = 'assistant', 'reasoning_summary'
        session.warnings.append('仅保留公开推理摘要；私有推理状态不能迁移。')
    else:
        text = f'[Codex 历史活动：{kind}；仅供参考，不执行]\n{quoted(item)}'
        role, category = 'assistant', 'tool_history'
        session.warnings.append('工具调用和结果作为历史导入；写入 Claude 时显示为工具卡片，不会重新执行。')
    if text.strip():
        session.messages.append(Message(role, text, timestamp(at), source_id, category,
                                        item if category == 'tool_history' else None))


def read_codex_thread(thread, *, allow_running=False):
    session = Session('codex', thread['id'], thread.get('cwd', ''), title=thread.get('name') or thread.get('preview', ''))
    session.git_branch = (thread.get('gitInfo') or {}).get('branch', '') or ''
    for turn in thread.get('turns', []):
        if not allow_running and turn.get('status') in ('inProgress', 'in_progress'):
            raise SessionBusy('源 Codex 会话仍在运行，请等这一轮完成后转换。')
        for item in turn.get('items', []):
            add_display_item(session, item, item.get('completedAtMs') or turn.get('startedAt') or thread.get('createdAt'))
    return session


def read_codex_file(path):
    if Path(path).suffix == '.json':
        obj = json.loads(Path(path).read_text(encoding='utf-8'))
        return read_codex_thread(obj.get('thread', obj))
    records = read_jsonl(path)
    meta = next((r.get('payload', {}) for r in records if r.get('type') == 'session_meta'), {})
    if not meta.get('id'):
        raise BridgeError('没有 Codex session_meta；请使用 --thread 从官方 app-server 导出。')
    if meta.get('history_mode') == 'paginated' or meta.get('historyMode') == 'paginated':
        raise BridgeError('这是分页 rollout，请使用 --thread 让 Codex 官方接口加载完整历史。')
    session = Session('codex', meta['id'], meta.get('cwd', ''))
    session.git_branch = (meta.get('git') or {}).get('branch', '') or ''
    # Within each turn prefer response_item; item_completed is its UI projection.
    groups, group = [], []
    for record in records:
        payload = record.get('payload') or {}
        if record.get('type') == 'event_msg' and payload.get('type') in ('task_started', 'turn_started'):
            groups.append(group)
            group = []
        group.append(record)
    groups.append(group)
    for group in groups:
        native_messages = Counter()
        has_native_tools = False
        has_native_reasoning = False
        typed_messages = set()
        for record in group:
            payload = record.get('payload') or {}
            if record.get('type') == 'response_item':
                if payload.get('type') == 'message':
                    native_messages[(payload.get('role'), content_text(payload.get('content', []), []))] += 1
                elif payload.get('type') == 'reasoning':
                    has_native_reasoning = True
                else:
                    has_native_tools = True
            elif record.get('type') == 'event_msg' and payload.get('type') == 'item_completed':
                item = payload.get('item', {})
                key = item.get('type', '').lower()
                if key in ('usermessage', 'agentmessage'):
                    role = 'user' if key == 'usermessage' else 'assistant'
                    typed_messages.add((role, item.get('text') or content_text(item.get('content', []), [])))
        remaining_native = native_messages.copy()
        for record in group:
            kind, payload, at = record.get('type', ''), record.get('payload') or {}, record.get('timestamp')
            if kind in ('page', 'page_ref', 'page_reference', 'history_page') or 'page' in kind:
                raise BridgeError('这是分页 rollout，请使用 --thread 让 Codex 官方接口加载完整历史。')
            if kind == 'event_msg' and payload.get('type') == 'item_completed':
                item = payload.get('item', {})
                key = item.get('type', '').lower()
                if key in ('usermessage', 'agentmessage'):
                    pair = ('user' if key == 'usermessage' else 'assistant', item.get('text') or content_text(item.get('content', []), []))
                    if remaining_native[pair] > 0:
                        remaining_native[pair] -= 1
                        continue
                elif key == 'reasoning' and has_native_reasoning:
                    continue
                elif key != 'reasoning' and has_native_tools:
                    continue
                add_display_item(session, item, at)
            elif kind == 'event_msg' and payload.get('type') in ('user_message', 'agent_message'):
                role = 'user' if payload['type'] == 'user_message' else 'assistant'
                text = payload.get('message', '')
                if text and text != '<EXTERNAL SESSION IMPORTED>' and not native_messages[(role, text)] and (role, text) not in typed_messages:
                    session.messages.append(Message(role, text, timestamp(at)))
            elif kind == 'compacted':
                session.warnings.append('源记录包含上下文压缩；目标历史不恢复模型内部压缩状态，原始记录保留在归档。')
            if kind != 'response_item':
                continue
            ptype = payload.get('type')
            if ptype == 'message':
                role = payload.get('role')
                text = content_text(payload.get('content', []), session.warnings)
                if text == '<EXTERNAL SESSION IMPORTED>':
                    continue
                if role in ('user', 'assistant') and text.strip():
                    session.messages.append(Message(role, text, timestamp(at), payload.get('id') or ''))
                elif text.strip():
                    session.messages.append(Message('assistant', f'[历史 {role} 上下文]\n{text}', timestamp(at), kind='context'))
            elif ptype == 'reasoning':
                add_display_item(session, {'type': 'reasoning', 'summary': payload.get('summary', [])}, at)
            elif ptype:
                add_display_item(session, payload, at)
    from .codex_to_claude import split_user_message
    session.title = next((t[:100] for t in (split_user_message(m.text)[0] for m in session.messages if m.role == 'user') if t), '')
    return session
