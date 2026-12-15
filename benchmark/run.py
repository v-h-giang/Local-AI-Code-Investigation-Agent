"""Optional 30-case benchmark. All caches and reports live below benchmark/.

No production imports, patches, or source edits. Standard library only.
"""
from __future__ import annotations
import argparse
import ast
import csv
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = HERE / 'datasets' / 'benchmark_30.jsonl'
RESULTS = HERE / 'results'
CACHES = HERE / 'repositories'
REPOS = {
    'repocontextbench': ('microsoft/agent-framework', '47fa59f8e9d7b91e382834b42ecff45e22e2d890', 'agent-framework'),
    'stackrepoqa': ('jdbi/jdbi', '567155b46a00ac131fb51e2ffbce92ebe843a639', 'jdbi'),
}


def read_cases(path=DATA):
    cases = [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]
    ids = set()
    for item in cases:
        if not all(isinstance(item.get(k), str) and item[k] for k in ('id', 'suite', 'repo', 'commit', 'question')):
            raise ValueError('Case missing required string fields')
        if item['suite'] not in REPOS:
            raise ValueError('Unknown benchmark suite')
        repository, commit, _ = REPOS[item['suite']]
        if (item['repo'], item['commit']) != (repository, commit):
            raise ValueError('Dataset repository or commit differs from locked configuration')
        if item['id'] in ids:
            raise ValueError('Duplicate case ID')
        ids.add(item['id'])
    return cases


def check_run_id(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,90}', value) or value in ('.', '..'):
        raise ValueError('Invalid run ID')
    return value


def git(*args, cwd=None, timeout=1800):
    p = subprocess.run(['git', *args], cwd=cwd, text=True, capture_output=True,
                       encoding='utf-8', errors='replace', timeout=timeout)
    if p.returncode:
        raise RuntimeError('git failed: ' + p.stderr[-500:])
    return p.stdout.strip()


def ensure_repo(suite, preferred, fetch):
    slug, sha, folder = REPOS[suite]
    path = Path(preferred or (CACHES / folder)).expanduser().resolve()
    if not path.exists():
        if not fetch:
            raise RuntimeError('Source missing: ' + str(path) + '; use --fetch-repos')
        path.parent.mkdir(parents=True, exist_ok=True)
        git('clone', '--filter=blob:none', 'https://github.com/' + slug + '.git', str(path))
    if not (path / '.git').exists():
        raise RuntimeError('Not a Git checkout: ' + str(path))
    head = git('rev-parse', 'HEAD', cwd=path)
    if head != sha:
        if not fetch:
            raise RuntimeError('Wrong commit in ' + str(path) + ': ' + head + ', expected ' + sha)
        if git('status', '--porcelain', cwd=path):
            raise RuntimeError('Dirty checkout; refusing to overwrite: ' + str(path))
        git('fetch', '--depth', '1', 'origin', sha, cwd=path)
        git('checkout', '--detach', sha, cwd=path)
    if git('rev-parse', 'HEAD', cwd=path) != sha:
        raise RuntimeError('Frozen commit validation failed')
    return path



def configured_extensions(root=ROOT):
    """Read effective indexable extensions without importing production modules."""
    def values(file, variable):
        tree = ast.parse((Path(root) / file).read_text(encoding='utf-8'))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == variable for t in node.targets):
                    # The production scanners now use a centralized registry.
                    # Preserve static AST-only preflight: never import app modules.
                    if (variable in ('EXTENSIONS','CODE_EXTS')
                            and isinstance(node.value,ast.Name)
                            and node.value.id=='SOURCE_EXTENSIONS'):
                        registry=values('language_registry.py','LANGUAGE_EXTENSIONS')
                        return {ext for variants in registry.values() for ext in variants}
                    value = ast.literal_eval(node.value)
                    return value if isinstance(value,dict) else set(value)
        raise RuntimeError('Cannot find ' + variable + ' in ' + file)

    accessible = values('codebase.py', 'EXTENSIONS')
    scanned = values('architecture.py', 'CODE_EXTS')
    config_names = values('architecture.py', 'CONFIG_NAMES')
    return accessible, scanned, config_names


def preflight_report(cases, root=ROOT):
    """Report gold evidence unreachable through this version of intelligence indexing."""
    accessible, scanned, config_names = configured_extensions(root)
    count = supported = 0
    excluded = {}
    examples = []
    for case in cases:
        for evidence in case.get('gold_spans') or []:
            path = Path(evidence['path'])
            count += 1
            if path.suffix.lower() in accessible and (
                path.suffix.lower() in scanned or path.name in config_names
            ):
                supported += 1
            else:
                key = path.suffix.lower() or '<no-extension>'
                excluded[key] = excluded.get(key, 0) + 1
                if len(examples) < 4:
                    examples.append(evidence['path'])
    return {'selected_cases': len(cases), 'gold_spans_total': count,
            'gold_spans_indexable': supported,
            'gold_spans_unsupported': count - supported,
            'unsupported_extensions': dict(sorted(excluded.items())),
            'examples_unreachable': examples,
            'compatible': supported == count,
            'note': 'Computed from current codebase.EXTENSIONS and architecture._scan configuration; not a semantic quality assessment.'}


