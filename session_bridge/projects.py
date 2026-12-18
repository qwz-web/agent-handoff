"""Persistent project identity and explicit directory history; no native writes."""
from pathlib import Path
import uuid

from .history import BridgeError


def absolute_path(value):
    if not isinstance(value, str) or not value.strip() or '\0' in value or len(value) > 4096:
        raise BridgeError('目录必须是非空的绝对路径。')
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BridgeError('目录必须使用绝对路径。')
    return str(path.resolve())


class ProjectRegistry:
    def __init__(self, database):
        self.database = database
        with self.database() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS project_catalog (
                    id TEXT PRIMARY KEY, current_path TEXT NOT NULL, name TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_locations (
                    path TEXT PRIMARY KEY, project_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_identities (
                    native_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, path TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_sidebar_hidden (
                    project_id TEXT PRIMARY KEY
                );
            ''')

    def _ensure(self, db, path, name=None):
        row = db.execute('SELECT project_id FROM project_locations WHERE path=?', (path,)).fetchone()
        if row:
            return row[0]
        pid = str(uuid.uuid4())
        db.execute('INSERT INTO project_catalog VALUES (?,?,?)', (pid, path, name or Path(path).name))
        db.execute('INSERT INTO project_locations VALUES (?,?)', (path, pid))
        return pid

    def _merge(self, db, keep, other):
        if keep == other:
            return
        db.execute('UPDATE project_locations SET project_id=? WHERE project_id=?', (keep, other))
        db.execute('UPDATE project_identities SET project_id=? WHERE project_id=?', (keep, other))
        db.execute('INSERT OR IGNORE INTO project_sidebar_hidden SELECT ? FROM project_sidebar_hidden WHERE project_id=?',
                   (keep, other))
        db.execute('DELETE FROM project_sidebar_hidden WHERE project_id=?', (other,))
        db.execute('DELETE FROM project_catalog WHERE id=?', (other,))

    def observe(self, choices, native_projects=()):
        with self.database() as db:
            # Serialize catalog/link changes before reading the path index.
            db.execute('BEGIN IMMEDIATE')
            for choice in choices:
                path = absolute_path(choice['path'])
                pid = self._ensure(db, path, choice['name'])
                db.execute('UPDATE project_catalog SET name=? WHERE id=? AND current_path=?', (choice['name'], pid, path))
            roots_by_id = {}
            for project in native_projects:
                roots_by_id.setdefault('codex:' + project['id'], set()).update(project['paths'])
            for identity, roots in roots_by_id.items():
                roots = {absolute_path(p) for p in roots}
                available = [p for p in roots if Path(p).is_dir()]
                # Multiple active roots can be independent writable projects.
                if len(available) != 1:
                    continue
                path = available[0]
                previous = db.execute('SELECT project_id,path FROM project_identities WHERE native_id=?', (identity,)).fetchone()
                pid = self._ensure(db, path)
                if previous:
                    record = db.execute('SELECT current_path FROM project_catalog WHERE id=?', (previous[0],)).fetchone()
                    if record and record[0] != path and not Path(record[0]).is_dir():
                        if previous[1] == path:
                            # A stale native configuration must not undo a
                            # location the user explicitly selected in this app.
                            continue
                        name = db.execute('SELECT name FROM project_catalog WHERE id=?', (pid,)).fetchone()[0]
                        self._merge(db, previous[0], pid)
                        pid = previous[0]
                        db.execute('UPDATE project_catalog SET current_path=?,name=? WHERE id=?', (path, name, pid))
                    elif record and record[0] != path:
                        db.execute('UPDATE project_identities SET path=? WHERE native_id=?', (path, identity))
                        continue
                db.execute('INSERT OR REPLACE INTO project_identities VALUES (?,?,?)', (identity, pid, path))

    def context(self, path):
        path = absolute_path(path)
        with self.database() as db:
            row = db.execute('SELECT p.id,p.current_path,p.name,h.project_id FROM project_catalog p '
                             'JOIN project_locations l ON l.project_id=p.id '
                             'LEFT JOIN project_sidebar_hidden h ON h.project_id=p.id WHERE l.path=?', (path,)).fetchone()
            if not row:
                return None
            locations = [r[0] for r in db.execute('SELECT path FROM project_locations WHERE project_id=? ORDER BY path', (row[0],))]
        return {'id': row[0], 'current_path': row[1], 'name': row[2],
                'previous_paths': [p for p in locations if p != row[1]], 'available': Path(row[1]).is_dir(),
                'sidebar_hidden': row[3] is not None}

    def set_sidebar_hidden(self, project_id, hidden):
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM project_catalog WHERE id=?', (project_id,)).fetchone():
                return False
            if hidden:
                db.execute('INSERT OR IGNORE INTO project_sidebar_hidden VALUES (?)', (project_id,))
            else:
                db.execute('DELETE FROM project_sidebar_hidden WHERE project_id=?', (project_id,))
        return True

    def entries(self):
        with self.database() as db:
            paths = [r[0] for r in db.execute('SELECT current_path FROM project_catalog ORDER BY name,current_path')]
        return [self.context(path) for path in paths]

    def link(self, current_path, previous_path):
        current, previous = absolute_path(current_path), absolute_path(previous_path)
        if not Path(current).is_dir():
            raise BridgeError('当前项目目录不存在。')
        if Path(previous).is_file():
            raise BridgeError('旧项目路径不能是普通文件。')
        if current == previous or Path(current).is_relative_to(previous) or Path(previous).is_relative_to(current):
            raise BridgeError('新旧目录必须是不同且互不包含的项目目录；工作副本无需关联为迁移目录。')
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            current_id = self._ensure(db, current)
            name = db.execute('SELECT name FROM project_catalog WHERE id=?', (current_id,)).fetchone()[0]
            old = db.execute('SELECT project_id FROM project_locations WHERE path=?', (previous,)).fetchone()
            if old:
                old_current = db.execute('SELECT current_path FROM project_catalog WHERE id=?', old).fetchone()[0]
                if old[0] != current_id and old_current != previous:
                    raise BridgeError('该旧目录已关联到其他项目，请先解除原关联。')
                # Keep the established identity when moving an old project.
                self._merge(db, old[0], current_id)
                current_id = old[0]
            db.execute('INSERT OR REPLACE INTO project_locations VALUES (?,?)', (previous, current_id))
            db.execute('UPDATE project_catalog SET current_path=?,name=? WHERE id=?', (current, name, current_id))
        return self.context(current)

    def unlink(self, current_path, previous_path):
        current, previous = absolute_path(current_path), absolute_path(previous_path)
        with self.database() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT p.id,p.current_path FROM project_catalog p JOIN project_locations l '
                             'ON l.project_id=p.id WHERE l.path=?', (current,)).fetchone()
            if not row or previous == row[1]:
                raise BridgeError('只能解除历史目录关联。')
            db.execute('DELETE FROM project_locations WHERE path=? AND project_id=?', (previous, row[0]))
            db.execute('DELETE FROM project_identities WHERE path=? AND project_id=?', (previous, row[0]))
        return self.context(current)
