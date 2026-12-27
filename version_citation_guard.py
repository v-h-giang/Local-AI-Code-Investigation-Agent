"""Version-aware source citation guard, independent of semantic entailment.

An old A file:line cannot verify a result about current B even when a path
and line still exist there. Ref validity requires the exact frozen source
bytes to match the currently investigated checkout.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from language_registry import physical_lines
from codebase import Repo
from source_versions import SourceVersionStore, _decode

REF = re.compile(r"^([^:\n]+):([0-9]+)$")


def audit_version_refs(repo: Repo, snapshot_id: int, refs: list[str], *,
                       version_db: str | Path | None = None) -> dict:
    store=SourceVersionStore(repo,version_db)
    valid=[]
    invalid=[]
    checked={}
    for ref in dict.fromkeys(refs):
        match=REF.fullmatch(ref) if isinstance(ref,str) else None
        if not match:
            invalid.append({"ref":ref,"reason":"invalid_ref_format"})
            continue
        path,line=match.group(1),int(match.group(2))
        if path not in checked:
            try:
                historical=store.read_raw(snapshot_id,path)
                live=repo._safe(path).read_bytes()
                count=len(physical_lines(_decode(historical)))
                reason=(None if hashlib.sha256(historical).digest()==hashlib.sha256(live).digest()
                        else "checkout_does_not_match_source_version")
                checked[path]=(reason,count)
            except (KeyError,ValueError,OSError,UnicodeError):
                checked[path]=("source_missing_or_disallowed",0)
        reason,count=checked[path]
        if reason:
            invalid.append({"ref":ref,"reason":reason})
        elif not 1<=line<=count:
            invalid.append({"ref":ref,"reason":"line_not_in_source_version"})
        else:
            valid.append(ref)
    return {"snapshot_id":snapshot_id,"valid_source_refs":valid,
            "rejected_source_refs":invalid,
            "all_version_bound":not invalid,
            "semantic_entailment_verified":False,
            "note":"A source coordinate is not proof the AI claim is correct."}
