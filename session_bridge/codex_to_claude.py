"""Codex rollout -> native Claude Code transcript records.

Adapted from claudeimportfromcodex (https://github.com/FredrikAhman/claudeimportfromcodex,
MIT License, Copyright (c) 2026 FredrikAhman), src/codex_import.py. Kept: which rollout
records carry content, splitting machine preambles from what the user typed, archive-mode
tool history, byte-offset appends, and the external-import marker for round trips.
Changed for this App: machine preambles (AGENTS.md, environment context, plugin
catalogues, developer injections) and provenance banners are dropped rather than kept
as isMeta input, record ids are deterministic so retries write identical bytes, and
only archive mode exists, so tool history is never replayed as a real tool call.
"""
import json
from pathlib import Path
import re
import shlex
from urllib.parse import unquote, urlparse
import uuid

from .history import BridgeError, quoted

CONTENT_TYPES = {'message', 'reasoning', 'function_call', 'function_call_output',
                 'custom_tool_call', 'custom_tool_call_output'}
# Records that sit on Claude's conversation chain; others are session metadata.
CHAIN_TYPES = {'user', 'assistant', 'system', 'attachment'}
# Codex replays an imported Claude session as turns with these ids.
EXTERNAL_TURN_PREFIX = 'external-import-turn'
# Rewrites of earlier history; a byte suffix no longer describes the conversation.
REWRITE_EVENTS = {'thread_rolled_back'}

WRAPPER_TAGS = ('recommended_plugins', 'system-reminder', 'command-name',
                'command-message', 'command-args', 'command-contents',
                'user_instructions', 'environment_context', 'turn_aborted',
                'local-command-stdout', 'local-command-caveat', 'INSTRUCTIONS',
                'user-prompt-submit-hook')
_TAGS = '|'.join(WRAPPER_TAGS)
WRAPPER_RE = re.compile(rf'<({_TAGS})\b.*?</\1>|<({_TAGS})\b[^>]*/?>', re.S | re.I)
# Codex Desktop separates its preamble from the typed prompt with this header.
REQUEST_RE = re.compile(r'^#{1,6}[ \t]*My request:?[ \t]*$', re.M | re.I)
FILES_BLOCK_RE = re.compile(
    r'^#{1,6}[ \t]*Files (?:mentioned|pasted|attached) by the user:?.*?(?=^#{1,6}[ \t]*My request|^#[ \t]|\Z)',
    re.M | re.S | re.I)
# "## name: /abs/path" entries inside the files block name what the user attached.
ATTACHMENT_RE = re.compile(r'^#{1,6}[ \t]*\S.*?:[ \t]*(/\S.*?)[ \t]*$', re.M)
AGENTS_HDR_RE = re.compile(r'^#{1,6}[ \t]*(AGENTS|CLAUDE)\.md instructions\b.*$', re.M | re.I)


def split_user_message(raw):
    """Return what the human typed, plus the files they attached. Preambles are dropped."""
    raw = raw or ''
    attachments = [m.group(1) for block in FILES_BLOCK_RE.findall(raw) for m in ATTACHMENT_RE.finditer(block)]
    m = REQUEST_RE.search(raw)
    text = raw[m.end():] if m else FILES_BLOCK_RE.sub('\n', raw)
    text = AGENTS_HDR_RE.sub('\n', WRAPPER_RE.sub('\n', text)).strip()
    return text, attachments


def text_of(blocks):
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ''
    parts = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get('type') in ('input_text', 'output_text', 'text'):
            parts.append(b.get('text', ''))
        elif b.get('type') == 'input_image':
            parts.append('[image]')
    return ''.join(parts)


def unwrap_exec(raw):
    """Codex `exec` output is a JSON envelope around the real stdout."""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw
    if isinstance(obj, dict) and isinstance(obj.get('output'), str):
        code = obj.get('exit_code')
        return obj['output'] if code in (0, None) else f'(exit {code})\n{obj["output"]}'
    return raw


def fence(body, lang=''):
    """A code block that the body's own backticks cannot close early."""
    ticks = '`' * max(3, max(map(len, re.findall(r'`+', body)), default=0) + 1)
    return f'{ticks}{lang}\n{body}\n{ticks}'


