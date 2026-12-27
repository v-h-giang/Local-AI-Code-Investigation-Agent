"""Bottom-up T3 over the exact children of a frozen file.

Structural ranges are nested or disjoint. Extra groups are inserted only
between siblings when their complete summaries do not fit in one request.
"""
from __future__ import annotations

from dataclasses import dataclass

from knowledge_semantics import pack_children
from local_workflow import digest


@dataclass(frozen=True)
class _Child:
    start: int
    end: int
    label: str
    summary: str
    tier: str
    source_digest: str

    def item(self):
        return f"{self.start}-{self.end} {self.label}: {self.summary}"


def summarize_file(path, groups, rendered, file_hash, budget, summarize):
    """Return group summaries and the file summary, each covering its range once."""
    children = {None: []}
    parents = {}
    stack = []
    # Input definitions are sorted by start, outermost first at equal starts.
    for group in groups:
        key = group["entry_id"]
        while stack and stack[-1]["end_line"] < group["start_line"]:
            stack.pop()
        parents[key] = stack[-1]["entry_id"] if stack else None
        children[key] = []
        stack.append(group)

    stack.clear()
    i = 0
    for part, summary, tier, _ in rendered:
        while i < len(groups) and groups[i]["start_line"] <= part.start_line:
            stack.append(groups[i])
            i += 1
        while stack and stack[-1]["end_line"] < part.start_line:
            stack.pop()
        owner = stack[-1]["entry_id"] if stack else None
        children[owner].append(_Child(part.start_line, part.end_line, "segment",
                                      summary, tier, digest(part.numbered_text)))

    output = []

    def combine(nodes, context, stage, scope):
        if len(nodes) == 1:
            return nodes[0].summary, nodes[0].tier
        return summarize([n.item() for n in nodes], context, context, stage,
                         children_complete=bool(nodes) and all(n.tier == "T3" for n in nodes),
                         scope=scope, line_range=(nodes[0].start,nodes[-1].end))

    def build(nodes, lo, hi, context, stage, scope):
        nodes.sort(key=lambda n: n.start)
        if (not nodes or nodes[0].start != lo or nodes[-1].end != hi or
                any(a.end + 1 != b.start for a, b in zip(nodes, nodes[1:]))):
            raise ValueError(f"Missing or overlapping hierarchy inputs: {context}")
        # Keep each intermediate group in the tree with its own evidence. The
        # final model call sees only its direct children (never their leaves too).
        while len(nodes) > 2 and all(n.tier == "T3" for n in nodes):
            batches = list(pack_children(budget, context, [n.item() for n in nodes]))
            if len(batches) in (1, len(nodes)):
                break
            next_level = []
            cursor = 0
            for batch in batches:
                block = nodes[cursor:cursor+len(batch)]
                cursor += len(batch)
                if len(block) == 1:
                    next_level.extend(block)
                    continue
                a, b = block[0].start, block[-1].end
                title = f"{path} group ({a}-{b})"
                block_hash = digest([n.source_digest for n in block])
                summary, tier = combine(block, title, "group", block_hash)
                spec = {"kind":"group", "name":f"lines {a}-{b}",
                        "entry_id":f"reduction:{a}:{b}", "index_entry_id":"",
                        "start_line":a,"end_line":b}
                output.append((spec, summary, tier))
                next_level.append(_Child(a, b, "group", summary, tier, block_hash))
            nodes = next_level
        return combine(nodes, context, stage, scope)

    for group in reversed(groups):
        key = group["entry_id"]
        lo, hi = group["start_line"], group["end_line"]
        label = f"{group['kind']} {group['name']}"
        context = f"{path} {label} ({lo}-{hi})"
        data = children.pop(key)
        scope = digest([n.source_digest for n in sorted(data, key=lambda n:n.start)])
        summary, tier = build(data, lo, hi, context, "group", scope)
        output.append((group, summary, tier))
        children[parents[key]].append(_Child(lo, hi, label, summary, tier, scope))
    if not rendered:
        return output, ("", "T1")
    return output, build(children[None], 1, rendered[-1][0].end_line,
                         "file " + path, "file", file_hash)


def audit_file(con, snapshot_id, revision_key, path, line_count):
    """Validate a published single-file runtime tree before warm reuse.

    Checks structural coverage, not semantic correctness. The caller has
    already verified the bytes of this snapshot against the live file.
    """
    prefix = f"k:{snapshot_id}:{revision_key}:"
    manifest = con.execute("""SELECT expected_nodes FROM knowledge_tree_revisions
        WHERE snapshot_id=? AND revision_key=? AND complete=1""",
        (snapshot_id,revision_key)).fetchone()
    records = con.execute("""SELECT n.node_id,n.parent_id,n.node_kind,n.path,n.start_line,
        n.end_line,e.path,e.start_line,e.end_line FROM knowledge_tree_nodes n
        JOIN knowledge_evidence e ON n.node_id=e.node_id
        WHERE n.node_id GLOB ? AND n.snapshot_id=? AND n.trust_tier='T3'
        AND n.status='source_bound' AND length(trim(n.summary))>0""",
        (prefix+"*",snapshot_id)).fetchall()
    nodes = {row[0]:row for row in records}
    if not manifest or manifest[0] != len(nodes) or len(nodes) != len(records):
        raise ValueError("Incomplete T3 manifest or evidence")
    children = {}
    for key, parent, kind, src, lo, hi, evidence, a, b in records:
        if evidence != path or not 1 <= a <= b <= line_count:
            raise ValueError("Wrong file or evidence range in T3 revision")
        if kind in ("module","project"):
            if src is not None or (a,b) != (1,line_count):
                raise ValueError("Invalid T3 scope")
        elif (src,lo,hi) != (path,a,b):
            raise ValueError("T3 node/evidence mismatch")
        children.setdefault(parent,[]).append(key)
    stack = [(prefix+"project", 1)]
    visited = set()
    depth = 0
    leaves = 0
    while stack:
        key, level = stack.pop()
        if key in visited or key not in nodes:
            raise ValueError("Invalid T3 child link")
        visited.add(key)
        depth = max(depth, level)
        kind = nodes[key][2]
        nested = children.get(key,[])
        if level <= 3 and kind != ("project","module","file")[level-1]:
            raise ValueError("Invalid T3 root hierarchy")
        if kind == "segment":
            if nested:
                raise ValueError("A segment cannot contain children")
            leaves += 1
            continue
        cursor = nodes[key][7]
        for child in sorted(nested,key=lambda n:nodes[n][7]):
            if nodes[child][7] != cursor:
                raise ValueError("Missing or overlapping T3 children")
            cursor = nodes[child][8]+1
            stack.append((child,level+1))
        if cursor != nodes[key][8]+1:
            raise ValueError("Missing T3 child coverage")
    if len(visited) != len(nodes) or len(children.get(None,[])) != 1:
        raise ValueError("Detached T3 node")
    return {"nodes":len(nodes),"segments":leaves,"depth":depth,
            "source_lines":line_count,"evidence_complete":True}
