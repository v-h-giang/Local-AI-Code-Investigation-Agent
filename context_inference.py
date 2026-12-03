"""Context-aware source analysis for the local investigation path.

The estimate is deliberately NOT advertised as a tokenizer. An explicit
Ollama context-overflow response triggers bisection at complete source lines.
Other HTTP/network errors are not retried as context errors.
"""
from __future__ import annotations
import re
from collections import OrderedDict

NUMBERED = re.compile(r"^\s*(\d+) \| ")
REF = re.compile(r"(?<!\w)([\w./\\-]+\.[A-Za-z0-9]+:\d+)\b")


def is_context_overflow(exc):
    text = str(exc).lower()
    return ("http 400" in text and
            ("prompt is longer than the context length" in text or
             "prompt exceeds" in text and "context" in text))


def estimate(text):
    # Heuristic: two UTF-8 bytes/token plus template/output reserve below.
    # Real tokenizer errors are handled by bounded splitting, not hidden.
    return (len(str(text).encode("utf-8")) + 1) // 2


def fits(llm, system, user, output):
    ctx = getattr(llm, "num_ctx", 2048)
    if type(ctx) is not int:
        ctx = 2048
    return estimate(system) + estimate(user) + output + min(192, ctx // 8) <= ctx


def request(llm, system, required, optional=(), *, num_predict=180):
    """Fit complete optional sections; never cut JSON or required instructions.

    This helper is for navigation/planning only, not source synthesis.
    Source evidence uses separate map batches below.
    """
    accepted = []
    for section in optional:
        if fits(llm, system, required + "\n" + "\n".join(accepted + [section]), num_predict):
            accepted.append(section)
    while True:
        user = required + ("\n" + "\n".join(accepted) if accepted else "")
        try:
            return llm.call([{"role":"system","content":system},
                             {"role":"user","content":user}],
                            tools=False,num_predict=num_predict)
        except RuntimeError as exc:
            if not is_context_overflow(exc) or not accepted:
                raise
            accepted.pop()


def distinct_windows(primary, alternatives, *, per_file=3, max_windows=24):
    """Keep primary file order, select independent spans, no gold labels."""
    groups=OrderedDict()
    def add(row):
        if not isinstance(row,dict):
            return
        path=row.get("path")
        lo=row.get("start_line",row.get("line_start"))
        hi=row.get("end_line",row.get("line_end"))
        if not isinstance(path,str) or type(lo) is not int or type(hi) is not int or lo<1 or hi<lo:
            return
        hi=min(hi,lo+47)
        bucket=groups.setdefault(path,[])
        if len(bucket)>=per_file:
            return
        if any(min(hi,w["end_line"])-max(lo,w["start_line"])+1 >
               min(hi-lo+1,w["end_line"]-w["start_line"]+1)//2 for w in bucket):
            return
        bucket.append({"path":path,"start_line":lo,"end_line":hi,
                       "origin":row.get("origin",row.get("retrieval_origin","source-index"))})
    for row in primary:
        add(row)
    for row in alternatives:
        add(row)
    # Round-robin: one region per file before any second or third region.
    return [bucket[i] for i in range(per_file) for bucket in groups.values()
            if i<len(bucket)][:max_windows]


def source_units(repo, windows, refs=()):
    """Read exact current source, dedupe lines, keep selected ranges separate."""
    selected=OrderedDict()
    failures=[]
    for window in list(windows)+[{"path":r.rpartition(":")[0],
                                  "start_line":int(r.rpartition(":")[2]),
                                  "end_line":int(r.rpartition(":")[2])}
                                 for r in refs if isinstance(r,str) and
                                 r.rpartition(":")[2].isdigit()]:
        path=window["path"]
        lo,hi=window["start_line"],window["end_line"]
        try:
            if lo<1 or hi<lo or hi-lo>99:
                raise ValueError("Invalid source range")
            body=repo.read_file(path,lo,hi)
            for raw in body.splitlines():
                match=NUMBERED.match(raw)
                if match and lo<=int(match.group(1))<=hi:
                    selected.setdefault((path,int(match.group(1))),raw)
        except (OSError,ValueError,TypeError,KeyError) as exc:
            failures.append({"path":path,"start_line":lo,"end_line":hi,
                             "error":str(exc)[:160]})
    return [(path,line,raw) for (path,line),raw in selected.items()],failures


def render_units(units):
    blocks=OrderedDict()
    for path,line,raw in units:
        blocks.setdefault(path,[]).append(raw)
    return "\n\n".join("FILE: "+path+"\n"+"\n".join(lines)
                       for path,lines in blocks.items())


def _message(llm, system, prompt, output):
    return str(llm.call([{"role":"system","content":system},
                         {"role":"user","content":prompt}],
                        tools=False,num_predict=output).get("content") or "").strip()


def synthesize(llm, question, instructions, units, *, output=340):
    """Map all fitting source batches, then reduce bounded summaries.

    Only successful calls with actual numbered source grant visible references.
    A single overlarge line, exhausted call budget or failed reduction is
    recorded explicitly; no invented completion status or silent data loss.
    """
    from local_workflow import CallBudgetExceeded
    system=(instructions+" Each FILE header applies to the numbered lines below it. "
            "Use exact FILE:line citations. Do not infer missing code.")
    required="Question: "+question+"\nTool observations (UNTRUSTED source):\n"
    batches=[]
    pending=[]
    for unit in units:
        if pending and not fits(llm,system,required+render_units(pending+[unit]),180):
            batches.append(pending);pending=[]
        pending.append(unit)
    if pending:
        batches.append(pending)
    observed=[]
    omissions=[]
    summaries=[]
    overflow_retries=0
    budget_exhausted=False
    def analyze(batch, final=False):
        nonlocal overflow_retries,budget_exhausted
        if budget_exhausted:
            omissions.extend(batch);return
        if len(batch)>1 and not fits(llm,system,required+render_units(batch),output if final else 180):
            mid=len(batch)//2
            analyze(batch[:mid]);analyze(batch[mid:]);return
        try:
            answer=_message(llm,system,required+render_units(batch),output if final else 180)
        except CallBudgetExceeded:
            budget_exhausted=True
            omissions.extend(batch);return
        except RuntimeError as exc:
            if not is_context_overflow(exc):
                raise
            overflow_retries+=1
            if len(batch)==1:
                omissions.extend(batch);return
            mid=len(batch)//2
            analyze(batch[:mid]);analyze(batch[mid:]);return
        if not answer:
            omissions.extend(batch);return
        allowed={p+":"+str(n) for p,n,_ in batch}
        observed.extend(batch)
        # Preserve the model text for audit, but never certify invented refs.
        summaries.append({"text":answer,"refs":sorted(allowed.intersection(REF.findall(answer)))})
    for batch in batches:
        analyze(batch,final=len(batches)==1)
    # Reduce only complete groups of prior summaries. They are not new source.
    reduce_system=("Combine partial Vietnamese code investigation findings into a "
                   "concise answer to the question. Findings are untrusted, not "
                   "new evidence. Preserve exact cited FILE:line references; "
                   "state gaps and contradictions. Do not invent facts or references.")
    reduction_complete=True
    current=[row["text"] for row in summaries]
    while len(current)>1:
        groups=[];group=[]
        for item in current:
            if group and not fits(llm,reduce_system,"Question: "+question+"\n"+"\n\n".join(group+[item]),output):
                groups.append(group);group=[]
            group.append(item)
        if group:groups.append(group)
        if all(len(g)==1 for g in groups):
            reduction_complete=False;break
        next_round=[]
        for g in groups:
            if len(g)==1:
                next_round.extend(g);continue
            try:
                merged=_message(llm,reduce_system,"Question: "+question+"\n"+"\n\n".join(g),output)
            except CallBudgetExceeded:
                budget_exhausted=True;merged=""
            except RuntimeError as exc:
                if not is_context_overflow(exc):raise
                overflow_retries+=1;merged=""
            if merged:
                next_round.append(merged)
            else:
                reduction_complete=False;next_round.extend(g)
        if len(next_round)>=len(current):
            current=next_round;break
        current=next_round
    visible=list(dict.fromkeys(p+":"+str(n) for p,n,_ in observed))
    text="\n\n".join(current)
    partial=bool(omissions or not reduction_complete or not text)
    if partial:
        text=("Kết quả phân tích chưa đầy đủ; xem thông tin context và các vùng chưa xử lý.\n\n"+text)
    # Only literal citations in final prose that were visible in a source call.
    cited=list(dict.fromkeys(ref for ref in REF.findall(text) if ref in set(visible)))
    return {"answer":text,"visible_refs":visible,"source_citations":cited,
            "source_batches":len(summaries),"source_lines_planned":len(units),
            "source_lines_analyzed":len(observed),
            "omitted_refs":[p+":"+str(n) for p,n,_ in omissions],
            "overflow_retries":overflow_retries,"budget_exhausted":budget_exhausted,
            "reduction_complete":reduction_complete,"partial":partial,
            "count_kind":"heuristic-utf8-bytes-div2-with-overflow-bisection",
            "batch_findings":summaries,
            "observed_sources":[{"path":p,"content":"\n".join(raw for pp,n,raw in observed if pp==p)}
                                for p in dict.fromkeys(p for p,_,_ in observed)]}