def shell_command(command):
    """The command line Codex ran, without its `/bin/zsh -lc` wrapper."""
    parts = command
    if isinstance(command, str):
        try:
            parts = shlex.split(command)
        except ValueError:
            return command
    if not isinstance(parts, list):
        return str(command or '')
    if len(parts) == 3 and Path(str(parts[0])).name in ('sh', 'bash', 'zsh') and parts[1] in ('-c', '-lc'):
        return str(parts[2])
    return command if isinstance(command, str) else shlex.join(map(str, parts))


def local_path(value):
    if isinstance(value, str) and value.startswith('file://'):
        return unquote(urlparse(value).path)
    return str(value or '')


def _field(item, *keys):
    return next((item[k] for k in keys if item.get(k) not in (None, '')), None)


# Codex names for running a shell command; all become Claude's `Bash`.
SHELL_NAMES = {'exec', 'exec_command', 'shell', 'shell_command', 'local_shell',
               'unified_exec', 'command_execution'}
_TOOL_NAME_RE = re.compile(r'[^A-Za-z0-9_-]+')


def claude_tool_name(raw):
    name = _TOOL_NAME_RE.sub('_', str(raw or 'tool')).strip('_')[:64]
    return name or 'tool'


def claude_call(name, args):
    """(Claude tool name, tool input) for one Codex tool call.

    Shell commands become `Bash` so Claude Code draws its own Bash card; MCP
    calls keep Claude's `mcp__server__tool` naming. Everything else keeps a
    sanitised Codex name and its arguments.
    """
    raw = str(name or 'tool')
    args = args if isinstance(args, dict) else {'input': args}
    command = args.get('command') or args.get('cmd')
    if isinstance(command, list):
        command = shell_command(command)
    if raw.lower() in SHELL_NAMES and isinstance(command, str) and command.strip():
        return 'Bash', {'command': command}
    if raw.lower() in ('web_search', 'websearch') and isinstance(args.get('query'), str):
        return 'WebSearch', {'query': args['query']}
    if '__' in raw:
        return 'mcp__' + claude_tool_name(raw), args
    name = claude_tool_name(raw)
    if name == 'tool':
        # A name with nothing ASCII left keeps the original beside its input.
        return name, {'name': raw, **args}
    return name, args


def tool_use_result(name, body):
    """The `toolUseResult` Claude Code records next to a Bash result."""
    if name == 'Bash':
        return {'stdout': body, 'stderr': '', 'interrupted': False, 'isImage': False}
    return None


def tool_item_call(item):
    """(name, input, output, toolUseResult) for a thread item that ran a tool.

    None when the item is not tool activity or Codex recorded no result: such
    an item stays assistant text, because a tool_use without its result would
    make the transcript unusable when Claude resumes it.
    """
    kind = item.get('type', '')
    key = kind[:1].lower() + kind[1:]
    if key == 'commandExecution':
        name, args = 'Bash', {'command': shell_command(item.get('command'))}
        out = item.get('aggregatedOutput', item.get('aggregated_output'))
        code = item.get('exitCode', item.get('exit_code'))
        # A finished command produced a result even when it printed nothing:
        # `git diff --check` or `cat > file` write no stdout. Only one that is
        # still running stays text, since a tool_use without its result would
        # break the transcript when Claude resumes it.
        status = str(item.get('status') or '').lower()
        if not (status in ('completed', 'failed', 'declined') or code is not None
                or item.get('completedAtMs') or item.get('completed_at_ms')):
            return None
        body = '' if out is None else str(out)
        if code not in (None, 0):
            body = f'(exit {code})' + (f'\n{body}' if body else '')
        return name, args, body, tool_use_result(name, body)
    if key == 'fileChange':
        changes = item.get('changes') or []
        if isinstance(changes, dict):
            changes = [{'path': p, **(c if isinstance(c, dict) else {})} for p, c in changes.items()]
        changes = [c for c in changes if isinstance(c, dict)]
        if not changes:
            return None
        return 'apply_patch', {'changes': changes}, _change_text(changes), None
    if key == 'imageView':
        # Codex records that it opened an image, with no text result. Claude reads
        # images with `Read`, so the card says the same thing as the record.
        path = local_path(item.get('path'))
        if not path:
            return None
        return 'Read', {'file_path': path}, f'[图片] {path}\n（Codex 查看过这张图片；图片本体没有复制到这条会话）', None
    if key == 'webSearch':
        query = item.get('query')
        if not isinstance(query, str) or not query.strip():
            return None
        return 'WebSearch', {'query': query}, '（Codex 执行过这次网页搜索；搜索结果没有保存在记录中）', None
    if key == 'mcpToolCall':
        name = 'mcp__' + '__'.join(str(p) for p in (item.get('server'), item.get('tool')) if p).strip('_')
        args = item.get('arguments')
        result, error = item.get('result'), item.get('error')
        if error:
            body = error.get('message', quoted(error)) if isinstance(error, dict) else str(error)
            body = f'(error)\n{body}'
        elif isinstance(result, dict) and isinstance(result.get('content'), list):
            body = text_of(result['content']) or quoted(result)
        elif result is not None:
            body = result if isinstance(result, str) else quoted(result)
        else:
            return None
        return name, args if isinstance(args, dict) else {'arguments': args}, body, None
    return None