def child_environment():
    """Force the child's console and redirected pipe to UTF-8 on Windows."""
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    return env


def ensure_intelligence_index(suite, project, agent, run_dir, timeout=1800):
    """Index each frozen repository once; all files stay under benchmark/results."""
    folder = run_dir / '_prepared_indexes' / suite
    index = folder / 'middle-files' / 'code_intelligence.sqlite'
    if index.is_file():
        return index
    folder.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(agent), '--project', str(project),
               'intelligence', '--out', str(folder)]
    try:
        completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                                   encoding='utf-8', errors='replace',
                                   env=child_environment(), timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('Code intelligence indexing timed out for ' + suite) from error
    (folder / 'index_stdout.txt').write_text(completed.stdout, encoding='utf-8')
    (folder / 'index_stderr.txt').write_text(completed.stderr, encoding='utf-8')
    if completed.returncode or not index.is_file():
        raise RuntimeError('Code intelligence index failed for ' + suite + ': ' +
                           (completed.stderr or completed.stdout)[-1200:])
    return index


def ensure_semantic_embedding_index(project, intelligence_index, args, run_dir):
    """Rebuild a missing per-repository Dense index before launching a case.

    Existing embeddings are reused and never overwritten. Non-semantic agent
    runs do not require Ollama embeddings. No benchmark gold data is consulted.
    """
    agent_name=Path(args.agent or ROOT / ('semantic_agent.py' if args.mode=='ai' else 'agent.py')).name.lower()
    if agent_name!='semantic_agent.py' or args.mode=='non-ai':
        return None
    configured=os.environ.get('LOCAL_CODE_AGENT_EMBEDDING_DB')
    if configured:
        base=Path(configured).expanduser().resolve()
        if base.suffix.lower()=='.sqlite':
            destination=base
            expected=project.name+'.sqlite'
            if destination.name!=expected:
                raise RuntimeError('Semantic index path must match this benchmark repository: '
                                   +expected+'; got '+str(destination)
                                   +'. Set LOCAL_CODE_AGENT_EMBEDDING_DB to a DIRECTORY.')
        else:
            destination=base/(project.name+'.sqlite')
    else:
        destination=RESULTS/(project.name+'.sqlite')
        os.environ['LOCAL_CODE_AGENT_EMBEDDING_DB']=str(RESULTS.resolve())
    if destination.is_file():
        try:
            import sqlite3
            with closing(sqlite3.connect(destination.as_uri()+'?mode=ro',
                                         uri=True,timeout=2)) as db:
                metadata=dict(db.execute('SELECT key,value FROM meta'))
                db.execute('SELECT 1 FROM chunks LIMIT 1').fetchone()
            if metadata.get('root')!=str(project.resolve()):
                raise RuntimeError('Dense embedding DB belongs to a different project: '
                                   +str(destination)+'. Move/rename it and rebuild.')
            return destination
        except sqlite3.DatabaseError as exc:
            raise RuntimeError('Dense embedding SQLite is corrupt: '+str(destination)
                               +'. Preserve the file for inspection, then rename '
                               'it and rerun benchmark.') from exc
    destination.parent.mkdir(parents=True,exist_ok=True)
    command=[sys.executable,str(ROOT/'semantic_retrieval.py'),'index',
             '--project',str(project),'--intelligence-index',str(intelligence_index),
             '--db',str(destination),
             '--model',os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_MODEL','qwen3-embedding:0.6b'),
             '--dimensions',os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_DIMENSIONS','1024'),
             '--host',args.host,'--batch-size','8']
    print('[Benchmark] Missing Dense embedding index. Rebuilding: '+str(destination),flush=True)
    print('[Benchmark] Recovery command: '+subprocess.list2cmdline(command),flush=True)
    # Stream progress: rebuilding may take much longer than an individual case.
    completed=subprocess.run(command,cwd=ROOT,env=child_environment())
    if completed.returncode or not destination.is_file():
        raise RuntimeError('Dense index rebuilding failed. Verify Ollama is running, '
                           'model qwen3-embedding:0.6b is installed, and disk has '
                           'enough free space. Retry: '+subprocess.list2cmdline(command))
    return destination


def install_case_index(index, case_folder):
    """Private case index; avoids cross-case SQLite writes and shared output state."""
    destination = case_folder / 'middle-files' / 'code_intelligence.sqlite'
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.is_file():
        shutil.copy2(index, destination)
    return destination


def cleanup_case_index(case_folder):
    """Remove only the per-case COPY of the intelligence index.

    The shared _prepared_indexes index and separate embedding DB are never
    removed. Call only after run_case wrote its machine/runner records.
    """
    destination = case_folder / 'middle-files' / 'code_intelligence.sqlite'
    if destination.is_file():
        destination.unlink()


