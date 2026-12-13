"""Lossless, bounded, structure-guided partitions of a versioned source file.

This does not truncate a file for the model or claim AST-quality parsing. It
uses validated T1 symbol boundaries when supplied, with deterministic fallback
windows covering every physical line exactly once, including empty lines.
"""
from __future__ import annotations

from dataclasses import dataclass

from source_versions import SourceVersionStore, _decode


@dataclass(frozen=True)
class SourcePartition:
    path: str
    snapshot_id: int
    start_line: int
    end_line: int
    source_text: str
    symbol_hints: tuple[str, ...] = ()

    @property
    def numbered_text(self) -> str:
        return "\n".join(f"{i} | {line}" for i,line in
                         enumerate(self.source_text.split("\n"),self.start_line))


def partition_source_text(path: str, snapshot_id: int, text: str, *,
                          index_entries: list[dict] | None = None,
                          max_lines: int = 96) -> list[SourcePartition]:
    if not isinstance(path,str) or not path or type(snapshot_id) is not int or snapshot_id < 1:
        raise ValueError("A source path and snapshot version are required")
    if type(max_lines) is not int or not 8 <= max_lines <= 4096:
        raise ValueError("max_lines must be 8..4096")
    if not isinstance(text,str):
        raise TypeError("Source text must be str")
    lines = text.splitlines()
    if not lines:
        return []
    n = len(lines)
    boundaries = {1,n+1}
    entries = []
    for entry in index_entries or []:
        lo,hi=entry.get("start_line"),entry.get("end_line")
        if type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= n:
            raise ValueError("Invalid source symbol line range")
        boundaries.update((lo,hi+1))
        entries.append((lo,hi,str(entry.get("name") or "")))
    stops = sorted(boundaries)
    ranges = []
    for i in range(len(stops)-1):
        a,b=stops[i],stops[i+1]-1
        while a<=b:
            end=min(b,a+max_lines-1)
            names=tuple(sorted({name for lo,hi,name in entries
                                if name and lo<=end and hi>=a}))
            ranges.append(SourcePartition(
                path,snapshot_id,a,end,"\n".join(lines[a-1:end]),names))
            a=end+1
    if ranges[0].start_line!=1 or ranges[-1].end_line!=n or any(
            a.end_line+1!=b.start_line for a,b in zip(ranges,ranges[1:])):
        raise AssertionError("Source partitions must cover every line exactly once")
    return ranges


def partition_snapshot(store: SourceVersionStore, snapshot_id: int, path: str,
                       *, max_lines: int = 96) -> list[SourcePartition]:
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(store.db_path)) as con:
        entries=[{"start_line":a,"end_line":b,"name":name}
                 for a,b,name in con.execute("""SELECT start_line,end_line,name
                    FROM source_index_entries WHERE snapshot_id=? AND path=?
                    ORDER BY start_line,end_line""",(snapshot_id,path))]
    return partition_source_text(path,snapshot_id,
                                 _decode(store.read_raw(snapshot_id,path)),
                                 index_entries=entries,max_lines=max_lines)


def semantic_snapshot_structure(store: SourceVersionStore, snapshot_id: int, path: str,
                                *, max_lines: int = 96, budget=None):
    """Derive semantic ranges from frozen source, preserving old index records.

    Python AST gives full definitions even for snapshots archived by the old
    declaration-only index. Other languages use validated full symbol ranges
    where available; declaration-only hints do not split off single lines.
    No guessed function ends, no edits to archived T1 coordinates.
    """
    import ast
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    raw = _decode(store.read_raw(snapshot_id, path))
    lines = raw.splitlines()
    with closing(sqlite3.connect(store.db_path)) as conn:
        rows = conn.execute("""SELECT entry_id,kind,name,start_line,end_line
            FROM source_index_entries WHERE snapshot_id=? AND path=?
            ORDER BY start_line,end_line,entry_id""", (snapshot_id,path)).fetchall()
    kinds = {"function","method","subroutine","class","program","interface"}
    groups = [{"entry_id":entry,"index_entry_id":entry,"kind":kind,"name":name,
               "start_line":lo,"end_line":hi}
              for entry,kind,name,lo,hi in rows
              if kind in kinds and 1 <= lo < hi <= len(lines)]
    if Path(path).suffix.lower() in (".py",".pyi"):
        try:
            parsed = ast.parse(raw)
        except (SyntaxError,ValueError,UnicodeError):
            parsed = None
        if parsed is not None:
            indexed={(kind,name,lo,hi):entry for entry,kind,name,lo,hi in rows}
            groups=[]
            for node in ast.walk(parsed):
                if not isinstance(node,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
                    continue
                kind="class" if isinstance(node,ast.ClassDef) else "function"
                lo,hi=node.lineno,node.end_lineno or node.lineno
                # The AST start is the definition; decorators remain covered
                # by other lossless segments, not claimed as part of this range.
                entry=indexed.get((kind,node.name,lo,hi))
                groups.append({"entry_id":entry or f"ast:{kind}:{node.name}:{lo}:{hi}",
                               "index_entry_id":entry or "",
                               "kind":kind,"name":node.name,
                               "start_line":lo,"end_line":hi})
    groups.sort(key=lambda g:(g["start_line"],-g["end_line"],g["entry_id"]))
    # Actual one-line definitions still have real scope, but isolated lexical
    # declaration rows from older non-Python indexes are just hints.
    parts=partition_source_text(path,snapshot_id,raw,index_entries=groups,max_lines=max_lines)
    if budget is not None:
        from knowledge_semantics import SYSTEM
        bounded=[]
        for part in parts:
            start=part.start_line
            while start<=part.end_line:
                end=start
                while end<part.end_line:
                    proposed=end+1
                    numbered="\n".join(f"{i} | {lines[i-1]}" for i in range(start,proposed+1))
                    instruction=SYSTEM+"\nSummarize "+path+f":{start}-{proposed}"+". Return concise factual knowledge.\n"
                    if budget.fit(numbered,instruction=instruction).truncated:
                        break
                    end=proposed
                # An oversized single line is retained and explicitly rejected
                # by semantic inference, not silently dropped.
                bounded.append(SourcePartition(path,snapshot_id,start,end,
                    "\n".join(lines[start-1:end]),part.symbol_hints))
                start=end+1
        parts=bounded
    return parts,groups
