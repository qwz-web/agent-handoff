"""Keep Claude blocks typed until the official import or bound-thread append."""
from dataclasses import replace
from itertools import groupby
import json

from .history import ClaudeContent


def _result(block):
    return isinstance(block, dict) and block.get('type') == 'tool_result'


def split_results(role, content):
    """The official importer assigns an entire mixed user row to the human."""
    if role == 'user' and isinstance(content, list):
        return [list(group) for _, group in groupby(content, _result)]
    return [content]


def import_parts(message):
    """Rebuild a filtered transcript from original blocks, never from quoted JSON."""
    content = message.item.blocks if isinstance(message.item, ClaudeContent) else message.text
    return split_results(message.role, content)


def _bounded(text, limit):
    return text if len(text) <= limit else text[:limit - 3] + '...'


def _note(block):
    # Same inert note format as external-agent-migration/records_common.rs.
    # Only needed when the official ledger cannot append to the bound thread.
    if _result(block):
        tag = 'external_agent_tool_result'
        label = ': error' if block.get('is_error') else ''
        output = block.get('content')
        if isinstance(output, list):
            output = '\n'.join(b['text'] for b in output if isinstance(b, dict)
                               and isinstance(b.get('text'), str) and b['text'])
        body = [_bounded(output, 4000)] if isinstance(output, str) and output else []
    else:
        tag = 'external_agent_tool_call'
        label = ': ' + str(block.get('name') or 'unknown')
        args = block.get('input')
        body = []
        if isinstance(args, dict):
            for key, value in [('description', args.get('description')), ('command', args.get('command')),
                               ('file', args.get('file_path', args.get('file')))]:
                if isinstance(value, str):
                    body.append(f'{key}: {value}')
        if not body and 'input' in block:
            body.append('input: ' + _bounded(json.dumps(args, ensure_ascii=False, separators=(',', ':')), 2000))
    return '\n'.join([f'[{tag}{label}]', *body, f'[/{tag}]'])


def append_messages(messages):
    """Project only the new suffix. Keep comparison hashes on the original source."""
    for message in messages:
        if not isinstance(message.item, ClaudeContent):
            yield message
            continue
        for blocks in import_parts(message):
            role = 'assistant' if _result(blocks[0]) else message.role
            parts = []
            for block in blocks:
                if not isinstance(block, dict):
                    text = str(block)
                elif block.get('type') in ('tool_use', 'tool_result'):
                    text = _note(block)
                elif block.get('type') == 'text':
                    text = block.get('text', '')
                else:
                    text = f"[external unsupported block: {block.get('type', 'unknown')}]"
                if text.strip():
                    parts.append(text)
            if parts:
                yield replace(message, role=role, text='\n\n'.join(parts), item=None)
