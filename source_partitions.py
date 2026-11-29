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
