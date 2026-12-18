"""Confirm deletion from native storage, never from a filtered session list."""
import json
import os
from pathlib import Path

from . import service
from .history import BridgeError
from .rpc import AppServer, ThreadMissing
from .sync_native import claude_cards, project_cards


def absent(path):
    try:
        path.stat()
        return False
    except FileNotFoundError:
        return True


def claude_deleted(config, binding, endpoint):
    path = Path(endpoint['path'])
    sid = endpoint['session_id']
    projects = config.claude_home / 'projects'
    if path.parent.parent != projects or path.name != sid + '.jsonl':
        return False
    missing = absent(path)
    desktop = binding.get('desktop') or {}
    cards = [Path(key[8:]) for key in endpoint.get('baseline_title_sources', {}) if key.startswith('desktop:')]
    if desktop.get('card_path') and desktop.get('session_id') == sid:
        cards.append(Path(desktop['card_path']))
    if not cards and desktop.get('status') == 'opening' and desktop.get('session_id') == sid:
        # Registration is asynchronous. Remember the card after Desktop has
        # actually created it, so a later removal can be distinguished from
        # an import that never completed, including across bridge restarts.
        observation = config.state_dir / 'desktop-registration' / (binding['id'] + '-' + sid + '.card.json')
        if observation.is_file():
            cards.append(Path(json.loads(observation.read_bytes())['path']))
        elif not missing:
            found = claude_cards(config, endpoint, binding['project'])
            if len(found) == 1:
                service.create_once(observation, service.json_bytes({'path': str(found[0][0])}))
    if not missing and (not cards or any(not absent(card) for card in cards)):
        return False
    return confirm_claude_deletion(config, binding['project'], endpoint, cards)


def confirm_claude_deletion(config, project, endpoint, cards=()):
    """Also used when a new binding encounters an earlier conversion receipt."""
    path = Path(endpoint['path'])
    sid = endpoint['session_id']
    projects = config.claude_home / 'projects'
    # A missing project tree or an inaccessible parent is not evidence of a
    # removed chat. On a project move the same id may live in another folder.
    if not path.parent.is_dir() or not os.access(path.parent, os.R_OK | os.X_OK):
        return False
    current = project_cards(config, project)
    if any(sid in (card.get('priorCliSessionIds') or []) for _, card in current):
        return False
    if absent(path):
        if any(card.get('cliSessionId') == sid and card.get('isArchived') for _, card in current):
            return False
        return not any(projects.glob('*/' + path.name)) and not any(path.parent.glob(path.name + '.*'))
    # Desktop can remove only its card and leave the CLI transcript on disk.
    # Require a previously observed card in the same current account.
    if any(card.get('cliSessionId') == sid for _, card in current):
        return False
    for card in cards:
        account = card.parent.parent
        if not card.parent.is_dir() or not os.access(card.parent, os.R_OK | os.X_OK):
            continue
        support = account.parent.parent
        if (account.parent.name == 'claude-code-sessions'
                and support.parent == config.claude_home.parent / 'Library/Application Support'
                and json.loads((support / 'config.json').read_bytes()).get('lastKnownAccountUuid') == account.name):
            return True
    return False


def codex_deleted(config, endpoint, paths):
    home = config.codex_home
    sid = endpoint['session_id']
    sessions = home / 'sessions'
    known = paths.get(sid)
    if known and not absent(known):
        return False
    if (not sessions.is_dir() or not os.access(sessions, os.R_OK | os.X_OK)
            or not any(home.glob('state_*.sqlite'))):
        return False
    try:
        with AppServer(config.codex_bin, home, timeout=5, env=config.env) as rpc:
            thread = rpc.call('thread/read', {'threadId': sid, 'includeTurns': False})['thread']
            if thread.get('id') == sid and thread.get('path'):
                path = Path(thread['path'])
                paths[sid] = path
                if path.is_relative_to(sessions) and absent(path):
                    # Metadata alone can outlive a locally removed rollout.
                    # Only a specific missing-thread reply counts as confirmation.
                    rpc.call('thread/read', {'threadId': sid, 'includeTurns': True})
        return False
    except ThreadMissing:
        # thread/read can also say "not loaded" for an archived chat or an
        # unavailable index. Require absence of both local storage locations.
        return not any(next(folder.rglob('*-' + sid + '.jsonl*'), None)
                       for folder in (sessions, home / 'archived_sessions'))


def deleted_endpoint(config, binding, paths):
    endpoints = binding['endpoints']
    for vendor, endpoint in endpoints.items():
        try:
            if vendor == 'claude' and claude_deleted(config, binding, endpoint):
                return vendor
            if vendor == 'codex' and codex_deleted(config, endpoint, paths):
                return vendor
        except (OSError, BridgeError, ValueError, TypeError, KeyError):
            # Malformed metadata, app-server failures and permission errors
            # cannot tell us whether a conversation was deleted.
            continue