def valid_ref(project, ref):
    if not isinstance(ref, dict):
        return None
    path = str(ref.get('path') or '').replace('\\', '/')
    try:
        line = int(ref.get('line', 0))
    except (ValueError, TypeError):
        return None
    if not path or line < 1 or Path(path).is_absolute() or '..' in Path(path).parts:
        return None
    root = Path(project).resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return None
    try:
        with file.open(encoding='utf-8', errors='replace') as stream:
            if sum(1 for _ in stream) < line:
                return None
    except OSError:
        return None
    return path, line


def valid_candidate_file(project, path):
    """Validate a navigational file candidate without granting it line evidence."""
    if not isinstance(path, str) or not path or '\\' in path or ':' in path:
        return None
    root=Path(project).resolve()
    file=(root / path).resolve()
    if (Path(path).is_absolute() or '..' in Path(path).parts
            or not file.is_relative_to(root) or not file.is_file()):
        return None
    return path


def visible_tool_refs(project, investigation):
    """Count only real path:line locations retained in the model's tool history."""
    refs=set()
    if 'model_visible_refs' in investigation:
        for raw in investigation.get('model_visible_refs') or []:
            if isinstance(raw,str) and ':' in raw:
                path,_,line=raw.rpartition(':')
                validated=valid_ref(project,{'path':path,'line':line})
                if validated:
                    refs.add(validated)
        return refs
    for step in (investigation.get('steps') or []):
        if not isinstance(step,dict):
            continue
        observation=step.get('observation') or {}
        shown=(observation.get('visible_refs') or []) if isinstance(observation,dict) else []
        for raw in list(step.get('source_refs') or [])+list(shown):
            if not isinstance(raw,str) or ':' not in raw:
                continue
            path, _, line=raw.rpartition(':')
            validated=valid_ref(project,{'path':path,'line':line})
            if validated:
                refs.add(validated)
    return refs


def score_evidence(project, case, record):
    raw = record.get('evidence', [])
    raw = raw if isinstance(raw, list) else []
    rows = [x for x in raw if isinstance(x, dict) and x.get('provenance') == 'investigation']
    refs = [found for x in rows if (found := valid_ref(project, x))]
    gold = case.get('gold_spans') or []
    hits = sum(any(path == x['path'] and x['start_line'] <= ln <= x['end_line']
                   for path, ln in refs) for x in gold)
    gold_files = {x['path'] for x in gold}
    referenced_files = {path for path, _ in refs}
    file_hits = len(gold_files & referenced_files)
    investigation = record.get('investigation') or {}
    discovered=investigation.get('file_discovery') or {}
    candidates=(discovered.get('candidates') or [])[:8]
    candidate_files={path for item in candidates if isinstance(item,dict)
                     if (path:=valid_candidate_file(project,item.get('path')))}
    # V5.11: the first eight leads are deterministic; Qwen-derived secondary
    # candidates are appended AFTER them. Keep legacy @8 intact and report
    # AI-assisted discovery separately, so metrics are not conflated.
    all_leads=(discovered.get('candidates') or [])[:12]
    validated_leads={path for item in all_leads if isinstance(item,dict)
                     if (path:=valid_candidate_file(project,item.get('path')))}
    secondary_leads={path for item in all_leads if isinstance(item,dict)
                     and item.get('candidate_origin')=='qwen-plan-search'
                     if (path:=valid_candidate_file(project,item.get('path')))}
    observed_refs=visible_tool_refs(project,investigation)
    observed_files={path for path,_ in observed_refs}
    observed_spans=sum(any(path==span['path']
                       and span['start_line']<=line<=span['end_line']
                       for path,line in observed_refs) for span in gold)
    candidate_file_hits=len(candidate_files & gold_files)
    observed_file_hits=len(observed_files & gold_files)
    return {
        'evidence_items': len(rows), 'valid_evidence_items': len(refs),
        'citation_validity': round(len(refs) / len(rows), 4) if rows else None,
        'gold_spans': len(gold), 'gold_span_hits': hits,
        'gold_files': len(gold_files), 'gold_file_hits': file_hits,
        'candidate_files': len(candidate_files),
        'candidate_gold_file_hits': candidate_file_hits,
        'candidate_file_recall_at_8': round(candidate_file_hits / len(gold_files),4)
                                      if gold_files else None,
        'ai_assisted_candidate_gold_hits_at_12':len(validated_leads & gold_files),
        'ai_assisted_candidate_file_recall_at_12':
            round(len(validated_leads & gold_files)/len(gold_files),4) if gold_files else None,
        'qwen_secondary_candidates':len(secondary_leads),
        'qwen_secondary_gold_hits':len(secondary_leads & gold_files),
        'observed_gold_file_hits': observed_file_hits,
        'observed_file_recall': round(observed_file_hits / len(gold_files),4)
                                if gold_files else None,
        'observed_gold_span_hits': observed_spans,
        'observed_span_recall': round(observed_spans / len(gold),4) if gold else None,
        'gold_file_recall_proxy': round(file_hits / len(gold_files), 4) if gold_files else None,
        'gold_span_recall_proxy': round(hits / len(gold), 4) if gold else None,
    }


