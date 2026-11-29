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
            if (match := re.match(r"^(\\d+) \\| ", raw))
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


if __name__ == "__main__":
    unittest.main()
