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


    def test_initial_ram_guidance_depends_on_selected_model_residency(self):
        selected = DEFAULT_OLLAMA_MODEL
        for loaded, should_advise in ((False, True), (True, False), (None, False)):
            with self.subTest(loaded=loaded):
                out = io.StringIO()
                with patch("system_memory.physical_memory_bytes",
                           return_value=(16*GIB, 4*GIB)):
                    with contextlib.redirect_stdout(out):
                        print_ram_status(model=selected,
                                         model_status_reader=lambda model, host: loaded)
                self.assertEqual(should_advise, "[RAM][ADVISORY]" in out.getvalue())
                self.assertNotIn("[RAM][CRITICAL]", out.getvalue())
                if loaded is True:
                    self.assertIn("already loaded", out.getvalue())
                if loaded is None:
                    self.assertIn("cannot be verified", out.getvalue())

        # A free-memory drop after loading does not mean the model should be replaced.
        out=io.StringIO()
        with patch("system_memory.physical_memory_bytes",
                   return_value=(16*GIB, LOW_RAM_THRESHOLD_BYTES)):
            with contextlib.redirect_stdout(out):
                print_ram_status(model=selected, model_status_reader=lambda *_: False)
        self.assertIn("5.00 GiB", out.getvalue())
        self.assertIn("qwen3:4b", out.getvalue())
        out=io.StringIO()
        with patch("system_memory.physical_memory_bytes",
                   return_value=(16*GIB, 6*GIB)):
            with contextlib.redirect_stdout(out):
                print_ram_status(model=selected, model_status_reader=lambda *_: False)
        self.assertNotIn("[RAM][ADVISORY]",out.getvalue())

    def test_loaded_model_can_still_trigger_genuine_critical_warning(self):
        out=io.StringIO()
        with patch("system_memory.physical_memory_bytes",
                   return_value=(16*GIB, 0.7*GIB)):
            with contextlib.redirect_stdout(out):
                print_ram_status(model=DEFAULT_OLLAMA_MODEL,
                                 model_status_reader=lambda *_: True)
        self.assertIn("[RAM][CRITICAL]",out.getvalue())
        self.assertNotIn("[RAM][ADVISORY]",out.getvalue())

    def test_periodic_monitor_does_not_repeat_preload_advisory(self):
        now=[0.]
        available=[6*GIB]
        logs=[]
        monitor=RamMonitor(
            model=DEFAULT_OLLAMA_MODEL,interval_seconds=0.05,
            repeat_seconds=300,
            memory_reader=lambda:(16*GIB,available[0]),
            output=logs.append,clock=lambda:now[0])
        monitor.check()
        available[0]=5*GIB
        for n in (1,30,300,600,1000):
            now[0]=n
            monitor.check()
        self.assertEqual([],logs)

    def test_periodic_monitor_warns_only_on_critical_pressure(self):
        now=[0.]
        memory=[(16*GIB,4*GIB)]
        logs=[]
        monitor=RamMonitor(model=DEFAULT_OLLAMA_MODEL,interval_seconds=0.05,
                           repeat_seconds=300,
                           memory_reader=lambda:memory[0],
                           output=logs.append,clock=lambda:now[0])
        self.assertEqual(4*GIB,monitor.check())
        self.assertEqual([],logs)
        memory[0]=(16*GIB,0.8*GIB)
        self.assertEqual(0.8*GIB,monitor.check())
        self.assertEqual(1,len(logs))
        self.assertIn("[RAM][CRITICAL]",logs[0])
        self.assertNotIn("qwen3:4b",logs[0])
        now[0]=299
        monitor.check()
        self.assertEqual(1,len(logs))
        now[0]=301
        monitor.check()
        self.assertEqual(2,len(logs))
        memory[0]=(16*GIB,2*GIB)
        monitor.check()
        self.assertIn("recovered",logs[-1])
        memory[0]=(16*GIB,0.7*GIB)
        now[0]=302
        monitor.check()
        self.assertIn("[RAM][CRITICAL]",logs[-1])
        self.assertEqual(6,monitor.samples)

    def test_monitor_threads_stop_on_context_exit(self):
        outputs=[]
        with RamMonitor(model="qwen3:4b",interval_seconds=0.01,
                        repeat_seconds=3,
                        memory_reader=lambda:(16*GIB,0.8*GIB),
                        output=outputs.append) as monitor:
            time.sleep(0.045)
            self.assertGreaterEqual(monitor.samples,1)
        self.assertIsNone(monitor._thread)
        self.assertTrue(outputs)
        self.assertTrue(all("[RAM][CRITICAL]" in line for line in outputs))

    def test_ollama_residency_api_validation(self):
        import json
        from system_memory import ollama_model_loaded
        from unittest.mock import Mock
        fake=Mock()
        fake.__enter__=Mock(return_value=fake)
        fake.__exit__=Mock(return_value=None)
        fake.read.return_value=json.dumps({
            'models':[{'name':DEFAULT_OLLAMA_MODEL,'model':DEFAULT_OLLAMA_MODEL}]
        }).encode()
        with patch("system_memory.request.urlopen",return_value=fake) as req:
            self.assertTrue(ollama_model_loaded(DEFAULT_OLLAMA_MODEL))
            self.assertFalse(ollama_model_loaded("qwen3:4b"))
            self.assertIsNone(ollama_model_loaded(
                DEFAULT_OLLAMA_MODEL,host="http://example.com:11434"))
            self.assertEqual(2,req.call_count)
        with patch("system_memory.request.urlopen",side_effect=OSError("offline")):
            self.assertIsNone(ollama_model_loaded(DEFAULT_OLLAMA_MODEL))

    def test_unavailable_system_ram_does_not_interrupt(self):
        monitor=RamMonitor(memory_reader=lambda:None)
        self.assertIsNone(monitor.check())
        self.assertEqual(1,monitor.samples)


if __name__=="__main__":
    unittest.main()