def load_machine(case_dir, stdout):
    match = re.search(r'^Technical JSON:\s*(.+)$', stdout, re.MULTILINE)
    if match:
        path = Path(match.group(1).strip().strip('"'))
        if path.is_file() and path.resolve().is_relative_to(case_dir.resolve()):
            return json.loads(path.read_text(encoding='utf-8'))
    matches = list((case_dir / 'middle-files' / 'investigations').glob('*.json'))
    if len(matches) == 1:
        return json.loads(matches[0].read_text(encoding='utf-8'))
    raise RuntimeError('No unique machine-readable investigation JSON found')



def machine_metrics(case, project, folder, stdout=''):
    """Consume a completed machine record, independent of the CLI's console exit."""
    machine = load_machine(folder, stdout)
    metrics = score_evidence(project, case, machine)
    investigation = machine.get('investigation') or {}
    metrics['answer_status'] = investigation.get('answer_status')
    metrics['answer_text'] = str(investigation.get('answer') or '')[:12000]
    metrics['machine_result_available'] = True
    discovery=investigation.get('file_discovery') or {}
    if 'source_scope_paths' in discovery:
        metrics['source_scope_files']=len(discovery['source_scope_paths'])
        metrics['secondary_scoped_files']=len(discovery.get('secondary_scoped_paths') or [])
    knowledge=(investigation.get('knowledge_tree_navigation') or {}).get('semantic_construction') or {}
    if knowledge:
        metrics['semantic_knowledge_enabled']=bool(knowledge.get('enabled'))
        metrics['semantic_knowledge_complete_files']=knowledge.get('complete_files',0)
        metrics['semantic_knowledge_llm_calls']=knowledge.get('llm_calls',0)
        metrics['semantic_knowledge_cache_hits']=knowledge.get('cache_hits',0)
        aggregate=knowledge.get('aggregation') or {}
        metrics['integrated_project_complete']=bool(aggregate.get('project_completed'))
        metrics['integrated_module_count']=aggregate.get('modules_completed',0)
        metrics['integrated_learned_files']=aggregate.get('files_learned',0)
        metrics['semantic_knowledge_source_lines']=sum(
            row.get('source_lines_semantic') or 0 for row in (knowledge.get('files') or {}).values())
    ctx=investigation.get('context_inference') or {}
    if ctx:
        metrics.update(context_partial=bool(ctx.get('partial')),
                       source_lines_planned=ctx.get('source_lines_planned'),
                       source_lines_analyzed=investigation.get('source_lines_analyzed'),
                       context_overflow_retries=ctx.get('overflow_retries'),
                       source_batches=ctx.get('source_batches'),
                       reduction_complete=ctx.get('reduction_complete'),
                       reduction_calls=ctx.get('reduction_calls'),
                       semantic_hint_batches=ctx.get('semantic_hint_batches',0),
                       semantic_hint_nodes_used=len(ctx.get('semantic_hint_nodes_used') or []),
                       aggregate_hint_nodes_used=len(ctx.get('aggregate_hint_nodes_used') or []))
    review=investigation.get('semantic_citation_review') or {}
    feedback=investigation.get('investigation_feedback') or {}
    metrics['semantic_claims_reviewed']=review.get('claims_reviewed',0)
    metrics['semantic_claims_not_reviewed']=review.get('claims_not_reviewed',0)
    metrics['semantic_claims_model_supported']=review.get('model_supported_count',0)
    metrics['historical_model_reviews']=len((feedback.get('paired_model_review') or {}).get('reviews') or [])
    metrics['llm_calls']=(investigation.get('workflow_usage') or {}).get('llm_calls')
    metrics['answer_correctness']=None
    return str(machine.get('status', 'unknown')), metrics


def recover_existing(case, project, folder, previous):
    """Reuse a saved machine record even when Windows console printing crashed."""
    previous = dict(previous)
    stdout_file = folder / 'stdout.txt'
    stdout = stdout_file.read_text(encoding='utf-8', errors='replace') if stdout_file.is_file() else ''
    try:
        status, metrics = machine_metrics(case, project, folder, stdout)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    previous.update(metrics)
    previous['status'] = status
    previous['recovered_from_machine'] = True
    if previous.get('exit_code') not in (0, None):
        previous['cli_warning'] = 'CLI exited nonzero; machine record was preserved'
    (folder / 'runner_record.json').write_text(
        json.dumps(previous, indent=2, ensure_ascii=False), encoding='utf-8')
    return previous


