"""Control preservation regressions; simulated model output, not semantic grading."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from codebase import Repo
from knowledge_cli import learn_files
from knowledge_semantics import RETRY_SYSTEM
from repository_knowledge_tree import RepositoryKnowledgeTree
from source_control_anchors import (CONTROL_MARKER, add_source_controls,
                                    ambiguous_control_targets, python_control_anchors, within)


# Independent fixture. The unsafe response pattern is retained from the
# actual failed group reduction in the AWS artifact, not a model completion.
SOURCE = """def select_backend(url):
    credential = None if url == "local" else make_token()
    return credential

async def serve(server):
    server.start()
    try:
        while True:
            await pause(1)
    except KeyboardInterrupt:
        logger.info("stopping")
"""
BAD = "Uncertainty exists in local vs. remote credential usage."


class Model:
    model = "control-recorder"
    num_ctx = 2048

    def __init__(self, never_correct=False):
        self.prompts = []
        self.never_correct = never_correct

    def call(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        self.prompts.append(prompt)
        if "Previous response replaced an explicit branch" in prompt:
            content = BAD if self.never_correct else "Credential is None if local, else make_token(). The server starts."
        elif prompt.startswith("Summarize file ") or ("Summarize project repository" in prompt):
            content = BAD
        else:
            content = "Executes the selected source operations."
        return {"content":content,"_done_reason":"stop"}


class ControlAnchorsTest(unittest.TestCase):
    def test_normalized_conditions_loop_and_handler(self):
        anchors=python_control_anchors("run.py",SOURCE)
        rows="\n".join(a.row() for a in anchors)
        self.assertIn("run.py:2-2 credential = None if url == 'local' else make_token()",rows)
        self.assertIn("run.py:8-9 while True: await pause(1)",rows)
        self.assertIn("run.py:10-11 except KeyboardInterrupt: logger.info('stopping')",rows)
        self.assertEqual(ambiguous_control_targets(BAD,anchors),("credential",))
        self.assertFalse(ambiguous_control_targets("Credential depends on runtime url.",anchors))
        self.assertFalse(ambiguous_control_targets("The return payload type is unknown.",anchors))
        self.assertFalse(ambiguous_control_targets(BAD,within(anchors,5,11)))
        self.assertEqual(python_control_anchors("run.f90",SOURCE),())
        self.assertEqual(python_control_anchors("bad.py","def a("),())

    def test_docstrings_and_comments_are_not_controls(self):
        source='"""while True: await fake()"""\n# if a: wrong()\nif cond:\n    real()\n'
        anchors=python_control_anchors("a.py",source)
        self.assertEqual(len(anchors),1)
        self.assertEqual(anchors[0].syntax,"if cond: real()")

    def test_explicit_if_else_assignment_guard(self):
        source="if ready:\n    status = 1\nelse:\n    status = 2\n"
        anchors=python_control_anchors("choice.py",source)
        self.assertEqual(ambiguous_control_targets("Status is unclear.",anchors),("status",))
        self.assertEqual(anchors[0].start,1)
        self.assertEqual(anchors[0].end,4)

    def test_bounded_source_controls_do_not_clip(self):
        anchors=python_control_anchors("run.py",SOURCE)
        summary=add_source_controls("Behavior.",anchors,220)
        self.assertLessEqual(len(summary),220)
        self.assertIn("not expanded",summary)
        self.assertTrue(summary.startswith("Behavior."+CONTROL_MARKER))
        self.assertTrue(all(row in {a.row() for a in anchors} or "not expanded" in row
                            for row in summary.splitlines()[2:]))
        with self.assertRaisesRegex(ValueError,"storage"):
            add_source_controls("Behavior.",anchors,20)

    def test_retry_does_not_force_one_sentence(self):
        self.assertNotIn("one short factual",RETRY_SYSTEM)
        self.assertIn("both branches",RETRY_SYSTEM)
        self.assertIn("loops",RETRY_SYSTEM)

    def setup_repo(self, other=False):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        root=Path(temp.name)/"src";root.mkdir()
        (root/"run.py").write_text(SOURCE,encoding="utf-8")
        if other:
            (root/"helper.py").write_text("def helper(): return 1\n",encoding="utf-8")
        tree=RepositoryKnowledgeTree(Repo(root),root.parent/"repo.sqlite")
        return tree,tree.store.capture()

    def test_reject_vague_condition_and_preserve_anchors_at_all_parents(self):
        tree,sid=self.setup_repo(other=True)
        model=Model()
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            report=learn_files(tree,sid,["run.py","helper.py"],model,rounds=3)
            self.assertTrue(report["complete"],report)
            self.assertTrue(any("Previous response replaced an explicit branch" in p
                                for p in model.prompts))
            self.assertTrue(learn_files(tree,sid,["run.py","helper.py"],model)["warm_reuse"])
        with closing(sqlite3.connect(tree.path)) as db:
            rows=db.execute("SELECT node_kind,path,summary FROM knowledge_tree_nodes").fetchall()
        for kind,path,summary in rows:
            self.assertNotIn(BAD,summary)
            if (kind=="file" and path=="run.py") or (kind in ("module","project") and "run.py:2-2" in summary):
                self.assertIn("credential = None if url == 'local' else make_token()",summary)
                self.assertIn("while True: await pause(1)",summary)
        self.assertTrue(any(k=="project" and "run.py:8-9 while True" in s for k,_,s in rows))
        self.assertLessEqual(report["rounds"][0]["llm_calls"],16)

    def test_failed_correction_does_not_publish_tree(self):
        tree,sid=self.setup_repo()
        with patch("knowledge_semantics.model_identity",return_value="fake@digest"):
            report=learn_files(tree,sid,["run.py"],Model(never_correct=True))
        self.assertFalse(report["complete"])
        with closing(sqlite3.connect(tree.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_tree_nodes").fetchone()[0],0)
        self.assertIn("unsupported control uncertainty",str(report))


if __name__=="__main__":
    unittest.main()