def _change_text(changes):
    parts = []
    for change in changes:
        action = change.get('kind') or change.get('type') or 'update'
        if isinstance(action, dict):
            action = action.get('type') or 'update'
        diff = _field(change, 'diff', 'unified_diff')
        body = diff or _field(change, 'content') or ''
        parts.append(f'- {action} `{change.get("path", "")}`' + (f'\n\n{fence(body, "diff" if diff else "")}' if body else ''))
    return '\n\n'.join(parts)


def tool_item_parts(item):
    """(call, output) Claude text for a Codex thread item that is not a message.

    Accepts both the app-server's camelCase items and the rollout's
    PascalCase/snake_case ones. Either part may be None.
    """
    kind = item.get('type', '')
    key = kind[:1].lower() + kind[1:]
    if key == 'commandExecution':
        call = '**[codex tool call: `exec`]**\n\n' + fence(shell_command(item.get('command')))
        out, code = _field(item, 'aggregatedOutput', 'aggregated_output'), _field(item, 'exitCode', 'exit_code')
        if out is None and code in (None, 0):
            return call, None
        body = (out or '') if code in (None, 0) else f'(exit {code})' + (f'\n{out}' if out else '')
        return call, '**[codex tool output]**\n\n' + fence(body)
    if key == 'fileChange':
        changes = item.get('changes') or []
        if isinstance(changes, dict):
            changes = [{'path': p, **(c if isinstance(c, dict) else {})} for p, c in changes.items()]
        parts = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            action = change.get('kind') or change.get('type') or 'update'
            if isinstance(action, dict):
                action = action.get('type') or 'update'
            diff = _field(change, 'diff', 'unified_diff')
            body = diff or _field(change, 'content') or ''
            parts.append(f'- {action} `{change.get("path", "")}`' + (f'\n\n{fence(body, "diff" if diff else "")}' if body else ''))
        status = item.get('status')
        note = f' ({status})' if status not in (None, 'completed') else ''
        return '**[codex file change]**' + note + '\n\n' + '\n\n'.join(parts), None
    if key == 'mcpToolCall':
        name = '__'.join(str(p) for p in (item.get('server'), item.get('tool')) if p) or 'mcp'
        args = item.get('arguments')
        call = f'**[codex tool call: `{name}`]**\n\n' + fence(json.dumps(args, indent=2, ensure_ascii=False), 'json')
        result, error = item.get('result'), item.get('error')
        if error:
            body = error.get('message', quoted(error)) if isinstance(error, dict) else str(error)
            body = f'(error)\n{body}'
        elif isinstance(result, dict) and isinstance(result.get('content'), list):
            body = text_of(result['content']) or quoted(result)
        elif result is not None:
            body = result if isinstance(result, str) else quoted(result)
        else:
            return call, None
        return call, '**[codex tool output]**\n\n' + fence(body)
    if key == 'webSearch':
        return f'**[codex web search]** {item.get("query") or ""}'.rstrip(), None
    if key == 'imageView':
        return f'**[codex image view]** `{local_path(item.get("path"))}`', None
    if key == 'contextCompaction':
        return None, None  # Codex's own context bookkeeping, not conversation
    rest = {k: v for k, v in item.items() if k not in ('type', 'id', 'startedAtMs', 'completedAtMs')}
    return f'**[codex {kind or "activity"}]**' + (f'\n\n{fence(quoted(rest), "json")}' if rest else ''), None


def source_item_id(payload):
    """Stable id of a rollout response item: its own id, else its tool call id."""
    if payload.get('id'):
        return str(payload['id'])
    if payload.get('call_id'):
        return f'{payload.get("type", "")}:{payload["call_id"]}'
    return ''


