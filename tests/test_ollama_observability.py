"""Local Ollama telemetry tests without an Ollama service."""
from __future__ import annotations

from io import BytesIO
import json
import unittest
from unittest.mock import patch

from ollama_observability import MeasuredOllama,MemorySampler


class OllamaObservabilityTests(unittest.TestCase):
    def test_api_tokens_and_nanoseconds_are_not_character_estimates(self):
        raw={"message":{"content":"OK","role":"assistant"},
             "total_duration":2_000_000_000,"load_duration":400_000_000,
             "prompt_eval_count":73,"prompt_eval_duration":500_000_000,
             "eval_count":11,"eval_duration":1_000_000_000}
        model=MeasuredOllama(model="fake-local",max_calls=1)
        with patch("ollama_observability.request.urlopen",
                   return_value=BytesIO(json.dumps(raw).encode("utf-8"))):
            result=model.call([{"role":"user","content":"test"}],tools=False)
        self.assertEqual("OK",result["content"])
        summary=model.usage()
        self.assertEqual(73,summary["prompt_eval_tokens"])
        self.assertEqual(11,summary["generated_tokens"])
        self.assertEqual(2.0,summary["server_total_seconds"])
        self.assertEqual(11.0,summary["calls_detail"][0]["generation_tokens_per_second"])
        self.assertNotIn("test",json.dumps(summary))
        with self.assertRaisesRegex(RuntimeError,"budget"):
            model.call([{"role":"user","content":"again"}])

    def test_process_monitor_report_is_explicitly_best_effort(self):
        with MemorySampler(period_seconds=0.05) as monitor:
            x=1+1
        self.assertEqual(2,x)
        data=monitor.report()
        self.assertGreater(data["samples"],0)
        self.assertIn("double-count",data["caveat"])
        self.assertIn("minimum_mem_available_mib",data)

    def test_local_loopback_only(self):
        with self.assertRaises(ValueError):
            MeasuredOllama(host="http://192.168.1.2:11434")


if __name__=="__main__":
    unittest.main()
