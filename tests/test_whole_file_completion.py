"""T06/T07 regressions. Recorder output checks structure, never semantic quality."""
from contextlib import closing
import re
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from code_intelligence import build_intelligence
from hierarchical_knowledge import build_snapshot_tree
from knowledge_cli import learn_files
from knowledge_investigation import enrich_candidate_knowledge
from knowledge_semantics import RETRY_SYSTEM, staged_segments, summarize_unit
from model_context_budget import ModelContextBudget
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_partitions import partition_source_text, semantic_snapshot_structure, documentation_only_identifiers


class Recorder:
    num_ctx = 2048
    model = "recorder"

    def __init__(self, padding=0):
        self.prompts = []
        self.padding = padding

    def call(self, messages, **options):
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        return {"content":f"result_{len(self.prompts):03d} " + "x"*self.padding,
                "_done_reason":"stop"}


class WholeFileCompletion(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "src"
        self.root.mkdir()
        self.repo = Repo(self.root)
        self.db = self.root.parent / "knowledge.sqlite"
        self.tree = RepositoryKnowledgeTree(self.repo,self.db)
        self.store = self.tree.store
        self.model = Recorder()
        self.budget = ModelContextBudget(num_ctx=2048,num_predict=180,safety_tokens=192)
        digest = patch("knowledge_semantics.model_identity", return_value="model@digest")
        digest.start()
        self.addCleanup(digest.stop)

    def capture(self, path, source, **options):
        (self.root/path).write_bytes(source.encode("utf-8"))
        return self.store.capture(**options)

    def build(self, sid, path, calls=40, **options):
        return build_snapshot_tree(self.repo,sid,version_db=self.db,paths=[path],
                   revision="test-strict",llm=self.model,model_identity="model@digest",
                   require_complete=True,max_lines=8,context_budget=self.budget,
                   max_llm_calls=calls,**options)

    def test_control_characters_are_not_physical_line_breaks(self):
        text = "select 'x\u2028y';\r\n\fselect 2;\r\n\r\nselect 3;\r"
        sid = self.capture("logic.sql", text)
        parts, _ = semantic_snapshot_structure(self.store,sid,"logic.sql")
        self.assertEqual(parts[0].source_text,"select 'x\u2028y';\n\fselect 2;\n\nselect 3;")
        self.assertIn("4 | select 3;", self.store.read_lines(sid,"logic.sql",1,4))
        report = learn_files(self.tree,sid,["logic.sql"],self.model)
        self.assertTrue(report["complete"],report)
        self.assertEqual(report["rounds"][0]["files"]["logic.sql"]["source_lines_total"],4)
        self.assertIn("\u2028",self.model.prompts[0])

    def test_identical_ranges_crossing_hints_and_unrecognized_syntax(self):
        path = "notes.sql"
        src = "\r\n".join(["-- row","", "x", "same", "same", "y", "", "last"])+"\r\n"
        sid = self.capture(path,src)
        self.store.record_index(sid,path,[
            {"entry_id":key,"name":key,"kind":"function","start_line":lo,"end_line":hi}
            for key,lo,hi in [("a",2,5),("b",2,5),("c",4,7)]])
        parts, groups = semantic_snapshot_structure(self.store,sid,path)
        self.assertEqual([(g["start_line"],g["end_line"]) for g in groups],[(2,5)])
        self.assertEqual([line for part in parts for line in part.source_text.split("\n")],
                         src.splitlines())
        self.assertTrue(self.build(sid,path)["semantic_complete"])
        self.assertEqual(self.store.read_raw(sid,path),src.encode())

    def test_decorators_and_nested_scopes_use_immediate_child_summaries(self):
        src = ("# module\nclass Task:\n    @handler\n    async def run(self):\n"
               "        def inner():\n            return 4\n        return inner()\n"
               "    def other(self): return 7\n# tail\n")
        sid = self.capture("logic.py",src)
        result = self.build(sid,"logic.py")
        self.assertTrue(result["semantic_complete"],result)
        with closing(sqlite3.connect(self.db)) as con:
            rows = con.execute("""SELECT node_kind,start_line,end_line,summary
                FROM knowledge_tree_nodes WHERE node_kind IN ('function','class','file')""").fetchall()
        facts = {(k,a,b):s for k,a,b,s in rows}
        method = facts["function",3,7]
        outer = facts["class",2,8]
        prompts = self.model.prompts
        class_prompt = next(p for p in prompts if p.startswith("Summarize logic.py class"))
        self.assertIn(method,class_prompt)
        self.assertNotIn(facts["function",5,6],class_prompt)
        self.assertIn(outer,prompts[-1])
        self.assertNotIn(method,prompts[-1])
        self.assertEqual([int(n) for p in prompts for n in re.findall(r"(?m)^(\d+) \| ",p)],
                         list(range(1,10)))

    def test_fortran_paired_nested_scopes_and_ambiguous_end_fallback(self):
        src = ("program calc\ncontains\npure real(8) function total(x)\n"
               "total=sum(x)\nend function TOTAL\nend program calc\n"
               "subroutine other()\nend subroutine wrong\n")
        sid = self.capture("test.f90",src)
        parts,groups = semantic_snapshot_structure(self.store,sid,"test.f90")
        self.assertEqual([(g["name"],g["start_line"],g["end_line"]) for g in groups],
                         [("calc",1,6),("total",3,5)])
        self.assertEqual(parts[-1].end_line,8)
        self.assertTrue(self.build(sid,"test.f90")["semantic_complete"])

    def test_lexical_enrichment_preserves_parser_ranges(self):
        for ext in ("java","cs"):
            path = f"Calc.{ext}"
            self.capture(path,"public class Calc {\n public int sum() {\n  return 1;\n }\n}\n")
        with patch("code_intelligence._ast_symbols",return_value=[
                ("class","Calc",1,5),("method","sum",2,4)]):
            index = build_intelligence(self.repo,self.root.parent/"index",verbose=False)
        with closing(sqlite3.connect(index["index"])) as con:
            spans = con.execute("SELECT path,name,line,end_line FROM symbols").fetchall()
        for ext in ("java","cs"):
            self.assertIn((f"Calc.{ext}","Calc",1,5),spans)
            self.assertIn((f"Calc.{ext}","sum",2,4),spans)

    def test_no_source_gaps_after_parser_failure_or_nested_repeated_names(self):
        path = "bad.py"
        src = "not valid (\n"+"word\n"*50+"\n"
        sid = self.capture(path,src)
        parts,groups = semantic_snapshot_structure(self.store,sid,path,max_lines=8)
        self.assertEqual(groups,[])
        self.assertEqual(parts[-1].end_line,52)
        parts = partition_source_text(path,sid,src,index_entries=[
            {"name":"repeat","start_line":lo,"end_line":hi} for lo,hi in [(2,19),(4,7)]])
        self.assertEqual(parts[-2].symbol_hints,("repeat",))
        self.assertEqual(parts[-1].symbol_hints,())

    def test_unicode_column_coverage_resume_and_no_partial_staging(self):
        data = "前置き" + " Xá🙂\t"*1200 + "END"
        sid = self.capture("query.sql",data+"\n")
        first = self.build(sid,"query.sql",calls=2)
        self.assertFalse(first["semantic_complete"])
        self.assertEqual(first["source_lines_semantic"],0)
        self.assertFalse(staged_segments(self.db,sid,"test-strict","query.sql"))
        final = self.build(sid,"query.sql")
        self.assertTrue(final["semantic_complete"],final)
        self.assertGreaterEqual(final["semantic_cache_hits"],2)
        fragments = []
        for prompt in self.model.prompts:
            heading,body = prompt.split("\n",1)
            span = re.search(r"line 1 columns (\d+)-(\d+)/(\d+)",heading)
            if span:
                a,b,n = map(int,span.groups())
                self.assertEqual(n,len(data))
                self.assertEqual(a,1+sum(map(len,fragments)))
                self.assertEqual(data[a-1:b],body)
                fragments.append(body)
        self.assertEqual("".join(fragments),data)
        self.assertEqual(final["semantic_fragments"],len(fragments))
        self.assertEqual(final["source_lines_semantic"],1)
        self.assertEqual(self.build(sid,"query.sql",1)["llm_calls"],0)

    def test_server_overflow_one_call_rounds_make_progress(self):
        data = "ABC"*150
        sid = self.capture("logic.sql",data)
        original = self.model.call
        def limited(messages,**kwargs):
            if "1 | ABC" in messages[-1]["content"]:
                raise RuntimeError("Ollama HTTP 400 prompt exceeds available context")
            return original(messages,**kwargs)
        with patch.object(self.model,"call",side_effect=limited):
            first = self.build(sid,"logic.sql",calls=1)
            self.assertFalse(first["semantic_complete"])
            second = self.build(sid,"logic.sql",calls=1)
            self.assertTrue(second["semantic_complete"],second)
        self.assertIn(data,self.model.prompts[0])

    def test_hard_budget_child_reduction_and_manifest(self):
        self.model = Recorder(275)
        sid = self.capture("logic.sql","select 1;\n"*360)
        result = self.build(sid,"logic.sql",calls=100)
        self.assertTrue(result["semantic_complete"],result)
        self.assertGreater(result["semantic_reduction_nodes"],2)
        with closing(sqlite3.connect(self.db)) as con:
            for node,a,b in con.execute("SELECT node_id,start_line,end_line FROM knowledge_tree_nodes WHERE node_kind='group'"):
                children = self.tree.children(node)
                self.assertGreater(len(children),1)
                self.assertEqual([n for c in children for n in range(c["start_line"],c["end_line"]+1)],
                                 list(range(a,b+1)))
        self.assertEqual(self.build(sid,"logic.sql",calls=1)["nodes_reused"],result["nodes_created"])

    def test_truncation_on_last_call_resumes_with_short_instruction(self):
        sid = self.capture("x.sql","select x;")
        def answer(messages,**options):
            if messages[0]["content"] == RETRY_SYSTEM:
                return {"content":"Complete.", "_done_reason":"stop"}
            return {"content":"Partial", "_done_reason":"length"}
        with patch.object(self.model,"call",side_effect=answer):
            first = self.build(sid,"x.sql",calls=1)
            self.assertFalse(first["semantic_complete"])
            second = self.build(sid,"x.sql",calls=1)
            self.assertTrue(second["semantic_complete"])
            self.assertEqual(second["llm_calls"],1)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertFalse(con.execute("SELECT 1 FROM knowledge_semantic_inputs WHERE response_json LIKE '%Partial%'").fetchone())

    def test_cross_file_reuse_requires_aggregate_children_and_evidence(self):
        self.capture("a.sql","SELECT 1;")
        sid = self.capture("b.sql","SELECT 2;")
        paths = ["a.sql","b.sql"]
        report = learn_files(self.tree,sid,paths,self.model)
        self.assertTrue(report["complete"],report)
        project = report["rounds"][0]["aggregation"]["project"]
        with closing(sqlite3.connect(self.db)) as con,con:
            con.execute("DELETE FROM knowledge_aggregate_children WHERE parent_id=?",(project["node_id"],))
        report = learn_files(self.tree,sid,paths,self.model)
        self.assertFalse(report["complete"])
        self.assertEqual(report["llm_calls"],0)
        self.assertEqual(report["rounds"][0]["aggregation"]["project"]["reason"],
                         "invalid-aggregate-evidence")

    def test_unreadable_directory_is_not_a_complete_snapshot(self):
        def denied(*args,**kwargs):
            kwargs["onerror"](PermissionError("unreadable directory"))
            return []
        with patch("os.walk",side_effect=denied):
            for large in (False,True):
                with self.assertRaises(PermissionError):
                    self.store.capture(include_large=large)
        self.assertEqual(self.store.snapshots(),[])

    def test_reduction_failure_is_bounded_and_fails_closed(self):
        class RejectPair(Recorder):
            def call(self, messages, **options):
                body = messages[-1]["content"].partition("\n")[2]
                if "\n" in body:
                    raise RuntimeError("HTTP 400 prompt exceeds context")
                return {"content":"summary"}
        with self.assertRaisesRegex(ValueError,"progress"):
            summarize_unit(RejectPair(),self.budget,["a","b"],context="parent",limit=3000)

    def test_large_file_opt_in_and_strict_reuse(self):
        # > 1 MB, includes a single physical line, exercises the real reader.
        path = "big.sql"
        source = "x"*1_000_001+"\n"
        sid = self.capture(path,source,include_large=True)
        with self.assertRaisesRegex(ValueError,"too large"):
            self.repo._safe(path)
        self.model.num_ctx = 32768
        report = learn_files(self.tree,sid,[path,path],self.model,rounds=3)
        self.assertTrue(report["complete"],report)
        self.assertTrue(report["warm_reuse"])
        self.assertGreater(report["llm_calls"],16)
        self.assertTrue(all(r["llm_calls"]<=16 for r in report["rounds"]))
        self.assertEqual(learn_files(self.tree,sid,[path],self.model)["llm_calls"],0)

    def test_failed_read_cannot_commit_incomplete_snapshot(self):
        self.capture("code.py","a=1\n")
        (self.root/"z.sql").write_bytes(b"x\x00y")
        with self.assertRaisesRegex(ValueError,"z.sql"):
            self.store.capture(include_large=True)
        self.assertEqual(len(self.store.snapshots()),1)

    def test_atomic_failure_rolls_back_nodes_refs_fts_and_manifest(self):
        sid = self.capture("logic.sql","select 1;\n"*25)
        with closing(sqlite3.connect(self.db)) as con,con:
            con.execute("""CREATE TRIGGER inject_failure BEFORE INSERT ON knowledge_tree_nodes
                          WHEN NEW.node_kind='segment' BEGIN SELECT RAISE(ABORT,'break'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"break"):
            self.build(sid,"logic.sql")
        with closing(sqlite3.connect(self.db)) as con,con:
            for table in ("knowledge_tree_nodes","knowledge_tree_search","knowledge_evidence",
                          "knowledge_tree_revisions"):
                self.assertEqual(con.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
            con.execute("DROP TRIGGER inject_failure")
        retried = self.build(sid,"logic.sql",calls=1)
        self.assertTrue(retried["semantic_complete"])
        self.assertEqual(retried["llm_calls"],0)

    def test_ast_docstring_names_are_not_executable_claims(self):
        source = '"""LegacyExecutor and UsedClient. café."""\n' \
                 "def run(): 'OtherLegacy'; return UsedClient()\n"
        self.assertEqual(documentation_only_identifiers("a.py", source),
                         ("LegacyExecutor", "OtherLegacy"))
        self.assertEqual(documentation_only_identifiers("a.sql", source), ())
        sid = self.capture("a.py", source)
        def answer(messages, **options):
            prompt = messages[-1]["content"]
            if "Previous response used a docs-only name" in prompt:
                return {"content":"run calls UsedClient.", "_done_reason":"stop"}
            return {"content":"run calls LegacyExecutor.", "_done_reason":"stop"}
        with patch.object(self.model,"call",side_effect=answer):
            report = learn_files(self.tree,sid,["a.py"],self.model)
        self.assertTrue(report["complete"],report)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertFalse(con.execute("SELECT 1 FROM knowledge_tree_nodes WHERE summary LIKE '%LegacyExecutor%'").fetchone())
        self.assertEqual(learn_files(self.tree,sid,["a.py"],self.model)["llm_calls"],0)

    def test_cached_docstring_claim_is_guarded_in_new_revision(self):
        sid = self.capture("a.py", '"""LegacyExecutor."""\ndef run(): return RealClient()\n')
        def incorrect(*args, **kwargs):
            return {"content":"run calls LegacyExecutor.", "_done_reason":"stop"}
        with patch("knowledge_semantics.SCHEMA", "whole-file-t3-v4"), \
             patch("hierarchical_knowledge.documentation_only_identifiers", return_value=()), \
             patch.object(self.model,"call",side_effect=incorrect):
            self.assertTrue(learn_files(self.tree,sid,["a.py"],self.model)["complete"])
        with closing(sqlite3.connect(self.db)) as con:
            before=dict(con.execute("SELECT node_id,summary FROM knowledge_tree_nodes"))
        corrections=[]
        def corrected(messages, **options):
            prompt=messages[-1]["content"]
            if "Previous response used a docs-only name" in prompt:
                corrections.append(prompt)
            else:
                self.assertNotIn("LegacyExecutor",prompt)
            return {"content":"run calls RealClient.", "_done_reason":"stop"}
        with patch.object(self.model,"call",side_effect=corrected):
            report=learn_files(self.tree,sid,["a.py"],self.model)
        self.assertTrue(corrections)
        self.assertTrue(report["complete"],report)
        self.assertGreater(report["llm_calls"],0)
        with closing(sqlite3.connect(self.db)) as con:
            after=dict(con.execute("SELECT node_id,summary FROM knowledge_tree_nodes"))
        self.assertEqual(before,{k:after[k] for k in before})
        self.assertTrue(all("LegacyExecutor" not in after[k] for k in after.keys()-before.keys()))

    def test_semantic_prompt_schema_migration_keeps_old_revision(self):
        sid = self.capture("logic.sql", "SELECT 1;\n")
        def learn():
            return learn_files(self.tree,sid,["logic.sql"],self.model)
        with patch("knowledge_semantics.SCHEMA", "whole-file-t3-v4"), \
             patch("knowledge_semantics.INPUT_SCHEMA", "whole-file-t3-v3"):
            old = learn()
            self.assertTrue(old["complete"])
        with closing(sqlite3.connect(self.db)) as con:
            before = dict(con.execute("SELECT node_id,summary FROM knowledge_tree_nodes"))
        new = learn()
        self.assertTrue(new["complete"])
        self.assertGreater(new["llm_calls"],0)  # old retry outputs cannot be distinguished; rebuild
        self.assertEqual(learn()["llm_calls"],0)
        with closing(sqlite3.connect(self.db)) as con:
            after = dict(con.execute("SELECT node_id,summary FROM knowledge_tree_nodes"))
        self.assertEqual(before,{k:after[k] for k in before})
        self.assertGreater(len(after),len(before))

    def test_no_warm_reuse_after_live_change_or_missing_evidence(self):
        sid = self.capture("logic.sql","select 1;\n")
        self.assertTrue(learn_files(self.tree,sid,["logic.sql"],self.model)["complete"])
        (self.root/"logic.sql").write_text("select 2;\n",encoding="utf-8")
        roots, report = enrich_candidate_knowledge(self.tree,sid,["logic.sql"],self.model,0)
        self.assertFalse(roots)
        self.assertIn("mismatch",report["files"]["logic.sql"]["reason"])
        (self.root/"logic.sql").write_bytes(b"select 1;\n")
        with closing(sqlite3.connect(self.db)) as con,con:
            con.execute("DELETE FROM knowledge_evidence WHERE node_id LIKE '%:segment:%'")
        report = learn_files(self.tree,sid,["logic.sql"],self.model)
        self.assertFalse(report["complete"])
        self.assertEqual(report["llm_calls"],0)
        self.assertIn("evidence",report["rounds"][0]["files"]["logic.sql"]["reason"])


if __name__=="__main__":
    unittest.main()