def delivered_item_ids(rows):
    """Codex item ids already written into a Claude transcript by this App."""
    ids = set()
    for r in rows:
        meta = r.get('sessionBridge')
        if isinstance(meta, dict) and meta.get('source') in (None, 'codex'):
            ids.add(meta.get('sourceItemId') or meta.get('sourceMessageId') or '')
    return ids - {''}


def is_tool_result(record):
    """A user record that only carries a tool result, not something typed."""
    content = (record.get('message') or {}).get('content')
    return record.get('type') == 'user' and isinstance(content, list) and any(
        isinstance(b, dict) and b.get('type') == 'tool_result' for b in content)


def records_from(data, start=0):
    """(offset just past the line, record) for each complete JSON line in data[start:].

    A line Codex is still writing has no newline yet and is left for the next run, so
    an offset taken from here never lands inside a record. A complete line that does
    not parse is corruption, never skipped.
    """
    out, pos = [], start
    while pos < len(data):
        nl = data.find(b'\n', pos)
        if nl < 0:
            break  # unterminated tail: still being written
        end = nl + 1
        line = data[pos:end].strip()
        if line:
            try:
                value = json.loads(line)
            except ValueError as exc:
                raise BridgeError(f'Codex rollout 偏移 {pos} 处的记录损坏；停止转换以免静默丢失记录。') from exc
            if isinstance(value, dict):
                out.append((end, value))
        pos = end
    return out


def external_import_end(recs):
    """Offset just past the Claude history Codex replayed into this thread, if any."""
    end = None
    for off, r in recs:
        p = r.get('payload') or {}
        if (r.get('type') == 'event_msg' and p.get('type') == 'task_complete'
                and str(p.get('turn_id', '')).startswith(EXTERNAL_TURN_PREFIX)):
            end = off
    return end


def rewrites_history(recs):
    return any(r.get('type') == 'event_msg' and (r.get('payload') or {}).get('type') in REWRITE_EVENTS
               for _, r in recs)


def has_content(recs):
    return any(r.get('type') == 'response_item' and (r.get('payload') or {}).get('type') in CONTENT_TYPES
               for _, r in recs)


