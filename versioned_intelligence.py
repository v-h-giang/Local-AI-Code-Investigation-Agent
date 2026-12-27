"""Opt-in, version-safe archival of deterministic Code Intelligence symbols.

Reads the existing source index and copies only validated T1 symbol locations
into the immutable repository-scoped SourceVersionStore. No LLM, no rewriting
of the live Code Intelligence DB. A mismatch aborts without partial import.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from language_registry import physical_lines
from codebase import Repo
from source_versions import SourceVersionStore, _decode, _sha


def _fingerprint(rows: list[tuple]) -> str:
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':'))
                          .encode('utf-8')).hexdigest()


def archive_intelligence(repo: Repo, intelligence_db: str | Path, *,
                         version_db: str | Path | None = None) -> dict:
    """Archive index metadata for an exactly matching worktree snapshot.

    build_intelligence() must have completed before this call. Reject index
    drift, stale signatures and invalid line locations, rather than putting
    incorrect T1 evidence into the historical Knowledge DB.
    """
    index_path = Path(intelligence_db).expanduser().resolve(strict=True)
    store = SourceVersionStore(repo, version_db)
    snapshot_id = store.capture()
    with closing(sqlite3.connect(store.db_path)) as history, closing(
            sqlite3.connect(index_path)) as index:
        history.execute('PRAGMA foreign_keys=ON')
        history.execute('''CREATE TABLE IF NOT EXISTS archived_intelligence(
            snapshot_id INTEGER PRIMARY KEY REFERENCES source_snapshots(id),
            source_index_fingerprint TEXT NOT NULL,
            indexed_files INTEGER NOT NULL,
            indexed_symbols INTEGER NOT NULL,
            archived_at TEXT NOT NULL)''')
        # Freeze the source index view before reading it, avoiding mixed rows
        # if another process rebuilds that database concurrently.
        index.execute('BEGIN')
        source_files = index.execute('SELECT path,signature FROM files ORDER BY path').fetchall()
        snapshot_files = history.execute('''SELECT path,sha256,mtime_ns
            FROM snapshot_files WHERE snapshot_id=? ORDER BY path''', (snapshot_id,)).fetchall()
        file_map = {path: (digest, mtime) for path, digest, mtime in snapshot_files}
        if set(path for path, _ in source_files) != set(file_map):
            raise ValueError('Current source index and version snapshot have different file sets')

        verified = {}
        for path, signature in source_files:
            raw = store.read_raw(snapshot_id, path)
            digest, mtime = file_map[path]
            # The legacy Code Intelligence index is keyed by size and mtime.
            # Both must match the observed snapshot; SHA separately checks
            # that the checkout has not changed during the archive step.
            if signature != f'{len(raw)}:{mtime}' or _sha(repo._safe(path).read_bytes()) != digest:
                raise ValueError('Source/index mismatch for ' + path)
            verified[path] = len(physical_lines(_decode(raw)))

        symbols = index.execute('''SELECT id,path,line,end_line,name,kind
            FROM symbols ORDER BY path,id''').fetchall()
        entries = []
        for symbol_id, path, line, end_line, name, kind in symbols:
            count = verified.get(path)
            if count is None or not isinstance(line, int) or isinstance(line, bool) or not isinstance(end_line, int) or isinstance(end_line, bool) or not 1 <= line <= end_line <= count:
                raise ValueError('Index symbol range invalid: ' + str(symbol_id))
            entries.append((snapshot_id, path, symbol_id, kind, name, line, end_line))

        fingerprint = _fingerprint(source_files + symbols)
        old = history.execute('''SELECT source_index_fingerprint,indexed_files,indexed_symbols
            FROM archived_intelligence WHERE snapshot_id=?''', (snapshot_id,)).fetchone()
        if old:
            if old != (fingerprint, len(source_files), len(entries)):
                raise ValueError('Archived snapshot is immutable: index changed for the same source')
            return {'snapshot_id': snapshot_id, 'status': 'reused',
                    'files': old[1], 'symbols': old[2], 'database': str(store.db_path)}

        # One transaction writes symbols and the completion marker together.
        # A failure cannot leave a completed but partially populated archive.
        with history:
            history.executemany('''INSERT INTO source_index_entries
                (snapshot_id,path,entry_id,kind,name,start_line,end_line)
                VALUES (?,?,?,?,?,?,?)''', entries)
            history.execute('''INSERT INTO archived_intelligence
                (snapshot_id,source_index_fingerprint,indexed_files,indexed_symbols,archived_at)
                VALUES (?,?,?,?,?)''',
                (snapshot_id, fingerprint, len(source_files), len(entries),
                 datetime.now(timezone.utc).isoformat()))
        return {'snapshot_id': snapshot_id, 'status': 'archived',
                'files': len(source_files), 'symbols': len(entries),
                'database': str(store.db_path)}


def indexed_symbols(version_db: str | Path, snapshot_id: int, path: str) -> list[dict]:
    """Read T1 symbols from a frozen version, never from current checkout."""
    with closing(sqlite3.connect(version_db)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute('''SELECT entry_id,kind,name,start_line,end_line
            FROM source_index_entries WHERE snapshot_id=? AND path=?
            ORDER BY start_line,entry_id''', (snapshot_id, path))]
