"""Archive completed semantic vectors under immutable source versions.

The active semantic_retrieval SQLite replaces chunks as code changes. This
module preserves their completed vectors with content-addressed deduplication
and *never* treats an embedding match as source evidence. No Ollama required
to archive or retrieve previously computed vectors.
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
from source_versions import SourceVersionStore, _decode


def _fingerprint(rows):
    encoded = json.dumps(rows, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def archive_embeddings(repo: Repo, semantic_db: str | Path,
                       snapshot_id: int, *,
                       version_db: str | Path | None = None) -> dict:
    """Preserve a complete, source-verified set of currently indexed vectors.

    All files present in indexed_files must be complete. A truncated index
    (e.g. --max-files) may be archived but is explicitly marked 'partial'.
    A different index for the same snapshot and model configuration cannot
    replace an existing archive.
    """
    store = SourceVersionStore(repo, version_db)
    path = Path(semantic_db).expanduser().resolve(strict=True)
    if type(snapshot_id) is not int or snapshot_id <= 0:
        raise ValueError('Valid snapshot_id required')
    with closing(sqlite3.connect(store.db_path)) as hist, closing(
            sqlite3.connect(path)) as live:
        hist.execute('PRAGMA foreign_keys=ON')
        hist.executescript("""
            CREATE TABLE IF NOT EXISTS archived_embedding_vectors (
                vector_sha TEXT PRIMARY KEY, dimensions INTEGER NOT NULL,
                payload BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS archived_embedding_sets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id INTEGER NOT NULL REFERENCES source_snapshots(id),
                model TEXT NOT NULL, dimensions INTEGER NOT NULL,
                chunk_lines INTEGER NOT NULL, overlap INTEGER NOT NULL,
                semantic_version TEXT NOT NULL, source_count INTEGER NOT NULL,
                indexed_count INTEGER NOT NULL, chunk_count INTEGER NOT NULL,
                coverage TEXT NOT NULL, manifest_sha TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                UNIQUE(snapshot_id,model,dimensions,chunk_lines,overlap));
            CREATE TABLE IF NOT EXISTS archived_embedding_files (
                set_id INTEGER NOT NULL REFERENCES archived_embedding_sets(id),
                path TEXT NOT NULL, source_sha TEXT NOT NULL,
                normalized_sha TEXT NOT NULL,
                PRIMARY KEY(set_id,path));
            CREATE TABLE IF NOT EXISTS archived_embedding_chunks (
                set_id INTEGER NOT NULL REFERENCES archived_embedding_sets(id),
                path TEXT NOT NULL, start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                vector_sha TEXT NOT NULL REFERENCES archived_embedding_vectors(vector_sha),
                preview TEXT NOT NULL,
                PRIMARY KEY(set_id,path,start_line),
                FOREIGN KEY(set_id,path) REFERENCES archived_embedding_files(set_id,path));
        """)
        live.execute('BEGIN')
        metadata = dict(live.execute('SELECT key,value FROM meta'))
        if metadata.get('root') != str(repo.root):
            raise ValueError('Semantic DB belongs to a different repository')
        try:
            model = metadata['model']
            dimensions = int(metadata['dimensions'])
            chunk_lines = int(metadata['chunk_lines'])
            overlap = int(metadata['overlap'])
            semantic_version = metadata['version']
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError('Semantic DB metadata is missing or invalid') from exc
        if not model or dimensions <= 0 or chunk_lines <= 0 or not 0 <= overlap < chunk_lines:
            raise ValueError('Invalid embedding model and chunk configuration')
        snapshot_files = dict(hist.execute(
            'SELECT path,sha256 FROM snapshot_files WHERE snapshot_id=?',
            (snapshot_id,)))
        if not hist.execute(
                'SELECT 1 FROM source_snapshots WHERE id=?',(snapshot_id,)).fetchone():
            raise ValueError('Unknown source snapshot')
        file_rows = live.execute(
            'SELECT path,sha256,expected,received,complete '
            'FROM indexed_files ORDER BY path').fetchall()
        if not file_rows:
            raise ValueError('No completed semantic files to archive')
        if len(file_rows) != len(set(row[0] for row in file_rows)):
            raise ValueError('Duplicate semantic file')
        chunks = live.execute(
            'SELECT path,start_line,end_line,embedding,preview '
            'FROM chunks ORDER BY path,start_line').fetchall()
        by_path = {}
        for row in chunks:
            by_path.setdefault(row[0], []).append(row)
        validated_files = []
        validated_chunks = []
        for filename, normalized_sha, expected, received, complete in file_rows:
            if filename not in snapshot_files:
                raise ValueError('Embedding file missing from requested snapshot: '+filename)
            raw = store.read_raw(snapshot_id, filename)
            actual_normalized = hashlib.sha256(
                _decode(raw).encode('utf-8')).hexdigest()
            if normalized_sha != actual_normalized:
                raise ValueError('Semantic file digest differs from source snapshot: '+filename)
            positions = by_path.pop(filename, [])
            if complete != 1 or expected < 0 or received != expected or len(positions) != received:
                raise ValueError('Incomplete or inconsistent semantic index: '+filename)
            count = len(physical_lines(_decode(raw)))
            for _, lo, hi, vector, preview in positions:
                if (type(lo) is not int or type(hi) is not int
                        or not 1 <= lo <= hi <= count):
                    raise ValueError('Invalid semantic source range: '+filename)
                if (not isinstance(vector,bytes) or len(vector) != dimensions * 4
                        or not isinstance(preview,str)):
                    raise ValueError('Invalid vector shape/preview: '+filename)
                vector_sha = hashlib.sha256(vector).hexdigest()
                validated_chunks.append(
                    (filename, lo, hi, vector_sha, preview, vector))
            validated_files.append((filename,snapshot_files[filename],normalized_sha))
        if by_path:
            raise ValueError('Orphan semantic chunks without indexed_files')
        coverage = 'complete' if len(validated_files)==len(snapshot_files) else 'partial'
        manifest = _fingerprint([
            [model,dimensions,chunk_lines,overlap,semantic_version,
             len(snapshot_files),coverage],
            validated_files,
            [(p,lo,hi,digest,preview) for p,lo,hi,digest,preview,_ in validated_chunks]
        ])
        config=(snapshot_id,model,dimensions,chunk_lines,overlap)
        prior=hist.execute("""SELECT id,manifest_sha,indexed_count,chunk_count,coverage
            FROM archived_embedding_sets
            WHERE snapshot_id=? AND model=? AND dimensions=?
              AND chunk_lines=? AND overlap=?""",config).fetchone()
        if prior:
            if prior[1] != manifest:
                raise ValueError('Embedding history is immutable for this source/model configuration')
            return {'status':'reused','snapshot_id':snapshot_id,'archive_id':prior[0],
                    'files':prior[2],'chunks':prior[3],'coverage':prior[4],
                    'database':str(store.db_path)}
        with hist:
            hist.executemany("""INSERT OR IGNORE INTO archived_embedding_vectors
                (vector_sha,dimensions,payload) VALUES (?,?,?)""",
                [(sha,dimensions,blob) for _,_,_,sha,_,blob in validated_chunks])
            cur=hist.execute("""INSERT INTO archived_embedding_sets
                (snapshot_id,model,dimensions,chunk_lines,overlap,semantic_version,
                 source_count,indexed_count,chunk_count,coverage,manifest_sha,archived_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (*config,semantic_version,len(snapshot_files),len(validated_files),
                 len(validated_chunks),coverage,manifest,
                 datetime.now(timezone.utc).isoformat()))
            archive_id=cur.lastrowid
            hist.executemany("""INSERT INTO archived_embedding_files
                (set_id,path,source_sha,normalized_sha) VALUES (?,?,?,?)""",
                [(archive_id,*row) for row in validated_files])
            hist.executemany("""INSERT INTO archived_embedding_chunks
                (set_id,path,start_line,end_line,vector_sha,preview)
                VALUES (?,?,?,?,?,?)""",
                [(archive_id,p,lo,hi,sha,preview)
                 for p,lo,hi,sha,preview,_ in validated_chunks])
        return {'status':'archived','snapshot_id':snapshot_id,'archive_id':archive_id,
                'files':len(validated_files),'chunks':len(validated_chunks),
                'coverage':coverage,'database':str(store.db_path)}


def indexed_embedding_chunks(version_db: str | Path, archive_id: int,
                             path: str | None = None, *,
                             include_vectors: bool = False) -> list[dict]:
    """Fetch frozen vectors; always scoped to one archive (snapshot + model)."""
    sql="""SELECT c.path,c.start_line,c.end_line,c.preview,c.vector_sha"""
    if include_vectors:
        sql+=',v.payload AS embedding'
    sql+=""" FROM archived_embedding_chunks AS c"""
    if include_vectors:
        sql+=""" JOIN archived_embedding_vectors AS v ON v.vector_sha=c.vector_sha"""
    sql+=" WHERE c.set_id=?"
    params=[archive_id]
    if path is not None:
        sql+=" AND c.path=?"
        params.append(path)
    sql+=" ORDER BY c.path,c.start_line"
    with closing(sqlite3.connect(version_db)) as conn:
        conn.row_factory=sqlite3.Row
        return [dict(row) for row in conn.execute(sql,params)]