class Converter:
    def __init__(self, *, session_id, cwd, version, branch='', parent=None, seed='', provenance=None):
        self.session_id = session_id
        self.cwd = cwd
        self.version = version
        self.branch = branch
        self.parent = parent
        self.seed = seed
        self.provenance = provenance or {}
        self.item_id = ''  # Codex item behind the records being emitted
        self.pending = None  # tool call waiting for its result record
        self.out = []
        self.counter = 0
        self.stats = {'user': 0, 'assistant': 0, 'tool_call': 0, 'tool_output': 0,
                      'reasoning_kept': 0, 'reasoning_dropped': 0, 'preamble_dropped': 0}

    def _id(self):
        self.counter += 1
        return str(uuid.uuid5(uuid.UUID(self.session_id), f'codex-import:{self.seed}:{self.counter}'))

    def envelope(self, kind, ts):
        rid = self._id()
        rec = {'parentUuid': self.parent, 'isSidechain': False, 'userType': 'external',
               'cwd': self.cwd, 'sessionId': self.session_id, 'version': self.version,
               'gitBranch': self.branch, 'type': kind, 'uuid': rid,
               'timestamp': ts or '1970-01-01T00:00:00Z'}
        if self.provenance or self.item_id:
            rec['sessionBridge'] = {**self.provenance, **({'sourceItemId': self.item_id} if self.item_id else {})}
        self.parent = rid
        return rec

    def emit_user(self, content, ts, meta=False):
        rec = self.envelope('user', ts)
        rec['message'] = {'role': 'user', 'content': content}
        if meta:
            # Claude Code's marker for machine-generated turns: kept, not shown as typed.
            rec['isMeta'] = True
        self.out.append(rec)
        return rec

    def emit_assistant(self, text, ts, *, blocks=None, stop_reason='end_turn'):
        rec = self.envelope('assistant', ts)
        rec['message'] = {'id': 'msg_' + uuid.UUID(rec['uuid']).hex, 'type': 'message',
                          'role': 'assistant', 'model': 'codex-imported',
                          'content': blocks if blocks is not None else [{'type': 'text', 'text': text}],
                          'stop_reason': stop_reason, 'stop_sequence': None,
                          'usage': {'input_tokens': 0, 'output_tokens': 0}}
        self.out.append(rec)
        return rec

    def emit_tool(self, name, tool_input, output, ts, *, call_ts='', result=None,
                  call_item='', output_item=''):
        """One Codex tool call as the pair Claude Code itself writes.

        The tool_use and its tool_result are adjacent records: Claude shows the
        call as its own tool card, and a resumed session stays valid history.
        """
        self.item_id = call_item
        rec = self.emit_assistant('', call_ts or ts, stop_reason='tool_use',
                                  blocks=[{'type': 'tool_use', 'id': '',
                                           'name': name, 'input': tool_input}])
        rec['message']['content'][0]['id'] = 'toolu_' + uuid.UUID(rec['uuid']).hex[:24]
        self.stats['tool_call'] += 1
        tool_id = rec['message']['content'][0]['id']
        self.item_id = output_item or call_item
        result_rec = self.emit_user([{'type': 'tool_result', 'tool_use_id': tool_id,
                                      'content': output if output is not None else ''}], ts)
        # Native transcripts name the assistant record behind a result.
        result_rec['sourceToolAssistantUUID'] = rec['uuid']
        if result:
            result_rec['toolUseResult'] = result
        self.stats['tool_output'] += 1
        return rec, result_rec

    def flush_call(self):
        """A call whose result never arrived stays assistant text, so no dangling tool_use."""
        pending, self.pending = self.pending, None
        if pending:
            self.item_id = pending['item']
            self.stats['tool_call'] += 1
            self.emit_assistant(pending['text'], pending['ts'])

    def run_messages(self, messages):
        """Normalized thread messages (history.Message) as Claude records.

        Used when the rollout cannot be read record by record (paginated threads).
        Tool history arrives as text already; user turns still lose Codex preambles.
        """
        for m in messages:
            self.item_id = m.source_id
            if m.role == 'user':
                human, attachments = split_user_message(m.text)
                if attachments:
                    human = (human + '\n\n' if human else '') + '\n'.join('[附件] ' + a for a in attachments)
                if human != m.text:
                    self.stats['preamble_dropped'] += 1
                if human:
                    self.stats['user'] += 1
                    self.emit_user(human, m.at)
            elif m.kind == 'tool_history' and m.item is not None:
                call = tool_item_call(m.item)
                if call:
                    name, args, output, result = call
                    self.emit_tool(name, args, output, m.at, result=result, call_item=m.source_id,
                                   output_item=m.source_id)
                    continue
                text, output = tool_item_parts(m.item)
                if text:
                    self.stats['tool_call'] += 1
                    self.emit_assistant(text, m.at)
                if output:
                    self.stats['tool_output'] += 1
                    self.emit_user(output, m.at, meta=True)
            elif m.text.strip():
                self.stats['assistant' if m.kind == 'message' else 'tool_call'] += 1
                self.emit_assistant(m.text, m.at)
        return self.out

    def run(self, recs):
        for r in recs:
            if r.get('type') != 'response_item':
                continue
            p = r.get('payload') or {}
            t, ts = p.get('type'), r.get('timestamp', '')
            self.item_id = source_item_id(p)
            if t not in ('function_call_output', 'custom_tool_call_output'):
                # Anything but the awaited result ends the call: it stays text.
                self.flush_call()
            if t == 'message':
                role = p.get('role')
                body = text_of(p.get('content')).strip()
                if not body or body == '<EXTERNAL SESSION IMPORTED>':
                    continue
                if role == 'user':
                    human, attachments = split_user_message(body)
                    if attachments:
                        human = (human + '\n\n' if human else '') + '\n'.join('[附件] ' + a for a in attachments)
                    if human:
                        self.stats['user'] += 1
                        self.emit_user(human, ts)
                    if human != body:
                        self.stats['preamble_dropped'] += 1
                elif role == 'assistant':
                    self.stats['assistant'] += 1
                    self.emit_assistant(body, ts)
                else:
                    self.stats['preamble_dropped'] += 1  # developer/system injections
            elif t == 'reasoning':
                # Encrypted reasoning cannot become a signed Claude thinking block.
                summary = ' '.join(s.get('text', '') for s in (p.get('summary') or [])
                                   if isinstance(s, dict)).strip()
                if summary:
                    self.stats['reasoning_kept'] += 1
                    self.emit_assistant(f'_(codex reasoning)_ {summary}', ts)
                else:
                    self.stats['reasoning_dropped'] += 1
            elif t in ('function_call', 'custom_tool_call'):
                name = p.get('name', 'tool')
                name = f'{p["namespace"]}__{name}' if p.get('namespace') else name
                if t == 'function_call':
                    try:
                        args = json.loads(p.get('arguments') or '{}')
                    except ValueError:
                        args = {'arguments': p.get('arguments', '')}
                else:
                    key = 'patch' if 'patch' in str(p.get('name', '')).lower() else 'command'
                    args = {key: p.get('input', '')}
                body = args.get('command') if isinstance(args, dict) and args.get('command') else json.dumps(args, indent=2, ensure_ascii=False)
                if isinstance(body, list):
                    body = ' '.join(map(str, body))
                call_name, call_input = claude_call(name, args)
                self.pending = {'id': p.get('call_id', ''), 'name': call_name, 'input': call_input,
                                'text': f'**[codex tool call: `{name}`]**\n\n```\n{body}\n```',
                                'ts': ts, 'item': self.item_id}
            elif t in ('function_call_output', 'custom_tool_call_output'):
                body = unwrap_exec(text_of(p.get('output')))
                call = self.pending
                if call and (not call['id'] or call['id'] == p.get('call_id')):
                    self.pending = None
                    self.emit_tool(call['name'], call['input'], body, ts, call_ts=call['ts'],
                                   result=tool_use_result(call['name'], body),
                                   call_item=call['item'], output_item=self.item_id)
                else:
                    self.flush_call()
                    self.stats['tool_output'] += 1
                    self.emit_user(f'**[codex tool output]**\n\n```\n{body}\n```', ts, meta=True)
        self.flush_call()
        return self.out


