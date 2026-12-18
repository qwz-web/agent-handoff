"""Remove the retired context-injection hooks this App once installed."""
import json
from pathlib import Path
import shlex

from . import service
from .history import BridgeError


def ours(handler):
    """Only `<python> .../bridge_server.py hook --vendor ...`, nothing a user wrote."""
    try:
        argv = shlex.split(handler.get('command', ''))
    except (AttributeError, ValueError):
        return False
    return (len(argv) >= 4 and Path(argv[1]).name == 'bridge_server.py'
            and argv[2] == 'hook' and argv[3] == '--vendor')


def remove(codex_home, claude_home, backup_dir, *, apply=False):
    results = {}
    for vendor, path in [('codex', Path(codex_home) / 'hooks.json'), ('claude', Path(claude_home) / 'settings.json')]:
        if not path.is_file():
            results[vendor] = {'path': str(path), 'removed': 0}
            continue
        before = path.read_bytes()
        value = json.loads(before)
        hooks = value.get('hooks') if isinstance(value, dict) else None
        if not isinstance(hooks, dict):
            results[vendor] = {'path': str(path), 'removed': 0}
            continue
        removed = 0
        for event in list(hooks):
            groups = hooks[event]
            if not isinstance(groups, list):
                continue
            kept_groups = []
            for group in groups:
                handlers = group.get('hooks') if isinstance(group, dict) else None
                if not isinstance(handlers, list):
                    kept_groups.append(group)
                    continue
                kept = [h for h in handlers if not (isinstance(h, dict) and ours(h))]
                removed += len(handlers) - len(kept)
                if kept:
                    kept_groups.append({**group, 'hooks': kept})
            if kept_groups:
                hooks[event] = kept_groups
            else:
                del hooks[event]
        if not hooks:
            del value['hooks']
        result = {'path': str(path), 'removed': removed}
        if removed and apply:
            if service.stable_bytes(path) != before:
                raise BridgeError(f'{path} 在清理期间被修改，请稍后重试。')
            backup = Path(backup_dir) / (vendor + '-' + service.digest(before) + '.json')
            service.create_once(backup, before)
            service._replace_json(path, value)
            result['backup'] = str(backup)
        results[vendor] = result
    return {'status': 'removed' if apply else 'preview', 'files': results}