def run_case(case, project, agent, run_dir, args):
    folder = run_dir / case['id']
    folder.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(agent), '--project', str(project),
           '--model', args.model, '--host', args.host,
           '--num-ctx', str(getattr(args,'num_ctx',2048)),
           '--timeout', str(getattr(args, 'llm_timeout', 240)),
           'investigate', case['question'], '--out', str(folder),
           '--max-steps', str(args.max_steps), '--review-rounds',
           str(args.review_rounds if args.mode == 'ai' else 0),
           '--non-diagram', '--non-update-drawio', '--report-format', 'md']
    if args.mode == 'non-ai':
        cmd.append('--non-ai')
    else:
        cmd += ['--max-llm-calls', str(args.max_llm_calls)]
    started = time.perf_counter()
    stdout = stderr = ''
    returncode = None
    status = 'failed'
    metrics = {}
    try:
        # Redirected Python stdout on Japanese Windows may default to CP932.
        # Parent-side encoding='utf-8' alone does not set the CHILD encoding.
        env = child_environment()
        result = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True,
                                encoding='utf-8', errors='replace', timeout=args.timeout,
                                env=env)
        stdout, stderr, returncode = result.stdout, result.stderr, result.returncode
        try:
            status, metrics = machine_metrics(case, project, folder, stdout)
            if returncode:
                metrics['cli_warning'] = ('CLI exited with ' + str(returncode) +
                                         ' after writing a machine record')
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            metrics = {'machine_result_available': False,
                       'error': type(exc).__name__ + ': ' + str(exc)[:500]}
            if returncode:
                metrics['error'] = ('agent exited with ' + str(returncode) +
                                    '; ' + metrics['error'])
            if stderr:
                metrics['stderr_tail'] = stderr[-1500:]
    except subprocess.TimeoutExpired as exc:
        def as_text(value):
            return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else (value or '')
        stdout, stderr = as_text(exc.stdout), as_text(exc.stderr)
        status, metrics = 'timeout', {'machine_result_available': False,
                                      'error': 'CLI timeout after ' + str(args.timeout) + 's'}
        if stderr:
            metrics['stderr_tail'] = stderr[-1500:]
    except Exception as exc:
        metrics = {'machine_result_available': False,
                   'error': type(exc).__name__ + ': ' + str(exc)[:500]}
    record = {'id': case['id'], 'suite': case['suite'], 'repo': case['repo'],
              'mode': args.mode, 'status': status, 'exit_code': returncode,
              'elapsed_seconds': round(time.perf_counter() - started, 3), **metrics}
    (folder / 'runner_record.json').write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding='utf-8')
    (folder / 'stdout.txt').write_text(stdout[-300000:], encoding='utf-8')
    (folder / 'stderr.txt').write_text(stderr[-300000:], encoding='utf-8')
    return record


