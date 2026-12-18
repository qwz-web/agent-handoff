"""Session metadata discovery. Project filters do not define chat existence."""
from collections import Counter
import json
import os
from pathlib import Path

from .history import BridgeError
from .rpc import AppServer


def codex_summary(thread, current_id=None):
    return {'source': 'codex', 'session_id': thread['id'],
            'title': thread.get('name') or thread.get('preview') or thread['id'],
            'path': thread.get('path'), 'cwd': thread.get('cwd'),
            'history_mode': thread.get('historyMode', 'legacy'), 'project_id': thread.get('projectId'),
            'updated_at': thread.get('updatedAt') or thread.get('createdAt') or 0,
            'is_current': thread['id'] == current_id}


def codex_desktop_catalog(codex_home):
    """Read project metadata only; never rewrite native chat cwd or app state.

    Desktop versions can keep moved-chat membership in their local sidebar
    state even after migrating project definitions to the official runtime.
    Only consult the configured local Codex home, never another data directory.
    """
    projects, assignments, errors = [], {}, []
    home = Path(codex_home).expanduser().resolve()
    try:
        state = json.loads((home / '.codex-global-state.json').read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            raise ValueError('project state must be an object')
        local = state.get('local-projects', {})
        if isinstance(local, dict):
            for pid, value in local.items():
                if isinstance(value, dict) and isinstance(value.get('rootPaths'), list):
                    projects.append({'id': pid, 'name': value.get('name'),
                                     'roots': [{'path': root} for root in value['rootPaths'] if isinstance(root, str)]})
        memberships = state.get('thread-project-assignments', {})
        hosts = state.get('thread-project-membership-host-ids', {})
        if isinstance(memberships, dict) and isinstance(hosts, dict):
            for tid, value in memberships.items():
                if (isinstance(value, dict) and value.get('projectKind') == 'local'
                        and isinstance(value.get('projectId'), str)
                        and hosts.get(tid) in (None, 'local', 'local:' + str(home))):
                    assignments[tid] = value['projectId']
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        errors.append({'source': 'codex-projects', 'error': '无法读取 Desktop 项目归属，将按原始目录查找：' + str(exc)})
    return projects, assignments, errors


def codex_catalog(rpc, codex_home):
    projects, assignments, errors = codex_desktop_catalog(codex_home)
    try:
        native = list(rpc.pages('project/list', {'limit': 100}))
        projects = [p for p in native if isinstance(p, dict) and isinstance(p.get('roots'), list)] + projects
    except BridgeError:
        # Older runtimes do not expose project/list. Directory filtering and
        # the optional Desktop membership remain usable on those versions.
        pass
    return projects, assignments, errors


def project_roots(project):
    for root in project.get('roots', []):
        value = root.get('path') if isinstance(root, dict) else None
        if isinstance(value, str) and Path(value).is_absolute():
            yield str(Path(value).resolve())


def project_choices(projects):
    choices = {}
    for project in projects:
        for path in project_roots(project):
            name = project.get('name') or Path(path).name
            # A folder can also be an extra writable root of another project.
            # Prefer its own named project over that incidental association.
            if path not in choices or (name == Path(path).name and choices[path]['name'] != name):
                choices[path] = {'path': path, 'name': name, 'available': Path(path).is_dir()}
    return sorted(choices.values(), key=lambda p: (p['name'], p['path']))


def codex_matches(thread, project, project_ids, assignments, project_paths=None):
    if not project:
        return False
    # Explicit sidebar membership takes precedence over the original cwd.
    if thread['id'] in assignments:
        return assignments[thread['id']] in project_ids
    if thread.get('projectId'):
        return thread['projectId'] in project_ids
    return bool(thread.get('cwd') and str(Path(thread['cwd']).resolve()) in (project_paths or {str(project)}))


def claude_desktop_catalog(claude_home):
    sessions, errors, _ = _desktop_cards(claude_home)
    return sessions, errors


def _desktop_cards(claude_home):
    """Read Code card metadata for each installed Desktop's current account.

    Key by both CLI session ID and native cwd so stale cards cannot reassign a
    different transcript. Custom homes only look alongside their own home.
    """
    parent = Path(claude_home).expanduser().resolve().parent / 'Library/Application Support'
    sessions, errors = {}, []
    cards_by_id = {}
    available = False
    for name in ('Claude', 'Claude-3p'):
        support = parent / name
        config_path = support / 'config.json'
        if not config_path.is_file():
            continue
        try:
            config = json.loads(config_path.read_text(encoding='utf-8'))
            account = config.get('lastKnownAccountUuid')
            if not isinstance(account, str) or not account or account in ('.', '..') or Path(account).name != account:
                continue
            cards = support / 'claude-code-sessions' / account
            available = available or cards.is_dir()
            for path in cards.glob('*/local_*.json'):
                try:
                    card = json.loads(path.read_text(encoding='utf-8'))
                    sid, cwd, origin = card.get('cliSessionId'), card.get('cwd'), card.get('originCwd')
                    if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not Path(cwd).is_absolute():
                        continue
                    key = (sid, str(Path(cwd).resolve()))
                    prior = card.get('priorCliSessionIds')
                    prior = {s for s in prior if isinstance(s, str) and s} if isinstance(prior, list) else set()
                    # Desktop's own card ID survives retries, unlike cliSessionId.
                    # Resolve forks only inside the same account/workspace and cwd.
                    parent_id = card.get('forkedFromSessionId')
                    local_id = card.get('sessionId') or path.stem
                    parent_key = (path.parent, key[1], parent_id) if isinstance(parent_id, str) else None
                    if isinstance(local_id, str):
                        cards_by_id[path.parent, key[1], local_id] = (sid, prior, parent_key)
                    updated = path.stat().st_mtime_ns
                    if key in sessions and sessions[key]['updated'] >= updated:
                        continue
                    sessions[key] = {
                        'prior_ids': prior, 'parent_key': parent_key,
                        'is_fork': bool(parent_key),
                        'project_root': str(Path(origin).resolve()) if isinstance(origin, str) and Path(origin).is_absolute() else None,
                        'title': card.get('title') if isinstance(card.get('title'), str) else None,
                        'is_worktree': bool(card.get('worktreePath')),
                        'archived': card.get('isArchived') is True, 'updated': updated}
                except (OSError, ValueError, AttributeError) as exc:
                    errors.append({'source': 'claude-projects', 'error': '无法读取 Claude Desktop 会话元数据：' + str(exc)})
        except (OSError, ValueError, AttributeError) as exc:
            errors.append({'source': 'claude-projects', 'error': '无法读取 Claude Desktop 当前账户：' + str(exc)})
    for metadata in sessions.values():
        parent_key = metadata.pop('parent_key')
        ancestors, seen = set(), set()
        while parent_key in cards_by_id and parent_key not in seen:
            seen.add(parent_key)
            sid, prior, parent_key = cards_by_id[parent_key]
            ancestors.update(prior)
            ancestors.add(sid)
        metadata['ancestors'] = ancestors if parent_key not in seen else set()
    return sessions, errors, available


def claude_worktree_project(cwd):
    """Recognize Claude's project/.claude/worktrees/<name> convention only.

    Ordinary nested directories and neighbouring projects are not grouped.
    Historical worktrees may have been removed, so no live Git repo is needed.
    """
    path = Path(cwd).resolve()
    for root in (path, *path.parents):
        if root.parent.name == 'worktrees' and root.parent.parent.name == '.claude':
            return root.parent.parent.parent
    return path


def claude_summary(path, desktop=None):
    """Discovery tolerates a partial tail; actual conversion remains strict.

    Read only native metadata and a title/first-user preview. Do not require an
    idle turn or parse the entire tool history just to display a conversation.
    """
    cwd, session_id, title, preview = None, None, None, None
    file_id = path.stem
    owns_records = False
    with path.open(encoding='utf-8') as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get('isSidechain'):
                continue
            cwd = cwd or record.get('cwd')
            session_id = session_id or record.get('sessionId')
            if record.get('sessionId') == file_id:
                owns_records = True
            title = record.get('customTitle') or record.get('aiTitle') or title
            if preview is None and record.get('type') == 'user' and not record.get('isMeta'):
                content = (record.get('message') or {}).get('content')
                if isinstance(content, str):
                    preview = content[:120]
                elif isinstance(content, list):
                    preview = next((b.get('text', '')[:120] for b in content
                                    if isinstance(b, dict) and b.get('type') == 'text'), None)
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not isinstance(session_id, str):
        raise BridgeError('无法从 Claude 文件读取会话 ID 和项目目录。')
    cwd = str(Path(cwd).resolve())
    # A fork copies its parent's history before writing its own messages.
    # Never let this copy displace the parent's actual transcript.
    if owns_records and (file_id, cwd) in (desktop or {}):
        session_id = file_id
    metadata = (desktop or {}).get((session_id, cwd), {})
    # A fork made inside a worktree can record that worktree as originCwd.
    # It still belongs to the main project alongside the original card.
    project_root = str(claude_worktree_project(metadata.get('project_root') or cwd))
    return {'source': 'claude', 'session_id': session_id,
            'title': metadata.get('title') or title or preview or session_id, 'path': str(path),
            'cwd': cwd, 'project_root': project_root, 'is_fork': metadata.get('is_fork', False),
            'is_worktree': metadata.get('is_worktree', False) or project_root != cwd,
            'archived': metadata.get('archived', False), 'updated_at': path.stat().st_mtime,
            'is_current': False}


def discover(*, project, claude_home, codex_home, binary='codex', vendor='both',
             env=None, scope='project', limit=None, project_paths=None, allow_missing_project=False,
             desktop_only=False):
    if scope not in ('project', 'recent') or vendor not in ('both', 'codex', 'claude'):
        raise BridgeError('scope 必须是 project 或 recent；vendor 必须是 both、codex 或 claude。')
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 200):
        raise BridgeError('limit 必须在 1..200 之间。')
    # Project mode must return the whole list, including projects with >80
    # conversations. Recent mode remains intentionally bounded.
    limit = limit if limit is not None else (80 if scope == 'recent' else None)
    if scope == 'project' and not project:
        raise BridgeError('按项目查找需要指定项目目录。')
    project = Path(project).expanduser().resolve() if project else None
    if project and not project.is_dir() and not allow_missing_project:
        raise BridgeError(f'项目目录不存在：{project}')
    project_paths = {str(Path(p).expanduser().resolve()) for p in (project_paths or [])}
    if project:
        project_paths.add(str(project))
    environment = os.environ if env is None else env
    current_id = environment.get('CODEX_THREAD_ID') or environment.get('CODEX_SESSION_ID')
    result = {'project': str(project) if project else None, 'scope': scope,
              'sessions': [], 'related_sessions': [], 'errors': [], 'current_session': None,
              'project_choices': []}
    if vendor in ('both', 'claude'):
        root = Path(claude_home).expanduser() / 'projects'
        desktop, errors, available = _desktop_cards(claude_home)
        result['errors'].extend(errors)
        # A prior CLI ID may itself still be the current ID on another card.
        prior = Counter((old, cwd) for (_, cwd), card in desktop.items() for old in card['prior_ids'])
        retired = prior.keys() - desktop.keys()
        use_cards = desktop_only and available
        visible_ids = {sid for (sid, _), card in desktop.items() if not card['archived']}
        result['claude_desktop_only'] = use_cards
        # Worktree transcripts use separate encoded folders even when the main
        # project's canonical folder already exists. Always inspect metadata.
        paths = list(root.glob('*/*.jsonl'))
        candidates = []
        for path in paths:
            if use_cards and path.stem not in visible_ids:
                continue
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError as exc:
                result['errors'].append({'source': 'claude', 'path': str(path), 'error': str(exc)})
        count = 0
        roots = set()
        for _, path in sorted(candidates, reverse=True):
            if limit is not None and count >= limit:
                break
            try:
                item = claude_summary(path, desktop)
                key = (path.stem, item['cwd'])
                if item['archived'] or key in retired or (use_cards and key not in desktop):
                    continue
                if key in desktop and item['session_id'] != path.stem:
                    # No record yet belongs to the newly created fork.
                    continue
                if key in desktop:
                    aliases = [old for old in desktop[key]['prior_ids']
                               if (old, key[1]) in retired and prior[old, key[1]] == 1]
                    if aliases:
                        item['prior_session_ids'] = sorted(aliases)
                roots.add(item['project_root'])
                matches = bool(project and project_paths.intersection((item['cwd'], item['project_root'])))
                item['matches_project'] = matches
                if scope == 'project' and not matches:
                    continue
                result['sessions'].append(item)
                count += 1
            except (BridgeError, OSError, ValueError) as exc:
                result['errors'].append({'source': 'claude', 'path': str(path), 'error': str(exc)})
        result['project_choices'] = [{'path': path, 'name': Path(path).name, 'available': Path(path).is_dir()}
                                     for path in sorted(roots)]
    if vendor in ('both', 'codex'):
        try:
            with AppServer(binary, codex_home, env=env) as rpc:
                projects, assignments, errors = codex_catalog(rpc, codex_home)
                result['errors'].extend(errors)
                choices = {p['path']: p for p in result['project_choices']}
                choices.update({p['path']: p for p in project_choices(projects)})
                result['project_choices'] = sorted(choices.values(), key=lambda p: (p['name'], p['path']))
                result['native_projects'] = [{'id': p['id'], 'paths': list(project_roots(p))}
                                             for p in projects if p.get('id')]
                project_ids = {p['id'] for p in projects if p.get('id') and project_paths.intersection(project_roots(p))}
                params = {'limit': min(limit or 100, 100), 'sortKey': 'updated_at',
                          'useStateDbOnly': True, 'modelProviders': [], 'archived': False}
                def summary(thread, matches):
                    item = codex_summary(thread, current_id)
                    pid = assignments.get(thread['id']) or thread.get('projectId')
                    roots = [path for p in projects if p.get('id') == pid for path in project_roots(p)]
                    item['project_root'] = str(project) if matches else next((p for p in roots if Path(p).is_dir()), roots[0] if roots else item.get('cwd'))
                    item['matches_project'] = matches
                    return item
                seen, count = set(), 0
                # The runtime's cwd filter misses moved Desktop conversations.
                # Scan paginated metadata, matching membership before cwd.
                for thread in rpc.pages('thread/list', params):
                    if thread['id'] in seen:
                        continue
                    seen.add(thread['id'])
                    matches = codex_matches(thread, project, project_ids, assignments, project_paths)
                    if scope == 'project' and not matches:
                        continue
                    item = summary(thread, matches)
                    result['sessions'].append(item)
                    count += 1
                    if limit is not None and count >= limit:
                        break
                found = next((s for s in result['sessions'] if s['source'] == 'codex' and s['is_current']), None)
                if found:
                    result['current_session'] = found
                elif current_id:
                    try:
                        thread = rpc.call('thread/read', {'threadId': current_id, 'includeTurns': False})['thread']
                        current = summary(thread, codex_matches(thread, project, project_ids, assignments, project_paths))
                        result['current_session'] = current
                        if scope == 'recent' or current['matches_project']:
                            result['sessions'].append(current)
                        else:
                            result['related_sessions'].append(current)
                    except BridgeError:
                        # The startup context may refer to another configured
                        # home / an ephemeral chat. Do not invent a source row.
                        pass
        except (BridgeError, OSError, ValueError, KeyError) as exc:
            result['errors'].append({'source': 'codex', 'error': str(exc)})
    result['sessions'].sort(key=lambda item: (not item.get('is_current', False), -item.get('updated_at', 0)))
    seen, unique = set(), []
    for item in result['sessions']:
        key = (item['source'], item['session_id'])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    result['sessions'] = unique
    for item in result['sessions'] + result['related_sessions']:
        item.setdefault('matches_project', bool(project and item.get('cwd') and Path(item['cwd']).resolve() == project))
        item['original_directory_differs'] = bool(item['matches_project'] and item.get('cwd') and Path(item['cwd']).resolve() != project)
        item['original_directory_exists'] = bool(item.get('cwd') and Path(item['cwd']).is_dir())
    # Native cwd is required to read/resume a chat, but moved chats and Claude
    # worktrees can use directories that are not independent sidebar projects.
    result['projects'] = sorted({p['path'] for p in result['project_choices']})
    return result