def validate(recs, root=None):
    """Parent chain is unbroken from `root`, ids unique, tool calls answered."""
    errs, seen, prev, open_uses = [], set(), root, set()
    for i, r in enumerate(recs):
        if r.get('uuid') in seen:
            errs.append(f'line {i}: duplicate uuid')
        seen.add(r.get('uuid'))
        if r.get('parentUuid') != prev:
            errs.append(f'line {i}: parentUuid chain broken')
        if (r.get('message') or {}).get('role') != r.get('type'):
            errs.append(f'line {i}: role mismatch')
        content = (r.get('message') or {}).get('content')
        blocks = content if isinstance(content, list) else []
        uses = {b.get('id') for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_use'}
        results = {b.get('tool_use_id') for b in blocks if isinstance(b, dict) and b.get('type') == 'tool_result'}
        if results != open_uses:
            # Claude Code only resumes history whose tool_use is answered by the
            # very next record; a missing or stray result would break it there.
            errs.append(f'line {i}: tool_result does not answer the previous tool_use')
        open_uses = uses
        prev = r.get('uuid')
    if open_uses:
        errs.append('last record has an unanswered tool_use')
    return errs


def last_prompt(out, session_id):
    """Claude Code records the conversation's leaf here; point it past the new turns."""
    said = [r['message']['content'] for r in out if r['type'] == 'user'
            and not r.get('isMeta') and isinstance(r['message']['content'], str)]
    return {'type': 'last-prompt', 'lastPrompt': (said or [''])[-1][:200],
            'leafUuid': out[-1]['uuid'], 'sessionId': session_id}


def transcript_leaf(records):
    """Last record on the Claude transcript's main chain, in file order."""
    leaf = None
    for r in records:
        if r.get('type') in CHAIN_TYPES and r.get('uuid') and not r.get('isSidechain'):
            leaf = r['uuid']
    return leaf


def rollout_path(thread, codex_home):
    """The thread's own rollout file, when its full history lives in it."""
    path = thread.get('path')
    if not isinstance(path, str) or thread.get('historyMode') == 'paginated':
        return None
    path = Path(path).resolve()
    if not path.is_relative_to(Path(codex_home).resolve()) or path.suffix != '.jsonl' or not path.is_file():
        return None
    return path


def new_transcript(recs, *, session_id, cwd, version, branch, title, seed, provenance):
    """A complete Claude transcript for a fresh session; (records, stats)."""
    conv = Converter(session_id=session_id, cwd=cwd, version=version, branch=branch,
                     seed=seed, provenance=provenance)
    out = conv.run(recs)
    if not any(r['type'] == 'user' and not r.get('isMeta') for r in out):
        raise BridgeError('没有可转换的用户对话。')
    errs = validate(out)
    if errs:
        raise BridgeError('生成的 Claude 记录父链损坏：' + '; '.join(errs[:3]))
    return out + [last_prompt(out, session_id),
                  {'type': 'custom-title', 'sessionId': session_id,
                   'customTitle': title or 'Codex imported history'}], conv.stats
