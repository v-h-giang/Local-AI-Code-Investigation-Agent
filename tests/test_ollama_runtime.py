"""Offline regression for the application-owned Ollama startup config."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from ollama_runtime import (CACHE_ENV, load_runtime_config, configured_environment,
                            runtime_metadata, local_address, serve)


class OllamaRuntimeTests(unittest.TestCase):
    def test_saved_default_and_metadata_do_not_claim_server_verified(self):
        self.assertEqual(load_runtime_config()["prompt_cache_mib"],1024)
        meta=runtime_metadata()
        self.assertEqual(meta["prompt_cache_mib_requested"],1024)
        self.assertIsNone(meta["server_effective_cache_mib"])

    def test_child_config_wins_without_mutating_parent(self):
        parent={CACHE_ENV:"8192","OLLAMA_VULKAN":"1"}
        result=configured_environment({"prompt_cache_mib":1024},parent)
        self.assertEqual(result[CACHE_ENV],"1024")
        self.assertEqual(result["OLLAMA_VULKAN"],"1")
        self.assertEqual(parent[CACHE_ENV],"8192")

    def test_invalid_cache_values_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/"config.json"
            for value in (0,-1,True,"1024",1.5,65537,None):
                file.write_text(json.dumps({"schema_version":1,"ollama":
                                           {"prompt_cache_mib":value}}),encoding="utf-8")
                with self.subTest(value=value),self.assertRaises(ValueError):
                    load_runtime_config(file)

    def test_serve_refuses_existing_listener_without_stopping_it(self):
        with patch("ollama_runtime.socket.create_connection",return_value=MagicMock()), \
             patch("ollama_runtime.subprocess.run") as run:
            with self.assertRaisesRegex(RuntimeError,"already in use"):
                serve()
            run.assert_not_called()

    def test_serve_passes_config_to_child_not_client(self):
        before=os.environ.get(CACHE_ENV)
        with patch("ollama_runtime.socket.create_connection",side_effect=ConnectionRefusedError), \
             patch("ollama_runtime.shutil.which",return_value="ollama-test"), \
             patch("ollama_runtime.subprocess.run") as run:
            run.return_value.returncode=0
            self.assertEqual(serve(),0)
            self.assertEqual(run.call_args.args[0],["ollama-test","serve"])
            env=run.call_args.kwargs["env"]
            self.assertEqual(env[CACHE_ENV],"1024")
            self.assertEqual(env["OLLAMA_HOST"],"127.0.0.1:11434")
        self.assertEqual(os.environ.get(CACHE_ENV),before)

    def test_only_loopback_endpoint_is_allowed(self):
        self.assertEqual(local_address("http://127.0.0.1:11434"),("127.0.0.1",11434))
        for host in ("http://0.0.0.0:11434","https://localhost:11434",
                     "http://localhost/path","http://user@localhost:11434"):
            with self.subTest(host=host),self.assertRaises(ValueError):
                local_address(host)

    def test_setup_reads_same_config_and_preserves_existing_scope_controls(self):
        setup=(Path(__file__).resolve().parents[1]/"setup.ps1").read_text(encoding="utf-8")
        self.assertIn("ollama_runtime.json",setup)
        self.assertIn("Set-RecommendedEnv -Name 'LLAMA_ARG_CACHE_RAM'",setup)
        self.assertIn("if (-not $ProcessOnly)",setup)
        self.assertIn("if ($Mode -eq 'Skip')",setup)


if __name__=="__main__":
    unittest.main()
