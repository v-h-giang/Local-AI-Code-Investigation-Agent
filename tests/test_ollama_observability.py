"""Local Ollama telemetry tests without an Ollama service."""
from __future__ import annotations

from io import BytesIO
import inspect
import os
from pathlib import Path
import shutil
import subprocess
import json
import unittest
from unittest.mock import patch

from agent_core import DEFAULT_OLLAMA_MODEL, Ollama
from benchmark.ollama_e2e import run_benchmark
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

    def test_benchmark_inherits_exact_app_reasoning_model(self):
        self.assertEqual("nemotron-3.5-bolt:e4b", DEFAULT_OLLAMA_MODEL)
        self.assertEqual(DEFAULT_OLLAMA_MODEL,Ollama().model)
        self.assertEqual(DEFAULT_OLLAMA_MODEL,MeasuredOllama().model)
        self.assertEqual(DEFAULT_OLLAMA_MODEL,
                         inspect.signature(run_benchmark).parameters["model_name"].default)

    def test_debian_script_shell_syntax(self):
        # Git Bash running under native Windows Python does not accept a
        # D:\\... filesystem path without conversion to /d/...; validate
        # the Debian script on the Linux CI job instead.
        if os.name=="nt":
            self.skipTest("Debian shell syntax is checked on Unix CI only")
        if not shutil.which("bash"):
            self.skipTest("bash not installed")
        script=Path(__file__).resolve().parents[1]/"scripts"/"debian_ollama_benchmark.sh"
        subprocess.run(["bash","-n",str(script)],check=True,capture_output=True)

    def test_debian_benchmark_prefers_nemotron_if_installed(self):
        script=(Path(__file__).resolve().parents[1] /
                "scripts" / "debian_ollama_benchmark.sh").read_text(encoding="utf-8")
        self.assertIn('BENCHMARK_PREFERRED_MODEL="nemotron-3.5-bolt:e4b"',script)
        self.assertLess(
            script.index('grep -Fx "$BENCHMARK_PREFERRED_MODEL"'),
            script.index('grep -Fx "$APP_DEFAULT_MODEL"'))
        self.assertIn('MODEL=$(printenv MODEL || true)',script)

    def test_local_loopback_only(self):
        with self.assertRaises(ValueError):
            MeasuredOllama(host="http://192.168.1.2:11434")


if __name__=="__main__":
    unittest.main()
