"""Bounded arithmetic proposed by an LLM, not execution of repository code.

The source-to-expression derivation remains unverified. Only the arithmetic
is checked deterministically; malformed expressions or citations fail closed.
"""
import ast
import operator
import re
from fractions import Fraction

_QUERY = re.compile(r"\b(?:what (?:number|numeric value)|calculate (?:the )?(?:result|value)|compute (?:the )?(?:result|value))\b", re.I)
_CITE = re.compile(r"(?<![\w/])([A-Za-z0-9_./-]+\.[A-Za-z0-9]+):(\d+)(?:-(\d+))?")
_LIMIT = 10**12

def is_numeric_question(question):
    return bool(_QUERY.search(question) and re.search(r"\b\d+\b",question))

def evaluate(expression):
    if not isinstance(expression,str) or len(expression)>300:
        raise ValueError("expression too long")
    tree=ast.parse(expression,mode="eval")
    if sum(1 for _ in ast.walk(tree))>64:
        raise ValueError("expression too complex")
    def bounded(v):
        if not isinstance(v,Fraction) or abs(v.numerator)>_LIMIT or v.denominator>_LIMIT:
            raise ValueError("arithmetic bound exceeded")
        return v
    ops={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,
         ast.Div:operator.truediv,ast.FloorDiv:lambda a,b:Fraction(a//b),
         ast.Mod:operator.mod}
    def visit(n):
        if isinstance(n,ast.Constant) and type(n.value) is int:
            return bounded(Fraction(n.value))
        if isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.UAdd,ast.USub)):
            return bounded(visit(n.operand)*(-1 if isinstance(n.op,ast.USub) else 1))
        if isinstance(n,ast.BinOp) and type(n.op) in ops:
            return bounded(ops[type(n.op)](visit(n.left),visit(n.right)))
        if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id in ("sum","min","max") and not n.keywords:
            args=n.args
            if len(args)==1 and isinstance(args[0],(ast.List,ast.Tuple)):
                args=args[0].elts
            if not 1<=len(args)<=16:
                raise ValueError("invalid aggregate")
            vals=[visit(a) for a in args]
            if n.func.id=="sum": return bounded(sum(vals,Fraction(0)))
            return bounded((min if n.func.id=="min" else max)(vals))
        raise ValueError("unsupported arithmetic syntax")
    if not isinstance(tree.body,(ast.BinOp,ast.Call)):
        raise ValueError("require an arithmetic derivation, not a guessed literal")
    return visit(tree.body)

def validate_calculation(answer, visible, evidence_ids=None):
    m=re.fullmatch(r"\s*CALC:\s*([^\r\n]+)\r?\nEVIDENCE:\s*([^\r\n]+)\s*",answer)
    if not m:
        raise ValueError("expected CALC and EVIDENCE lines")
    expression=m.group(1).strip()
    refs=set()
    evidence=m.group(2)
    # Resolve only exact IDs explicitly printed beside source lines. Unknown
    # IDs and bare numbers are errors, never guessed coordinates.
    if evidence_ids:
        tokens=re.split(r"[,;]\s*",evidence)
        translated=[]
        for token in tokens:
            token=token.strip()
            if re.fullmatch(r"E[0-9]+",token):
                if token not in evidence_ids:
                    raise ValueError("unknown evidence ID")
                token=evidence_ids[token]
            translated.append(token)
        evidence=", ".join(translated)
    for c in _CITE.finditer(evidence):
        lo,hi=int(c.group(2)),int(c.group(3) or c.group(2))
        if not 1<=lo<=hi or hi-lo>=100:
            raise ValueError("invalid citation span")
        refs.update(f"{c.group(1)}:{n}" for n in range(lo,hi+1))
    if not refs or not refs<=set(visible):
        raise ValueError("missing or unseen evidence")
    if re.sub(r"[\s,;]+","",_CITE.sub("",evidence)):
        raise ValueError("unexpected evidence content")
    value=evaluate(expression)
    return {"expression":expression,"value":str(value),"refs":sorted(refs),
            "arithmetic_verified":True,"source_entailment_verified":False}
