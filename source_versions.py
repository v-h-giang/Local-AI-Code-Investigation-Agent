"""Immutable, repository-scoped source snapshots for future knowledge indexing.

No model calls and no Git mutations. Historical source is kept as compressed,
content-addressed blobs; Git metadata is descriptive, not proof of correctness.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import zlib

from codebase import MAX_FILES, MAX_BYTES, Repo, EXCLUDE_DIRS
from language_registry import physical_lines, is_source_file


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(root: Path, *arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ['git', '-C', str(root), *arguments], capture_output=True,
            text=True, encoding='utf-8', errors='replace', timeout=10,
            check=False)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _git_state(root: Path) -> dict:
    git_root = _git(root, 'rev-parse', '--show-toplevel')
    if git_root is None:
        return {'kind': 'directory', 'git_root': None, 'branch': None,
                'commit': None, 'dirty': None}
    branch = _git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    commit = _git(root, 'rev-parse', 'HEAD')
    status = _git(root, 'status', '--porcelain', '--untracked-files=normal')
    return {'kind': 'git', 'git_root': git_root, 'branch': branch,
            'commit': commit, 'dirty': bool(status) if status is not None else None}


def _decode(raw: bytes) -> str:
    if b'\x00' in raw:
        raise ValueError('Binary source is not supported')
    for encoding in ('utf-8-sig', 'cp932', 'utf-16'):
        try:
            return raw.decode(encoding)
        except UnicodeError:
            pass
    return raw.decode('utf-8', errors='replace')


class SourceVersionStore:
    """Snapshot source *as observed*, including uncommitted worktree changes.

    The first snapshot is a stable investigation baseline; later captures do
    not replace it. The storage path is repository-scoped, not the global KB.
    """

    def __init__(self, repo: Repo, db_path: str | Path | None = None):
        self.repo = repo
        root_id = _sha(str(repo.root).encode('utf-8'))[:16]
        self.db_path = (Path(db_path).expanduser().resolve() if db_path else
                        Path.home() / '.local_code_agent' / 'source_versions' /
                        (root_id + '.sqlite'))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS repository_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS source_blobs (
                    sha256 TEXT PRIMARY KEY, data BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS source_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at TEXT NOT NULL, kind TEXT NOT NULL,
                    git_root TEXT, branch TEXT, git_commit TEXT,
                    dirty INTEGER, is_baseline INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS snapshot_files (
                    snapshot_id INTEGER NOT NULL REFERENCES source_snapshots(id),
                    path TEXT NOT NULL, sha256 TEXT NOT NULL REFERENCES source_blobs(sha256),
                    mtime_ns INTEGER NOT NULL,
                    PRIMARY KEY(snapshot_id,path));
                CREATE INDEX IF NOT EXISTS snapshot_files_sha ON snapshot_files(sha256);
                CREATE TABLE IF NOT EXISTS source_index_entries (
                    snapshot_id INTEGER NOT NULL,
                    path TEXT NOT NULL, entry_id TEXT NOT NULL,
                    kind TEXT NOT NULL, name TEXT NOT NULL,
                    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                    PRIMARY KEY(snapshot_id,path,entry_id),
                    FOREIGN KEY(snapshot_id,path) REFERENCES snapshot_files(snapshot_id,path));
                CREATE TABLE IF NOT EXISTS knowledge_nodes (
                    node_id TEXT PRIMARY KEY,
                    snapshot_id INTEGER NOT NULL,
                    path TEXT NOT NULL, parent_id TEXT REFERENCES knowledge_nodes(node_id),
                    level INTEGER NOT NULL, source_kind TEXT NOT NULL,
                    summary TEXT NOT NULL, verification_status TEXT NOT NULL,
                    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                    FOREIGN KEY(snapshot_id,path) REFERENCES snapshot_files(snapshot_id,path));
            ''')
            recorded = conn.execute(
                "SELECT value FROM repository_meta WHERE key='root'").fetchone()
            if recorded and recorded[0] != str(repo.root):
                raise ValueError('Version database belongs to another repository')
            conn.execute("INSERT OR IGNORE INTO repository_meta VALUES ('root',?)",
                         (str(repo.root),))
            conn.commit()

    def capture(self, *, include_large: bool = False,
                max_file_bytes: int = 32_000_000,
                max_total_bytes: int = 256_000_000) -> int:
        """Capture observed source bytes, preserving worktree changes.

        include_large is opt-in and separate from legacy Code Intelligence.
        Oversized files or inventories fail explicitly instead of silently
        claiming full coverage. No source is executed or modified.
        """
        state = _git_state(self.repo.root)
        files = []
        total_bytes = 0
        if include_large:
            if (type(max_file_bytes) is not int or type(max_total_bytes) is not int
                    or not 1_000_000 <= max_file_bytes <= 64_000_000
                    or max_total_bytes < max_file_bytes):
                raise ValueError("Invalid large-file byte limits")
            def fail_scan(exc):
                raise exc

            inventory = []
            for base, dirs, names in os.walk(self.repo.root,followlinks=False,onerror=fail_scan):
                dirs[:]=sorted(d for d in dirs
                               if d not in EXCLUDE_DIRS
                               and not (Path(base)/d).is_symlink())
                for name in sorted(names):
                    full=Path(base)/name
                    if full.is_symlink() or not is_source_file(full):
                        continue
                    if not full.resolve().is_relative_to(self.repo.root):
                        continue
                    inventory.append((full.relative_to(self.repo.root).as_posix(),full))
                    if len(inventory)>MAX_FILES:
                        raise ValueError("Large source snapshot exceeds MAX_FILES")
        else:
            inventory=[(sf.path,self.repo._safe(sf.path))
                       for sf in self.repo.files(limit=MAX_FILES + 1, strict=True)]
        for path, full in inventory:
            initial = full.stat()
            if not stat.S_ISREG(initial.st_mode):
                raise ValueError("Not a regular source file: "+path)
            size=initial.st_size
            if include_large and size>max_file_bytes:
                raise ValueError("Large source file exceeds configured limit: "+path)
            total_bytes+=size
            if include_large and total_bytes>max_total_bytes:
                raise ValueError("Large source inventory exceeds total byte limit")
            with full.open("rb") as handle:
                raw = handle.read(size + 1)
            final = full.stat()
            if (len(raw) != size or (initial.st_mtime_ns, initial.st_ino, size) !=
                    (final.st_mtime_ns, final.st_ino, final.st_size)):
                raise ValueError("Source changed during capture: "+path)
            try:
                _decode(raw)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
            files.append((path,_sha(raw),raw,final.st_mtime_ns))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            previous = conn.execute('SELECT id FROM source_snapshots ORDER BY id DESC LIMIT 1').fetchone()
            if previous:
                previous_files = dict(conn.execute(
                    'SELECT path,sha256 FROM snapshot_files WHERE snapshot_id=?',
                    (previous[0],)))
                previous_state = conn.execute(
                    'SELECT kind,git_root,branch,git_commit,dirty FROM source_snapshots WHERE id=?',
                    (previous[0],)).fetchone()
                current_state = (state['kind'], state['git_root'], state['branch'],
                                 state['commit'], int(state['dirty']) if state['dirty'] is not None else None)
                if previous_files == {p: h for p, h, _, _ in files} and previous_state == current_state:
                    return previous[0]
            is_baseline = int(not conn.execute('SELECT 1 FROM source_snapshots LIMIT 1').fetchone())
            now = datetime.now(timezone.utc).isoformat()
            cur = conn.execute('''INSERT INTO source_snapshots
                (observed_at,kind,git_root,branch,git_commit,dirty,is_baseline)
                VALUES (?,?,?,?,?,?,?)''',
                (now, state['kind'], state['git_root'], state['branch'], state['commit'],
                 int(state['dirty']) if state['dirty'] is not None else None, is_baseline))
            snapshot_id = cur.lastrowid
            for path, sha, raw, mtime in files:
                conn.execute('INSERT OR IGNORE INTO source_blobs VALUES (?,?)',
                             (sha, zlib.compress(raw)))
                conn.execute('INSERT INTO snapshot_files VALUES (?,?,?,?)',
                             (snapshot_id, path, sha, mtime))
            conn.commit()
            return snapshot_id

    def baseline_id(self) -> int | None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute('SELECT id FROM source_snapshots WHERE is_baseline=1').fetchone()
            return row[0] if row else None

    def snapshots(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                'SELECT * FROM source_snapshots ORDER BY id')]

    def read_raw(self, snapshot_id: int, path: str) -> bytes:
        """Read historical bytes without touching current checkout."""
        if not isinstance(path, str) or not path or Path(path).is_absolute() or '\\' in path or '..' in Path(path).parts:
            raise ValueError('Only normalized relative file paths are allowed')
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute('''SELECT b.sha256,b.data FROM snapshot_files AS f
                JOIN source_blobs AS b ON b.sha256=f.sha256
                WHERE f.snapshot_id=? AND f.path=?''', (snapshot_id, path)).fetchone()
        if row is None:
            raise KeyError('No source for this snapshot and path')
        try:
            raw = zlib.decompress(row[1])
        except zlib.error as exc:
            raise ValueError('Corrupt source snapshot') from exc
        if _sha(raw) != row[0]:
            raise ValueError('Historical source checksum mismatch')
        return raw

    def read_matching(self, snapshot_id: int, path: str) -> bytes:
        """Allow a large source only if that exact file was already captured."""
        raw = self.read_raw(snapshot_id, path)
        full = self.repo._safe(path, max_bytes=max(MAX_BYTES, len(raw)))
        if not stat.S_ISREG(full.stat().st_mode) or (self.repo.root / path).is_symlink():
            raise ValueError("Not a regular source file: "+path)
        with full.open("rb") as handle:
            if handle.read(len(raw) + 1) != raw:
                raise ValueError("Snapshot/current source mismatch: "+path)
        return raw

    def read_lines(self, snapshot_id: int, path: str, start: int, end: int) -> str:
        if not isinstance(start, int) or not isinstance(end, int) or start < 1 or end < start:
            raise ValueError('Invalid source line range')
        lines = physical_lines(_decode(self.read_raw(snapshot_id, path)))
        return '\n'.join(f'{i} | {lines[i-1]}' for i in range(start, min(end, len(lines)) + 1))

    def diff(self, older: int, newer: int) -> dict:
        with closing(sqlite3.connect(self.db_path)) as conn:
            a = dict(conn.execute('SELECT path,sha256 FROM snapshot_files WHERE snapshot_id=?', (older,)))
            b = dict(conn.execute('SELECT path,sha256 FROM snapshot_files WHERE snapshot_id=?', (newer,)))
            if not conn.execute('SELECT 1 FROM source_snapshots WHERE id=?', (older,)).fetchone() or not conn.execute('SELECT 1 FROM source_snapshots WHERE id=?', (newer,)).fetchone():
                raise KeyError('Unknown source snapshot')
        return {'added': sorted(set(b)-set(a)), 'deleted': sorted(set(a)-set(b)),
                'changed': sorted(p for p in set(a)&set(b) if a[p] != b[p]),
                'unchanged': sorted(p for p in set(a)&set(b) if a[p] == b[p])}

    def record_index(self, snapshot_id: int, path: str, entries: list[dict]) -> None:
        """Record immutable deterministic T1 entries for an exact snapshot.

        Repeating the same entry is safe; changing the stored kind/name/range
        is rejected. This low-level API cannot overwrite the historical T1
        index even when called outside the archive_intelligence() workflow.
        """
        source_lines = physical_lines(_decode(self.read_raw(snapshot_id, path)))
        prepared = []
        ids = set()
        for entry in entries:
            lo, hi = entry['start_line'], entry['end_line']
            entry_id = entry['entry_id']
            kind = entry['kind']
            name = entry['name']
            if (type(lo) is not int or type(hi) is not int
                    or not 1 <= lo <= hi <= len(source_lines)):
                raise ValueError('Index points outside source snapshot')
            if (not isinstance(entry_id,str) or not entry_id
                    or not isinstance(kind,str) or not kind
                    or not isinstance(name,str) or not name
                    or entry_id in ids):
                raise ValueError('Invalid or duplicate source index entry')
            ids.add(entry_id)
            prepared.append((snapshot_id,path,entry_id,kind,name,lo,hi))
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute('PRAGMA foreign_keys=ON')
            with conn:
                for row in prepared:
                    existing = conn.execute("""SELECT kind,name,start_line,end_line
                        FROM source_index_entries
                        WHERE snapshot_id=? AND path=? AND entry_id=?""",
                        row[:3]).fetchone()
                    if existing is not None and existing != row[3:]:
                        raise ValueError('Historical T1 source index entry is immutable')
                    if existing is None:
                        conn.execute("""INSERT INTO source_index_entries
                            (snapshot_id,path,entry_id,kind,name,start_line,end_line)
                            VALUES (?,?,?,?,?,?,?)""", row)
