"""Experimental agent.py entrypoint using an indexed Qwen3 code embedding DB.

This wrapper preserves production agent.py, and is usable as benchmark/run.py
--agent argument. Its file-navigation hook changes only the v59 strategy;
legacy baseline and all source-evidence validation remain intact.

Set LOCAL_CODE_AGENT_EMBEDDING_DB or pass --semantic-db. The database is
required for investigate: no silent fallback to lexical retrieval.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import subprocess


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument('--semantic-db')
    options.add_argument('--semantic-mode',choices=('hybrid','dense','hybrid_symbol','hybrid_symbol_gated','hybrid_symbol_scoped'),
                         default=os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_MODE','hybrid'))
    options.add_argument('--semantic-model',
                         default=os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_MODEL',
                                                'qwen3-embedding:0.6b'))
    options.add_argument('--semantic-dimensions',type=int,
                         default=int(os.environ.get('LOCAL_CODE_AGENT_SEMANTIC_DIMENSIONS',
                                                    '1024')))
    options.add_argument('--compression-mode',
                         choices=('structure_mmr','llm_evidence_select',
                                  'structure_llm_summary','legacy','c2','c3','c4'),
                         default=os.environ.get('LOCAL_CODE_AGENT_COMPRESSION_MODE',
                                                'structure_mmr'))
    settings,remaining = options.parse_known_args(args)
    import agent
    if 'investigate' not in remaining:
        return agent.main(remaining)
    # Product defaults. Only explicit caller overrides may disable features
    # (for example, a controlled historical A/B run).
    feature_defaults=('LOCAL_CODE_AGENT_MULTIWINDOW_PREFETCH',
                      'LOCAL_CODE_AGENT_TREE_RETRIEVAL',
                      'LOCAL_CODE_AGENT_CONTEXT_PACKING',
                      'LOCAL_CODE_AGENT_CONTEXT_COMPACTION',
                      'LOCAL_CODE_AGENT_CLAIM_AUDIT',
                      'LOCAL_CODE_AGENT_VERSION_GUARD',
                      'LOCAL_CODE_AGENT_SEMANTIC_KNOWLEDGE',
                      'LOCAL_CODE_AGENT_KNOWLEDGE_FEEDBACK',
                      'LOCAL_CODE_AGENT_SEMANTIC_CITATION_REVIEW',
                      'LOCAL_CODE_AGENT_VERSIONED_INTELLIGENCE')
    database = settings.semantic_db or os.environ.get('LOCAL_CODE_AGENT_EMBEDDING_DB')
    if database is None:
        raise SystemExit('Embedding DB is required: --semantic-db or LOCAL_CODE_AGENT_EMBEDDING_DB')
    database = Path(database).expanduser().resolve()
    if '--project' not in remaining:
        raise SystemExit('Missing --project: required to verify or rebuild semantic index')
    project = Path(remaining[remaining.index('--project')+1]).expanduser().resolve()
    if database.is_dir() or database.suffix.lower() != '.sqlite':
        database = database / (project.name + '.sqlite')
    if not database.is_file():
        # Reconstruct from the source, never from benchmark gold labels.
        # semantic_retrieval.py also restores missing Code Intelligence first.
        output = Path('output/architecture')
        if '--out' in remaining:
            output = Path(remaining[remaining.index('--out')+1])
        intelligence = output.expanduser().resolve()/'middle-files'/'code_intelligence.sqlite'
        host = remaining[remaining.index('--host')+1] if '--host' in remaining else 'http://127.0.0.1:11434'
        cmd=[sys.executable,str(Path(__file__).resolve().parent/'semantic_retrieval.py'),
             'index','--project',str(project),
             '--intelligence-index',str(intelligence),'--db',str(database),
             '--model',settings.semantic_model,
             '--dimensions',str(settings.semantic_dimensions),'--host',host,
             '--batch-size','8']
        print('[Semantic] Missing embedding index: '+str(database),flush=True)
        print('[Semantic] Auto rebuilding. Requires Ollama and embedding model: '
              +settings.semantic_model,flush=True)
        try:
            subprocess.run(cmd,check=True)
        except (OSError,subprocess.CalledProcessError) as exc:
            raise SystemExit('Automatic semantic index recovery failed. '
                             'Check Ollama, installed embedding model, project '
                             'path and free disk space. Retry command: '
                             +subprocess.list2cmdline(cmd)) from exc
        if not database.is_file():
            raise SystemExit('Semantic index recovery completed without database: '
                             +str(database))

    from semantic_retrieval import (OllamaEmbedder, dense_search, hybrid_search,
                                    scoped_hybrid_search, source_file_role)
    from code_intelligence import search_file_candidates as original
    import code_intelligence
    import investigation_loop
    host = 'http://127.0.0.1:11434'
    if '--host' in remaining:
        host = remaining[remaining.index('--host')+1]
    embedder = OllamaEmbedder(settings.semantic_model,host,settings.semantic_dimensions)
    # Retain only paths returned by index-backed retrieval, not model-guessed paths.
    line_windows = {}
    dense_windows = {}
    multi_window=os.environ.get('LOCAL_CODE_AGENT_MULTIWINDOW_PREFETCH','1')=='1'

    def semantic_search(repo, query, limit=6, *, strategy='v59'):
        if strategy!='v59':
            return original(repo,query,limit=limit,strategy=strategy)
        if settings.semantic_mode=='dense':
            if multi_window:
                matches,windows=dense_search(repo,query,database,embedder,limit=limit,
                                             per_file=1,collect_windows_per_file=3)
                dense_windows[query]=windows
            else:
                matches=dense_search(repo,query,database,embedder,limit=limit,per_file=1)
            rows=[{'path':item['path'], 'path_score':round(item['similarity']*100,4),
                   'file_role':source_file_role(item['path']), 'citation':False,
                   'kind':'semantic-file-candidate',
                   'candidate_origin':'qwen3-embedding',
                   'line_hint':item['line_hint'],
                   'line_start':item['start_line'], 'line_end':item['end_line']}
                  for item in matches]
        elif settings.semantic_mode=='hybrid_symbol_scoped':
            rows=scoped_hybrid_search(repo,query,database,embedder,limit=limit,
                                      lexical_search=original)
        else:
            result=hybrid_search(repo,query,database,embedder,limit=limit,
                                 lexical_search=original,
                                 include_symbols=settings.semantic_mode.startswith('hybrid_symbol'),
                                 symbol_confidence_gate=(settings.semantic_mode=='hybrid_symbol_gated'),
                                 collect_windows_per_file=3 if multi_window else 0)
            if multi_window:
                rows,windows=result
                dense_windows[query]=windows
            else:
                rows=result
        for item in rows:
            if isinstance(item.get('line_hint'),int) and item.get('path') not in line_windows:
                line_windows[item['path']]=(int(item.get('line_start',item['line_hint'])),
                                            int(item.get('line_end',item['line_hint'])))
        return rows

    # The legacy search_file action requires lexical matches inside the file.
    # That misses the exact natural-language/paraphrase cases dense retrieval
    # is intended to rescue. Convert ONLY known indexed line hints into a
    # source read. The original read_source tool still validates the path and
    # produces numbered source evidence; these hints are not citations.
    original_validator=investigation_loop._validate_action
    def validate_with_embeddings(action):
        if (isinstance(action,dict) and action.get('tool')=='search_file'
                and not action.get('scope_full_file')):
            span=line_windows.get(action.get('path'))
            if span:
                start,end=span
                return original_validator({'tool':'read_source',
                                           'path':action['path'],
                                           'start_line':max(1,start-8),
                                           'end_line':min(start+99,end+8)})
        return original_validator(action)

    original_hooks={key:getattr(investigation_loop,key,None)
                    for key in ('_source_window_candidates','_evidence_prefetch')}
    code_intelligence.search_file_candidates=semantic_search
    investigation_loop._validate_action=validate_with_embeddings
    # Multi-window collection preserves the primary top-eight ranking.
    # It no longer compresses all selected source into one 3000-character JSON.
    # The investigation stage reads selected windows in context-sized batches.
    if os.environ.get('LOCAL_CODE_AGENT_PREFETCH','1')=='1':
        if multi_window and os.environ.get('LOCAL_CODE_AGENT_CONTEXT_PACKING','1')=='1':
            def source_windows(repo,candidates,question):
                from context_inference import distinct_windows
                # Eight primary and up to four planner-derived file leads.
                primary=list(candidates[:12])
                paths={row.get('path') for row in primary if isinstance(row,dict)}
                query=question[:700]
                windows=dense_windows.get(query)
                if windows is None:
                    # Scoped/legacy searches may not have retained windows.
                    # Ordinary hybrid and dense modes reuse the original scan.
                    _,windows=dense_search(repo,query,database,embedder,
                                          limit=8,per_file=1,collect_windows_per_file=3)
                    dense_windows[query]=windows
                alternatives=[window for row in primary if isinstance(row,dict)
                              for window in windows.get(row.get('path'),[])
                              if window.get('path') in paths]
                return distinct_windows(primary,alternatives,per_file=3,max_windows=36)
            investigation_loop._source_window_candidates=source_windows
        # Keep Structure-MMR (or the explicitly selected compression method)
        # for compact navigation hints. It is NOT the total source budget.
        from evidence_acquisition import acquire_evidence
        def prefetch(repo,candidates,question,*,max_chars=3000,limit=6,llm=None):
            return acquire_evidence(repo,candidates,question,max_chars=max_chars,
                                    limit=limit,mode=settings.compression_mode,llm=llm)
        investigation_loop._evidence_prefetch=prefetch
    # Defaults apply throughout this invocation, but do not leak into other
    # in-process consumers/tests or mutate the parent shell.
    added=[key for key in feature_defaults if key not in os.environ]
    for key in added:
        os.environ[key]='1'
    try:
        return agent.main(remaining)
    finally:
        for key in added:
            os.environ.pop(key,None)
        code_intelligence.search_file_candidates=original
        investigation_loop._validate_action=original_validator
        for key,previous in original_hooks.items():
            if previous is None:
                if hasattr(investigation_loop,key):delattr(investigation_loop,key)
            else:
                setattr(investigation_loop,key,previous)


if __name__=='__main__':
    sys.exit(main())
