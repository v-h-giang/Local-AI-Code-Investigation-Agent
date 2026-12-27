"""Bounded, source-derived control flow anchors for Python T3 summaries.

These are normalized AST syntax, not model claims or runtime evaluation.
The prose remains unverified T3. Preserve exact branch/loop facts separately
from lossy prose reduction, with immutable source coordinates.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class ControlAnchor:
    path: str
    start: int
    end: int
    syntax: str
    # Only targets of explicit two-branch assignments. A heuristic guard
    # detects an unsupported vague "uncertain X" clause about these targets.
    targets: tuple[str, ...] = ()

    def row(self):
        return f"{self.path}:{self.start}-{self.end} {self.syntax}"


CONTROL_MARKER = "\nSource control anchors (normalized AST; inspect source for runtime behavior):\n"
MAX_ANCHOR_CHARS = 1000
MAX_SYNTAX_CHARS = 180


def _short(node):
    if node is None:
        return None
    # Avoid unparsing huge literals or deep nested control structures; no
    # source is executed or materialized into an unbounded summary.
    if getattr(node, "end_lineno", 0) - getattr(node, "lineno", 0) > 4:
        return None
    try:
        text = ast.unparse(node)
    except (ValueError, RecursionError):
        return None
    return text if len(text) <= MAX_SYNTAX_CHARS and "\n" not in text else None


def _simple_body(body):
    if len(body) == 1 and isinstance(body[0], (ast.Expr, ast.Assign, ast.AnnAssign,
                                                ast.Return, ast.Raise, ast.Pass,
                                                ast.Break, ast.Continue)):
        return _short(body[0])
    return None


def python_control_anchors(path, source):
    """Extract lexical branches/loops/handlers; skip unsupported or invalid ASTs."""
    if Path(path).suffix.lower() not in (".py", ".pyi"):
        return ()
    try:
        root = ast.parse(source)
    except (SyntaxError, ValueError, UnicodeError, RecursionError):
        return ()
    found = []
    handled = set()
    nodes = list(ast.walk(root))
    for n in nodes:
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, ast.IfExp):
            syntax = _short(n)
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            names = tuple(sorted({t.id for t in targets if isinstance(t, ast.Name)
                                  and 3 <= len(t.id) <= 64}))
            if syntax:
                found.append(ControlAnchor(path, n.lineno, n.end_lineno, syntax, names))
                handled.add(id(n.value))
    for n in nodes:
        syntax = None
        last = n
        targets = ()
        if isinstance(n, ast.IfExp) and id(n) not in handled:
            syntax = _short(n)
        elif isinstance(n, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler)):
            if isinstance(n, (ast.If, ast.While)):
                test = _short(n.test)
                header = ("if " if isinstance(n, ast.If) else "while ") + test if test else None
                last = n.test
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                target, iterator = _short(n.target), _short(n.iter)
                header = (("async for " if isinstance(n, ast.AsyncFor) else "for ")
                          + target + " in " + iterator) if target and iterator else None
                last = n.iter
            else:
                exception = _short(n.type) if n.type else ""
                header = ("except" + (" " + exception if exception else "")
                          + (" as " + n.name if n.name else "")) if n.type is None or exception else None
                last = n.type or n
            body = _simple_body(n.body)
            if header:
                syntax = header + ":"
                if body and len(syntax) + len(body) + 1 <= MAX_SYNTAX_CHARS:
                    syntax += " " + body
                    last = n.body[0]
                # Explicit two-arm assignments are source-defined even when the
                # values themselves depend on runtime inputs.
                if isinstance(n, ast.If) and body and len(n.body) == len(n.orelse) == 1:
                    a, b = n.body[0], n.orelse[0]
                    other = _simple_body(n.orelse)
                    if other and len(syntax) + len(other) + 7 <= MAX_SYNTAX_CHARS:
                        syntax += "; else: " + other
                        last = b
                        if isinstance(a, ast.Assign) and isinstance(b, ast.Assign):
                            targets = tuple(sorted({t.id for t in a.targets if isinstance(t, ast.Name)
                                                    and 3 <= len(t.id) <= 64}
                                                   & {t.id for t in b.targets if isinstance(t, ast.Name)}))
        if syntax and len(syntax) <= MAX_SYNTAX_CHARS:
            found.append(ControlAnchor(path, n.lineno, getattr(last, "end_lineno", n.lineno), syntax, targets))
    return tuple(sorted(set(found), key=lambda a:(a.path, a.start, a.end, a.syntax)))


def within(anchors, lo, hi):
    return tuple(a for a in anchors if lo <= a.start <= a.end <= hi)


def ambiguous_control_targets(prose, anchors):
    """Narrow fail-closed cue, NOT general semantic verification.

    A known explicit assignment turned into bare uncertainty is suspect.
    A statement that explicitly discusses branch logic or unknown runtime
    values is not classified here. Other hallucinations still need review.
    """
    names = {name for a in anchors for name in a.targets}
    if not names:
        return ()
    found = set()
    # "vs." occurs in the recorded failing sentence; it is not a boundary.
    prose = re.sub(r"\bvs\.\s+", " versus ", prose, flags=re.I)
    for clause in re.split(r"(?<=[.!?;])\s+|\n", prose):
        if not re.search(r"\b(?:uncertain(?:ty)?|unclear|ambiguous|unknown|cannot determine)\b", clause, re.I):
            continue
        if re.search(r"\b(?:if|else|when|unless|runtime|at run time|depends on)\b", clause, re.I):
            continue
        for name in names:
            if re.search(r"\b"+re.escape(name)+r"\b", clause, re.I):
                found.add(name)
    return tuple(sorted(found))


def add_source_controls(prose, anchors, limit):
    """Attach bounded independent evidence AFTER prose synthesis.

    Never silently cut prose or an anchor. For large scopes, state how many
    controls were not expanded; the underlying source/tree remains available.
    """
    anchors = tuple(sorted(set(anchors), key=lambda a:(a.path,a.start,a.end,a.syntax)))
    if not anchors:
        return prose
    available = min(MAX_ANCHOR_CHARS, limit-len(prose))
    def remainder(count):
        return f"\n{count} additional control anchor(s) not expanded; inspect source ranges." if count else ""
    if available < len(CONTROL_MARKER)+len(remainder(len(anchors))):
        raise ValueError("No storage for source control anchor notice")
    selected = []
    for anchor in anchors:
        row = anchor.row()
        candidate = CONTROL_MARKER+"\n".join(selected+[row])+remainder(len(anchors)-len(selected)-1)
        if len(candidate) <= available:
            selected.append(row)
    return prose+CONTROL_MARKER+"\n".join(selected)+remainder(len(anchors)-len(selected))
