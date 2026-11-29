"""No retired 8B inference; portable startup and periodic low-RAM warnings."""
from __future__ import annotations
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import agent
from agent_core import DEFAULT_OLLAMA_MODEL, Ollama, validate_reasoning_model
from system_memory import (
    LOW_RAM_THRESHOLD_BYTES, RamMonitor, physical_memory_bytes,
    print_ram_status
)

ROOT=Path(__file__).resolve().parents[1]
GIB=1024**3


class ReasoningModelPolicyTests(unittest.TestCase):
    def test_nemotron_default_all_reasoning_entrypoints(self):
        self.assertEqual("nemotron-3.5-bolt:e4b",DEFAULT_OLLAMA_MODEL)
        self.assertEqual(DEFAULT_OLLAMA_MODEL,Ollama().model)
        self.assertEqual("qwen3:4b",Ollama(model="qwen3:4b").model)

    def test_qwen8_retired_even_when_requested_explicitly(self):
        for value in ("qwen3:8b","QWEN3:8B"," qwen3:8b "):
            with self.subTest(tag=value):
                with self.assertRaisesRegex(ValueError,"retired"):
                    validate_reasoning_model(value)
                with self.assertRaisesRegex(ValueError,"retired"):
                    Ollama(model=value)
        with tempfile.TemporaryDirectory() as folder:
            with contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as caught:
                    agent.main(["--project",folder,
                                "--model","qwen3:8b","investigate","question"])
            self.assertEqual(2,caught.exception.code)
            self.assertIn("retired",error.getvalue())

    def test_benchmark_runner_rejects_retired_model_before_work(self):
        run=subprocess.run(
            [sys.executable,str(ROOT/"benchmark"/"run.py"),
             "--preflight","--model","qwen3:8b"],
            capture_output=True,text=True,timeout=30)
        self.assertEqual(2,run.returncode)
        self.assertIn("retired",run.stderr)

    def test_initial_ram_warning_at_boundary(self):
        out=io.StringIO()
        with patch("system_memory.physical_memory_bytes",
                   return_value=(16*GIB,LOW_RAM_THRESHOLD_BYTES)):
            with contextlib.redirect_stdout(out):
                print_ram_status(model=DEFAULT_OLLAMA_MODEL)
        self.assertIn("[RAM][WARNING]",out.getvalue())
        self.assertIn("5.00 GiB",out.getvalue())
        self.assertIn("qwen3:4b",out.getvalue())
        self.assertIn("no automatic model switch",out.getvalue())
        out=io.StringIO()
        with patch("system_memory.physical_memory_bytes",
                   return_value=(16*GIB,6*GIB)):
            with contextlib.redirect_stdout(out):
                print_ram_status(model=DEFAULT_OLLAMA_MODEL)
        self.assertNotIn("[RAM][WARNING]",out.getvalue())

    def test_periodic_monitor_warns_on_low_threshold_and_throttles(self):
        now=[0.]
        memory=[(16*GIB,6*GIB)]
        logs=[]
        monitor=RamMonitor(model=DEFAULT_OLLAMA_MODEL,interval_seconds=0.05,
                           repeat_seconds=300,
                           memory_reader=lambda:memory[0],
                           output=logs.append,clock=lambda:now[0])
        self.assertEqual(6*GIB,monitor.check())
        self.assertEqual([],logs)
        memory[0]=(16*GIB,5*GIB)
        self.assertEqual(5*GIB,monitor.check())
        self.assertEqual(1,len(logs))
        self.assertIn("qwen3:4b",logs[0])
        now[0]=299
        monitor.check()
        self.assertEqual(1,len(logs))
        now[0]=301
        monitor.check()
        self.assertEqual(2,len(logs))
        memory[0]=(16*GIB,7*GIB)
        monitor.check()
        self.assertIn("recovered",logs[-1])
        memory[0]=(16*GIB,4*GIB)
        now[0]=302
        monitor.check()
        self.assertIn("[RAM][WARNING]",logs[-1])
        self.assertEqual(6,monitor.samples)

    def test_monitor_threads_stop_on_context_exit(self):
        outputs=[]
        with RamMonitor(model="qwen3:4b",interval_seconds=0.01,
                        repeat_seconds=3,
                        memory_reader=lambda:(16*GIB,4*GIB),
                        output=outputs.append) as monitor:
            time.sleep(0.045)
            self.assertGreaterEqual(monitor.samples,1)
        thread=monitor._thread
        self.assertIsNone(thread)
        self.assertTrue(outputs)
        self.assertNotIn("switched",str(outputs).lower())

    def test_unavailable_system_ram_does_not_interrupt(self):
        monitor=RamMonitor(memory_reader=lambda:None)
        self.assertIsNone(monitor.check())
        self.assertEqual(1,monitor.samples)


if __name__=="__main__":
    unittest.main()