def save_report(run_dir, records, args, selected_count, cases=None):
    records = sorted(records, key=lambda x: x['id'])
    times = [x['elapsed_seconds'] for x in records]
    validity = [x['citation_validity'] for x in records if x.get('citation_validity') is not None]
    # Use ALL selected questions for the all-case denominator, even when a CLI
    # fails before machine JSON is written. Preserve a separate successful-case
    # rate for diagnosing retrieval independently from execution failures.
    successful_records = [x for x in records if x.get('exit_code') == 0
                          and x.get('machine_result_available', False)]
    successful_gold = sum(x.get('gold_spans', 0) for x in successful_records)
    successful_hits = sum(x.get('gold_span_hits', 0) for x in successful_records)
    successful_files = sum(x.get('gold_files', 0) for x in successful_records)
    successful_file_hits = sum(x.get('gold_file_hits', 0) for x in successful_records)
    if cases is not None:
        gold = sum(len(x.get('gold_spans') or []) for x in cases)
        files_total = sum(len({span['path'] for span in (x.get('gold_spans') or [])})
                          for x in cases)
    else:
        gold = sum(x.get('gold_spans', 0) for x in records)
        files_total = sum(x.get('gold_files', 0) for x in records)
    hits = sum(x.get('gold_span_hits', 0) for x in records)
    files_hit = sum(x.get('gold_file_hits', 0) for x in records)
    candidate_hits = sum(x.get('candidate_gold_file_hits',0) for x in records)
    assisted_hits = sum(x.get('ai_assisted_candidate_gold_hits_at_12',0) for x in records)
    secondary_hits = sum(x.get('qwen_secondary_gold_hits',0) for x in records)
    secondary_paths = sum(x.get('qwen_secondary_candidates',0) for x in records)
    observed_file_hits = sum(x.get('observed_gold_file_hits',0) for x in records)
    observed_span_hits = sum(x.get('observed_gold_span_hits',0) for x in records)
    # A saved JSON is evidence of execution, not of a successful CLI call.
    failed = sum(x.get('exit_code') != 0 or not x.get('machine_result_available', False)
                 for x in records)
    missing = max(0, selected_count - len(records))
    with_evidence = sum((x.get('valid_evidence_items') or 0) > 0 for x in records)
    summary = {'suite': args.suite, 'mode': args.mode, 'selected_cases': selected_count,
               'recorded_cases': len(records),
               'successful_cli_calls': sum(x.get('exit_code') == 0 for x in records),
               'cli_nonzero_exits': sum(x.get('exit_code') not in (0, None) for x in records),
               'recovered_machine_records': sum(x.get('recovered_from_machine', False) for x in records),
               'machine_results_available': sum(x.get('machine_result_available', False) for x in records),
               'insufficient_evidence_cases': sum(x.get('status') == 'insufficient-evidence' for x in records),
               'partial_context_cases':sum(bool(x.get('context_partial')) for x in records),
               'source_lines_planned':sum(x.get('source_lines_planned') or 0 for x in records),
               'source_lines_analyzed':sum(x.get('source_lines_analyzed') or 0 for x in records),
               'context_overflow_retries':sum(x.get('context_overflow_retries') or 0 for x in records),
               'source_batches':sum(x.get('source_batches') or 0 for x in records),
               'source_scope_files':sum(x.get('source_scope_files') or 0 for x in records),
               'secondary_scoped_files':sum(x.get('secondary_scoped_files') or 0 for x in records),
               'reduction_completed_cases':sum(x.get('reduction_complete') is True for x in records),
               'reduction_calls':sum(x.get('reduction_calls') or 0 for x in records),
               'semantic_knowledge_measured_cases':sum('semantic_knowledge_enabled' in x for x in records),
               'semantic_knowledge_complete_files':sum(x.get('semantic_knowledge_complete_files') or 0 for x in records),
               'semantic_knowledge_llm_calls':sum(x.get('semantic_knowledge_llm_calls') or 0 for x in records),
               'semantic_knowledge_cache_hits':sum(x.get('semantic_knowledge_cache_hits') or 0 for x in records),
               'semantic_knowledge_source_lines':sum(x.get('semantic_knowledge_source_lines') or 0 for x in records),
               'semantic_hint_batches':sum(x.get('semantic_hint_batches') or 0 for x in records),
               'semantic_hint_nodes_used':sum(x.get('semantic_hint_nodes_used') or 0 for x in records),
               'aggregate_hint_nodes_used':sum(x.get('aggregate_hint_nodes_used') or 0 for x in records),
               'integrated_project_completed_cases':sum(bool(x.get('integrated_project_complete')) for x in records),
               'integrated_module_count':sum(x.get('integrated_module_count') or 0 for x in records),
               'semantic_claims_reviewed':sum(x.get('semantic_claims_reviewed') or 0 for x in records),
               'semantic_claims_not_reviewed':sum(x.get('semantic_claims_not_reviewed') or 0 for x in records),
               'historical_model_reviews':sum(x.get('historical_model_reviews') or 0 for x in records),
               'llm_calls_reported_cases':sum(x.get('llm_calls') is not None for x in records),
               'llm_calls_total_reported':sum(x.get('llm_calls') or 0 for x in records),
               'answer_correctness':None,
               'cases_with_valid_evidence': with_evidence,
               'failed_or_timed_out': failed + missing,
               'elapsed_seconds_total': round(sum(times), 3),
               'median_seconds': round(statistics.median(times), 3) if times else None,
               'mean_citation_validity': round(statistics.mean(validity), 4) if validity else None,
               'gold_spans_selected': gold,
               'gold_span_hits': hits,
               'gold_spans_successful_cases': successful_gold,
               'gold_span_recall_proxy': round(hits / gold, 4) if gold and with_evidence else None,
               'successful_case_gold_span_recall_proxy':
                   round(successful_hits / successful_gold, 4)
                   if successful_gold and successful_hits is not None and with_evidence else None,
               'gold_file_recall_proxy': round(files_hit / files_total, 4) if files_total and with_evidence else None,
               'candidate_file_recall_at_8': round(candidate_hits / files_total, 4)
                                             if files_total else None,
               'ai_assisted_candidate_file_recall_at_12':
                   round(assisted_hits / files_total,4) if files_total else None,
               'qwen_secondary_candidates': secondary_paths,
               'qwen_secondary_gold_hits': secondary_hits,
               'observed_file_recall': round(observed_file_hits / files_total, 4)
                                       if files_total else None,
               'observed_span_recall': round(observed_span_hits / gold, 4) if gold else None,
               'successful_case_gold_file_recall_proxy':
                   round(successful_file_hits / successful_files, 4)
                   if successful_files and with_evidence else None,
               'note': 'Machine JSON recovery is not CLI success. No citation means unscored evidence, not a verified zero answer-accuracy score.'}
    (run_dir / 'results.json').write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding='utf-8')
    (run_dir / 'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
    # Keep one review row for every selected question, even after a failed
    # subprocess. Preserve any grading already entered by the reviewer.
    csvfile = run_dir / 'review_template.csv'
    existing = {}
    if csvfile.is_file():
        with csvfile.open(newline='', encoding='utf-8-sig') as file:
            existing = {row['id']: row for row in csv.DictReader(file) if row.get('id')}
    review_cases = cases if cases is not None else records
    with csvfile.open('w', newline='', encoding='utf-8-sig') as file:
        w = csv.writer(file)
        w.writerow(['id', 'suite', 'correctness_0_to_4', 'grounded_yes_no', 'notes'])
        for case in review_cases:
            old = existing.get(case['id'], {})
            w.writerow([case['id'], case['suite'], old.get('correctness_0_to_4',''),
                        old.get('grounded_yes_no',''), old.get('notes','')])
    return summary


def main(argv=None):
    p = argparse.ArgumentParser(description='Standalone optional benchmark runner')
    p.add_argument('--list', action='store_true')
    p.add_argument('--preflight', action='store_true',
                   help='Inspect dataset language coverage without running Git, indexer or Qwen')
    p.add_argument('--allow-unsupported', action='store_true',
                   help='Explicitly allow unsupported evidence formats (results are not comparable)')
    p.add_argument('--suite', choices=['all', 'repocontextbench', 'stackrepoqa'], default='all')
    p.add_argument('--mode', choices=['ai', 'non-ai'], default='ai')
    p.add_argument('--limit', type=int)
    p.add_argument('--case-id', action='append', default=[],
                   help='Select exact benchmark question IDs; repeat to select multiple')
    p.add_argument('--fetch-repos', action='store_true')
    p.add_argument('--repocontextbench-path', type=Path)
    p.add_argument('--stackrepoqa-path', type=Path)
    p.add_argument('--agent',type=Path,default=None,
                   help='AI default: semantic_agent.py; non-AI default: agent.py. Explicit agent.py selects lexical baseline.')
    p.add_argument('--model', default='nemotron-3.5-bolt:e4b')
    p.add_argument('--host', default='http://127.0.0.1:11434')
    p.add_argument('--num-ctx', type=int, default=2048,
                   help='Ollama context tokens per investigation (default 2048)')
    p.add_argument('--max-steps', type=int, default=4)
    p.add_argument('--review-rounds', type=int, default=1)
    p.add_argument('--max-llm-calls', type=int, default=80)
    p.add_argument('--timeout', type=int, default=1800,
                   help='Maximum subprocess runtime per benchmark case (seconds)')
    p.add_argument('--llm-timeout', type=int, default=240,
                   help='HTTP timeout for EACH Ollama /api/chat request (seconds; agent default 240)')
    p.add_argument('--run-id', default='baseline')
    p.add_argument('--keep-case-index', action='store_true',
                   help='Keep a private SQLite copy for each case (uses much more disk); '
                        'default deletes per-case copies after cases finish')
    p.add_argument('--resume', action='store_true')
    p.add_argument('--retry-failed', action='store_true',
                   help='With --resume, rerun only failed cases lacking recoverable machine JSON')
    args = p.parse_args(argv)
    if args.model.strip().lower() == 'qwen3:8b':
        p.error('qwen3:8b is retired. Use Nemotron (default) or qwen3:4b.')
    if args.num_ctx < 512:
        p.error('--num-ctx must be >= 512')
    if args.llm_timeout < 1 or args.timeout < 1:
        p.error('--llm-timeout and --timeout must be positive seconds')
    cases = [c for c in read_cases() if args.suite == 'all' or c['suite'] == args.suite]
    if args.case_id:
        wanted=set(args.case_id)
        known={case['id'] for case in cases}
        unknown=wanted-known
        if unknown:
            p.error('Unknown case IDs in selected suite: ' + ', '.join(sorted(unknown)))
        cases=[case for case in cases if case['id'] in wanted]
    if args.limit is not None:
        if args.limit < 1:
            p.error('--limit must be positive')
        cases = cases[:args.limit]
    if args.retry_failed and not args.resume:
        p.error('--retry-failed requires --resume')
    if args.preflight:
        print(json.dumps(preflight_report(cases), indent=2, ensure_ascii=False))
        return 0
    if args.list:
        for c in cases:
            print(c['id'], '[' + c['suite'] + ']', c['question'].splitlines()[0][:160])
        print('Total:', len(cases))
        return 0
    try:
        check_run_id(args.run_id)
    except ValueError as exc:
        p.error(str(exc))
    agent = (args.agent or ROOT / ('semantic_agent.py' if args.mode=='ai' else 'agent.py')).expanduser().resolve()
    if not agent.is_file():
        p.error('Agent CLI not found: ' + str(agent))
    run_dir = RESULTS / args.run_id
    if run_dir.exists() and not args.resume:
        p.error('Run exists; change --run-id or provide --resume')
    coverage = preflight_report(cases)
    # Existing --resume records are safe to inspect without extending the run.
    # Prevent *new* AI experiments from using unsearchable source languages.
    if not args.resume and not coverage['compatible'] and not args.allow_unsupported:
        p.error('Dataset incompatible with current Code Intelligence index: ' +
                str(coverage['gold_spans_unsupported']) + '/' +
                str(coverage['gold_spans_total']) +
                ' gold spans cannot be searched. Run --preflight, or choose a supported suite.')
    projects = {}
    for suite in dict.fromkeys(c['suite'] for c in cases):
        projects[suite] = ensure_repo(suite, getattr(args, suite + '_path'), args.fetch_repos)
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        agent_commit=git('rev-parse','HEAD',cwd=ROOT,timeout=10)
        agent_dirty=bool(git('status','--porcelain','--untracked-files=no',cwd=ROOT,timeout=10))
    except (RuntimeError,OSError,subprocess.TimeoutExpired):
        agent_commit=None
        agent_dirty=None
    configuration = {'suite': args.suite, 'mode': args.mode, 'model': args.model, 'host': args.host, 'num_ctx': args.num_ctx,
                     'agent':agent.name,'agent_git_commit':agent_commit,'agent_dirty':agent_dirty,
                     'max_steps':args.max_steps,'review_rounds':args.review_rounds,
                     'max_llm_calls':args.max_llm_calls,'timeout':args.timeout,'llm_timeout':args.llm_timeout,
                     'context_packing':os.environ.get('LOCAL_CODE_AGENT_CONTEXT_PACKING','1'),
                     'evidence_metrics_version':'model-visible-and-final-citations-v2',
                     'repository_commits': {suite: REPOS[suite][1] for suite in projects}}
    # Persist retrieval/compression settings so runs cannot silently mix modes.
    # Historical run configs lack this section: allow resuming their already
    # recorded cases, but do not misrepresent them as newly audited configs.
    if agent.name.lower()=='semantic_agent.py':
        configuration['semantic_settings'] = {
            'retrieval_mode':os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_MODE','hybrid'),
            'compression_mode':os.environ.get('LOCAL_CODE_AGENT_COMPRESSION_MODE','structure_mmr'),
            'prefetch':os.environ.get('LOCAL_CODE_AGENT_PREFETCH','1'),
            'embedding_model':os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_MODEL','qwen3-embedding:0.6b'),
            'embedding_dimensions':os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_DIMENSIONS','1024'),
            'context_compaction':os.environ.get('LOCAL_CODE_AGENT_CONTEXT_COMPACTION','1'),
            'claim_audit':os.environ.get('LOCAL_CODE_AGENT_CLAIM_AUDIT','1'),
            'multiwindow':os.environ.get('LOCAL_CODE_AGENT_MULTIWINDOW_PREFETCH','1'),
            'hierarchical_retrieval':os.environ.get('LOCAL_CODE_AGENT_TREE_RETRIEVAL','1'),
            'primary_and_planner_scope_max_files':12,
            'additional_tree_scope_max_files':4,
            'semantic_knowledge':os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_KNOWLEDGE','1'),
            'semantic_knowledge_max_calls':os.environ.get('LOCAL_CODE_AGENT_T3_MAX_CALLS','16'),
            'knowledge_feedback':os.environ.get('LOCAL_CODE_AGENT_KNOWLEDGE_FEEDBACK','1'),
            'semantic_citation_review':os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_CITATION_REVIEW','1'),
            'versioned_intelligence':os.environ.get('LOCAL_CODE_AGENT_VERSIONED_INTELLIGENCE','1'),
            'version_guard':os.environ.get('LOCAL_CODE_AGENT_VERSION_GUARD','0')}
    cfgfile = run_dir / 'run_config.json'
    if cfgfile.is_file():
        previous_config=json.loads(cfgfile.read_text(encoding='utf-8'))
        if ('semantic_settings' not in previous_config
                and 'semantic_settings' in configuration):
            # Older semantic runs: no config fingerprint was recorded.
            # Keep them resumable, but print the uncertainty explicitly.
            basic=dict(configuration)
            basic.pop('semantic_settings',None)
            if previous_config!=basic:
                p.error('Cannot resume with changed run configuration')
            print('[Benchmark] WARNING: existing run lacks a recorded semantic '
                  'configuration. Confirm settings match original run.',flush=True)
        elif previous_config!=configuration:
            p.error('Cannot resume a run with changed model, retrieval, '
                    'compression, prefetch or repository commit')
    else:
        cfgfile.write_text(json.dumps(configuration, indent=2), encoding='utf-8')
    records = {}
    for case in cases:
        old = run_dir / case['id'] / 'runner_record.json'
        if args.resume and old.is_file():
            previous = json.loads(old.read_text(encoding='utf-8'))
            if not previous.get('machine_result_available'):
                recovered = recover_existing(case, projects[case['suite']], old.parent, previous)
                if recovered:
                    records[case['id']] = recovered
                    print(case['id'], 'recovered machine JSON; no AI rerun', flush=True)
                    continue
            if previous.get('machine_result_available') or not args.retry_failed:
                records[case['id']] = previous
                if not previous.get('machine_result_available'):
                    print(case['id'], 'previous failure; inspect stderr.txt or use --retry-failed', flush=True)
                continue
        if not coverage['compatible'] and not args.allow_unsupported:
            p.error('Cannot execute unsearchable benchmark cases. Use --preflight; ' +
                    'enable --allow-unsupported only for a diagnostic run.')
        suite_index = ensure_intelligence_index(case['suite'], projects[case['suite']],
                                                agent, run_dir, timeout=args.timeout)
        ensure_semantic_embedding_index(projects[case['suite']],suite_index,args,run_dir)
        install_case_index(suite_index, run_dir / case['id'])
        result = run_case(case, projects[case['suite']], agent, run_dir, args)
        # run_case persists runner_record.json, stdout and stderr before return.
        # Deleting the private copy does not affect frozen source or indexes.
        if not args.keep_case_index:
            cleanup_case_index(run_dir / case['id'])
        records[case['id']] = result
        save_report(run_dir, list(records.values()), args, len(cases), cases=cases)
        detail = result.get('error') or result.get('cli_warning') or ''
        print(case['id'], result['status'], result['elapsed_seconds'], 'seconds',
              detail[:200], flush=True)
    summary = save_report(run_dir, list(records.values()), args, len(cases), cases=cases)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['failed_or_timed_out'] == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
