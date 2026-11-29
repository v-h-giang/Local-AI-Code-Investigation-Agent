"""Regression tests for bounded, source-backed implementation excerpts."""
import re
import unittest

from investigation_loop import _implementation_source_window


class ImplementationSourceWindowTests(unittest.TestCase):
    def test_function_entry_keeps_validation_and_first_branch(self):
        lines = [
            "58 | def validate_pair(source_lang, target_lang):",
            "59 |     source = normalize_lang(source_lang)",
            "60 |     target = normalize_lang(target_lang)",
            "61 |     if source == target:",
            "62 |         raise ValueError('Languages must differ')",
            "63 |     if source not in SUPPORTED:",
            "64 |         raise ValueError('Unsupported source')",
            "65 |     return source, target",
        ]
        lines += [f"{number} |     result_{number} = transform(state)" for number in range(66, 130)]
        value = {"path": "language_pairs.py", "content": "\n".join(lines)}
        result = _implementation_source_window(
            value, "How does validate_pair validate source and target languages?", 1600
        )
        self.assertIn("59 |     source = normalize_lang", result["content"])
        self.assertIn("61 |     if source == target:", result["content"])
        self.assertIn("62 |         raise ValueError", result["content"])
        self.assertTrue({"language_pairs.py:59", "language_pairs.py:61",
                         "language_pairs.py:62"}.issubset(result["source_refs"]))

    def test_only_displayed_complete_lines_are_citable(self):
        lines = ["10 | def process(value):"]
        lines += [f"{i} |     value = very_long_calculation(value, {i})" for i in range(11, 110)]
        value = {"path": "process.py", "content": "\n".join(lines)}
        result = _implementation_source_window(value, "How does process work?", 600)
        displayed = {
            f"process.py:{match.group(1)}"
            for raw in result["content"].splitlines()
            if (match := re.match(r"^(\d+) \| ", raw))
        }
        self.assertEqual(set(result["source_refs"]), displayed)
        self.assertLessEqual(len(__import__("json").dumps(result, ensure_ascii=False)), 600)

    def test_does_not_include_next_function(self):
        value = {"path": "worker.py", "content": "\n".join([
            "5 | def work(value):",
            "6 |     if value:",
            "7 |         return value",
            "8 | def unrelated():",
            "9 |     return 'outside'",
        ])}
        result = _implementation_source_window(value, "How does work handle value?", 1500)
        self.assertIn("7 |         return value", result["content"])
        self.assertNotIn("8 | def unrelated", result["content"])
        self.assertNotIn("worker.py:8", result["source_refs"])


    def test_implicit_question_reads_verified_definition(self):
        import sqlite3
        from unittest.mock import patch
        from investigation_loop import _implicit_implementation_action

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE symbols (path TEXT,line INTEGER,name TEXT,kind TEXT)")
        conn.executemany("INSERT INTO symbols VALUES (?,?,?,?)", [
            ("technical_literals.py",61,"protected_spans","function"),
            ("technical_literals.py",100,"split_styled_runs","function"),
        ])

        class Repo:
            def read_file(self, path, first, last):
                self_test.assertEqual(path,"technical_literals.py")
                self_test.assertEqual(first,last)
                return f"{first} | def protected_spans(text):"
        self_test=self
        with patch("code_intelligence._connect", return_value=conn):
            action=_implicit_implementation_action(
                Repo(), "How are protected technical literals located in source text?",
                [{"path":"technical_literals.py","file_role":"implementation"}])
        self.assertEqual(action["tool"],"read_source")
        self.assertEqual(action["path"],"technical_literals.py")
        self.assertEqual(action["start_line"],61)
        self.assertEqual(action["end_line"],160)

    def test_implicit_question_refuses_ambiguous_definitions(self):
        import sqlite3
        from unittest.mock import patch
        from investigation_loop import _implicit_implementation_action

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE symbols (path TEXT,line INTEGER,name TEXT,kind TEXT)")
        conn.executemany("INSERT INTO symbols VALUES (?,?,?,?)", [
            ("technical_literals.py",61,"protected_spans","function"),
            ("technical_literals.py",98,"protected_matches","function"),
        ])

        class Repo:
            def read_file(self, path, first, last):
                return (f"{first} | def protected_spans(text):" if first==61
                        else f"{first} | def protected_matches(text):")
        with patch("code_intelligence._connect", return_value=conn):
            action=_implicit_implementation_action(
                Repo(), "How are protected technical literals located in source text?",
                [{"path":"technical_literals.py","file_role":"implementation"}])
        self.assertIsNone(action)

    def test_implicit_questions_never_select_tests_or_unsupported_paths(self):
        from investigation_loop import _implicit_implementation_action
        result=_implicit_implementation_action(
            object(), "How are protected literals located in source text?",
            [{"path":"tests/test_literals.py"},{"path":"../escape.py"}])
        self.assertIsNone(result)


    def test_named_implementation_reads_uno_and_spreadsheet_definition(self):
        from unittest.mock import patch
        from investigation_loop import _named_implementation_action

        examples = [
            ("How does load_checkpoint restore LibreOffice checkpoint state?",
             "load_checkpoint", "libreoffice_uno_worker.py", 318),
            ("How does translate_spreadsheet choose and invoke the spreadsheet translation backend?",
             "translate_spreadsheet", "spreadsheet_backend.py", 353),
        ]
        for question, name, path, line in examples:
            with self.subTest(name=name):
                class Repo:
                    def read_file(self, actual_path, first, last):
                        self_test.assertEqual((actual_path, first, last),(path,line,line))
                        return f"{line} | def {name}(input):"
                self_test=self
                definitions={"definitions":[{"path":path,"line":line,"name":name,"kind":"function"}]}
                with patch("code_intelligence.symbol_query", return_value=definitions):
                    action=_named_implementation_action(Repo(),question)
                self.assertIsNotNone(action)
                self.assertEqual((action["path"],action["start_line"]),
                                 (path,line))

    def test_named_implementation_rejects_duplicate_definitions(self):
        from unittest.mock import patch
        from investigation_loop import _named_implementation_action

        class Repo:
            def read_file(self, path, first, last):
                return f"{first} | def load_checkpoint(data):"
        definitions={"definitions":[
            {"path":"one.py","line":10,"name":"load_checkpoint","kind":"function"},
            {"path":"two.py","line":20,"name":"load_checkpoint","kind":"function"},
        ]}
        with patch("code_intelligence.symbol_query", return_value=definitions):
            action=_named_implementation_action(
                Repo(),"How does load_checkpoint restore state?")
        self.assertIsNone(action)


if __name__ == "__main__":
    unittest.main()
