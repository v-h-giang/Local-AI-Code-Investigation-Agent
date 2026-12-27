"""Lossless, bounded, structure-guided partitions of a versioned source file.

This does not truncate a file for the model or claim AST-quality parsing. It
uses validated T1 symbol boundaries when supplied, with deterministic fallback
windows covering every physical line exactly once, including empty lines.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import re

from language_registry import physical_lines, language_for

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
    lines = physical_lines(text)
    if not lines:
        return []
    n = len(lines)
    boundaries = {1,n+1}
    changes = defaultdict(Counter)
    active = Counter()
    for entry in index_entries or []:
        lo,hi=entry.get("start_line"),entry.get("end_line")
        if type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= n:
            raise ValueError("Invalid source symbol line range")
        boundaries.update((lo,hi+1))
        name = str(entry.get("name") or "")
        if name:
            changes[lo][name] += 1
            changes[hi+1][name] -= 1
    stops = sorted(boundaries)
    ranges = []
    for i in range(len(stops)-1):
        a,b=stops[i],stops[i+1]-1
        # Sweep boundaries once, even for thousands of repeated declarations.
        for name, delta in changes[a].items():
            active[name] += delta
            if not active[name]:
                del active[name]
        names = tuple(sorted(active))
        while a<=b:
            end=min(b,a+max_lines-1)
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


# Recognize paired, explicit Fortran scopes even without an optional grammar.
# An unmatched END, continuation or multi-statement line is not a range guess.
_F_START = re.compile(
    r"^\s*(?:(?:pure|impure|recursive|elemental|non_recursive|module|"
    r"double\s+precision|(?:real|integer|logical|complex|character|type|class)"
    r"(?:\s*\([^()]*\)|\*\d+)?)\s+)*"
    r"(subroutine|function|program)\s+([a-z]\w*)\b", re.I)
_F_END = re.compile(r"^\s*end\s*(subroutine|function|program)(?:\s+([a-z]\w*))?\s*$", re.I)


def _fortran_groups(lines):
    stack = []
    for number, line in enumerate(lines, 1):
        code = line.split("!", 1)[0].strip()
        if not code:
            continue
        if ";" in code or code.casefold() == "end":
            stack.clear()
            continue
        close = _F_END.fullmatch(code)
        if close:
            kind, name = close.groups()
            if (not stack or stack[-1][0] != kind.lower() or
                    (name and stack[-1][1].casefold() != name.casefold())):
                stack.clear()
                continue
            yield (*stack.pop(), number)
        else:
            start = _F_START.match(code)
            if start:
                kind, name = start.groups()
                stack.append((kind.lower(), name, number))


def _nested_groups(groups):
    """One structural parent per span. Conflicting hints stay in the T1 index."""
    groups.sort(key=lambda g: (g["start_line"], -g["end_line"],
                               not g["index_entry_id"], g["entry_id"]))
    stack = []
    for group in groups:
        lo, hi = group["start_line"], group["end_line"]
        while stack and stack[-1][1] < lo:
            stack.pop()
        if stack and (hi > stack[-1][1] or (lo, hi) == stack[-1]):
            continue
        stack.append((lo, hi))
        yield group


def _bounded_parts(parts, lines, budget):
    from knowledge_semantics import SYSTEM, semantic_prompt

    for part in parts:
        start = part.start_line
        while start <= part.end_line:
            end = start
            rows = [f"{start} | {lines[start-1]}"]
            while end < part.end_line:
                proposed = end + 1
                rows.append(f"{proposed} | {lines[proposed-1]}")
                context = f"{part.path}:{start}-{proposed}"
                instruction = SYSTEM + "\n" + semantic_prompt(context, budget) + "\n"
                if budget.fit("\n".join(rows), instruction=instruction).truncated:
                    break
                end = proposed
            # Long lines retain one physical source coordinate. The strict
            # semantic builder maps bounded column ranges before reducing them.
            yield SourcePartition(part.path, part.snapshot_id, start, end,
                                  "\n".join(lines[start-1:end]), part.symbol_hints)
            start = end + 1


def semantic_snapshot_structure(store: SourceVersionStore, snapshot_id: int, path: str,
                                *, max_lines: int = 96, budget=None):
    """Derive semantic ranges from frozen source, preserving old index records.

    Python AST gives full definitions even for snapshots archived by the old
    declaration-only index. Other languages use paired definitions or full
    symbol ranges. Declaration-only lexical hints never define a body.
    No guessed function ends, no edits to archived T1 coordinates.
    """
    import ast
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    raw = _decode(store.read_raw(snapshot_id, path))
    lines = physical_lines(raw)
    with closing(sqlite3.connect(store.db_path)) as conn:
        rows = conn.execute("""SELECT entry_id,kind,name,start_line,end_line
            FROM source_index_entries WHERE snapshot_id=? AND path=?
            ORDER BY start_line,end_line,entry_id""", (snapshot_id,path)).fetchall()
    kinds = {"function","method","subroutine","class","program","interface",
             "constructor","struct","record","enum"}
    groups = [{"entry_id":entry,"index_entry_id":entry,"kind":kind,"name":name,
               "start_line":lo,"end_line":hi}
              for entry,kind,name,lo,hi in rows
              if kind in kinds and 1 <= lo < hi <= len(lines)]
    indexed = {(kind,name,lo,hi):entry for entry,kind,name,lo,hi in rows}

    def add_group(kind, name, lo, hi):
        entry = indexed.get((kind,name,lo,hi))
        groups.append({"entry_id":entry or f"syntax:{kind}:{name}:{lo}:{hi}",
                       "index_entry_id":entry or "", "kind":kind,"name":name,
                       "start_line":lo,"end_line":hi})

    if Path(path).suffix.lower() in (".py",".pyi"):
        try:
            parsed = ast.parse(raw)
        except (SyntaxError,ValueError,UnicodeError,RecursionError):
            parsed = None
        if parsed is not None:
            groups=[]
            for node in ast.walk(parsed):
                if not isinstance(node,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
                    continue
                kind="class" if isinstance(node,ast.ClassDef) else "function"
                # A decorator (e.g. @handler) belongs to its definition.
                # Never attach a narrower, declaration-only T1 evidence ID.
                lo = min([node.lineno] + [d.lineno for d in node.decorator_list])
                add_group(kind, node.name, lo, node.end_lineno or node.lineno)
    elif language_for(path) == "fortran":
        for definition in _fortran_groups(lines):
            add_group(*definition)
    groups = list(_nested_groups(groups))
    parts = partition_source_text(path, snapshot_id, raw, index_entries=groups,
                                  max_lines=max_lines)
    if budget is not None:
        parts = list(_bounded_parts(parts, lines, budget))
    return parts,groups


def documentation_only_identifiers(path, source):
    """Conservatively distinguish Python AST docstrings from executable source.

    Only identifier-shaped names found exclusively inside actual docstring AST
    nodes are classified. Strings elsewhere and comments in the remaining text
    count as possible non-doc references, so ambiguous names are not flagged.
    The source and evidence coordinates are never changed.
    """
    import ast
    from pathlib import Path

    if Path(path).suffix.lower() not in (".py", ".pyi"):
        return ()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, UnicodeError, RecursionError):
        return ()
    docs = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                value = node.body[0].value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    docs.append(value)
    if not docs:
        return ()
    # AST offsets are UTF-8 byte offsets, not Python character offsets.
    raw = source.encode("utf-8")
    starts = [0]
    starts.extend(m.end() for m in re.finditer(rb"\r\n|\n|\r", raw))
    other = bytearray(raw)
    for node in docs:
        lo = starts[node.lineno-1] + node.col_offset
        hi = starts[node.end_lineno-1] + node.end_col_offset
        other[lo:hi] = b" " * (hi-lo)
    # Avoid classifying ordinary prose words (e.g. Returns) as code names.
    shaped = re.compile(r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+|[A-Za-z_][A-Za-z0-9]*_[A-Za-z0-9_]+)\b")
    candidates = {name for n in docs for name in shaped.findall(n.value)}
    other_text = other.decode("utf-8")
    return tuple(sorted(name for name in candidates
                        if not re.search(r"\b"+re.escape(name)+r"\b", other_text)))
