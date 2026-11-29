"""Local Ollama telemetry for reproducible source investigation experiments.

Never log prompts, model replies or source contents in call metrics. Ollama
reports token counts and durations in its non-streamed /api/chat response.
This wrapper preserves the existing .call interface used by the agent.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
from urllib import request, error

from agent_core import DEFAULT_OLLAMA_MODEL, Ollama, OllamaError

_NS_KEYS=("total_duration","load_duration","prompt_eval_duration","eval_duration")
_TOKEN_KEYS=("prompt_eval_count","prompt_eval_cached_count","eval_count")


class MeasuredOllama(Ollama):
    def __init__(self, host="http://127.0.0.1:11434", model=DEFAULT_OLLAMA_MODEL,
                 timeout=300, num_ctx=2048, max_calls=24):
        super().__init__(host,model,timeout,num_ctx)
        if not 1 <= max_calls <= 500:
            raise ValueError("max_calls must be 1..500")
        self.max_calls=max_calls
        self.calls=[]

    def call(self, messages, tools=False, num_ctx=None, num_predict=256):
        if len(self.calls)>=self.max_calls:
            raise RuntimeError("Measured Ollama call budget exhausted")
        if not isinstance(messages,list):
            raise ValueError("messages must be a list")
        # Deliberately restrict benchmark output to plain chat; read-only
        # investigation loop operates its own allowlisted local source tools.
        if tools:
            raise ValueError("Use tool-free local investigation for measurements")
        payload={"model":self.model,"messages":messages,"stream":False,
                 "options":{"temperature":0.0,
                            "num_ctx":num_ctx or self.num_ctx,
                            "num_predict":num_predict},"think":False}
        req=request.Request(self.host+"/api/chat",
                            data=json.dumps(payload,ensure_ascii=False).encode("utf-8"),
                            headers={"Content-Type":"application/json"},method="POST")
        started=time.perf_counter()
        entry={"ordinal":len(self.calls)+1,"model":self.model,
               "num_ctx":payload["options"]["num_ctx"],
               "num_predict":num_predict,"status":"error"}
        self.calls.append(entry)
        try:
            with request.urlopen(req,timeout=self.timeout) as response:
                obj=json.load(response)
            if not isinstance(obj,dict) or not isinstance(obj.get("message"),dict):
                raise OllamaError("Unexpected Ollama /api/chat response")
            entry.update(status="ok",wall_seconds=round(time.perf_counter()-started,4))
            for key in _NS_KEYS:
                value=obj.get(key)
                entry[key+"_seconds"]=(round(value/1e9,6)
                                       if type(value) is int and value>=0 else None)
            for key in _TOKEN_KEYS:
                value=obj.get(key)
                entry[key]=(value if type(value) is int and value>=0 else None)
            ev=entry.get("eval_duration_seconds")
            count=entry.get("eval_count")
            entry["generation_tokens_per_second"]=(
                round(count/ev,3) if count is not None and ev else None)
            return obj["message"]
        except (error.URLError,TimeoutError,OSError,ValueError) as exc:
            entry.update(wall_seconds=round(time.perf_counter()-started,4),
                         error_type=type(exc).__name__)
            raise OllamaError("Local Ollama chat request failed: "+str(exc)[:250]) from exc

    def usage(self):
        ok=[x for x in self.calls if x["status"]=="ok"]
        def aggregate(key):
            values=[x[key] for x in ok if x.get(key) is not None]
            return sum(values) if values else None
        return {"model":self.model,"calls":len(self.calls),
                "completed_calls":len(ok),"failed_calls":len(self.calls)-len(ok),
                "prompt_eval_tokens":aggregate("prompt_eval_count"),
                "generated_tokens":aggregate("eval_count"),
                "wall_seconds":round(sum(x.get("wall_seconds",0) for x in self.calls),3),
                "server_total_seconds":aggregate("total_duration_seconds"),
                "calls_detail":self.calls}


def _proc_status(path: Path) -> dict:
    try:
        rows=path.read_text(encoding="utf-8").splitlines()
    except (OSError,UnicodeError):
        return {}
    values={}
    for line in rows:
        if line.startswith(("VmRSS:","VmHWM:","VmSwap:")):
            name,amount=line.split(":",1)
            try:
                values[name+"_kib"]=int(amount.strip().split()[0])
            except (ValueError,IndexError):
                pass
    return values


def _mem_available():
    try:
        lines=Path("/proc/meminfo").read_text().splitlines()
        return next(int(row.split()[1]) for row in lines
                    if row.startswith("MemAvailable:"))
    except (OSError,StopIteration,ValueError,IndexError):
        return None


def _ollama_rss_kib():
    proc=Path("/proc")
    if not proc.is_dir():
        return None
    total=0
    found=False
    for directory in proc.iterdir():
        if not directory.name.isdigit():
            continue
        try:
            name=(directory/"comm").read_text().strip().lower()
        except (OSError,UnicodeError):
            continue
        if name not in ("ollama","llama-server","ollama_llama_server"):
            continue
        details=_proc_status(directory/"status")
        rss=details.get("VmRSS_kib")
        if rss is not None:
            total+=rss
            found=True
    return total if found else None


class MemorySampler:
    """Best-effort Debian /proc sampling; no extra packages or sudo."""

    def __init__(self,period_seconds=0.2):
        self.period=max(0.05,float(period_seconds))
        self._stop=threading.Event()
        self._thread=None
        self.samples=0
        self.peak_python_rss_kib=None
        self.peak_ollama_process_rss_sum_kib=None
        self.minimum_mem_available_kib=None

    def _sample(self):
        self.samples+=1
        py=_proc_status(Path("/proc/self/status")).get("VmRSS_kib")
        ollama=_ollama_rss_kib()
        mem=_mem_available()
        if py is not None:
            self.peak_python_rss_kib=max(self.peak_python_rss_kib or 0,py)
        if ollama is not None:
            self.peak_ollama_process_rss_sum_kib=max(
                self.peak_ollama_process_rss_sum_kib or 0,ollama)
        if mem is not None:
            self.minimum_mem_available_kib=min(
                self.minimum_mem_available_kib if self.minimum_mem_available_kib is not None
                else mem,mem)

    def _loop(self):
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.period)

    def __enter__(self):
        self._sample()
        self._thread=threading.Thread(target=self._loop,name="local-ram-benchmark",
                                      daemon=True)
        self._thread.start()
        return self

    def __exit__(self,exc_type,exc,tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._sample()

    def report(self):
        return {"platform":"linux-proc" if Path("/proc/self/status").is_file()
                else "proc-unavailable",
                "samples":self.samples,
                "sample_period_seconds":self.period,
                "peak_python_rss_mib":(
                    round(self.peak_python_rss_kib/1024,2)
                    if self.peak_python_rss_kib is not None else None),
                "peak_ollama_process_rss_sum_mib":(
                    round(self.peak_ollama_process_rss_sum_kib/1024,2)
                    if self.peak_ollama_process_rss_sum_kib is not None else None),
                "minimum_mem_available_mib":(
                    round(self.minimum_mem_available_kib/1024,2)
                    if self.minimum_mem_available_kib is not None else None),
                "caveat":"Summed Ollama process RSS may double-count shared pages; samples can miss short peaks."}
