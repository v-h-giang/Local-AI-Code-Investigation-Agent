"""Monitor host RAM and Ollama model residency without false post-load advice."""
from __future__ import annotations

import json
import os
import threading
import time
from urllib import request, parse

LOW_RAM_THRESHOLD_BYTES = 5 * 1024 ** 3  # Pre-load advisory only (5 GiB)
CRITICAL_RAM_THRESHOLD_BYTES = 1 * 1024 ** 3  # Post-load pressure warning (1 GiB)
RAM_POLL_SECONDS = 30
RAM_WARNING_REPEAT_SECONDS = 300


def physical_memory_bytes():
    """Return (total, available) physical memory, or None if unavailable."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ('dwLength', wintypes.DWORD),
                ('dwMemoryLoad', wintypes.DWORD),
                ('ullTotalPhys', ctypes.c_ulonglong),
                ('ullAvailPhys', ctypes.c_ulonglong),
                ('ullTotalPageFile', ctypes.c_ulonglong),
                ('ullAvailPageFile', ctypes.c_ulonglong),
                ('ullTotalVirtual', ctypes.c_ulonglong),
                ('ullAvailVirtual', ctypes.c_ulonglong),
                ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
            ]
        info = MEMORYSTATUSEX()
        info.dwLength = ctypes.sizeof(info)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            return None
        return info.ullTotalPhys, info.ullAvailPhys
    try:
        data = {}
        with open('/proc/meminfo', encoding='ascii') as f:
            for line in f:
                label, _, value = line.partition(':')
                data[label] = int(value.strip().split()[0]) * 1024
        return data['MemTotal'], data['MemAvailable']
    except (OSError, KeyError, ValueError, IndexError):
        return None


def ollama_model_loaded(model, host='http://127.0.0.1:11434'):
    """True/False for resident selected model from Ollama /api/ps; None if unknown.

    Only use loopback HTTP to avoid sending requests to untrusted endpoints.
    A missing/unreachable API is not proof that the model is unloaded.
    """
    if not model:
        return None
    try:
        url = parse.urlparse(host)
        if (url.scheme != 'http'
                or url.hostname not in ('localhost', '127.0.0.1', '::1')
                or url.username or url.password
                or url.path not in ('', '/')
                or url.query or url.fragment):
            return None
        with request.urlopen(
                request.Request(host.rstrip('/') + '/api/ps'), timeout=1.5) as response:
            result = json.load(response)
        if not isinstance(result, dict) or not isinstance(result.get('models'), list):
            return None
        selected = model.strip().casefold()
        for row in result['models']:
            if not isinstance(row, dict):
                continue
            if any(isinstance(row.get(key), str)
                   and row[key].strip().casefold() == selected
                   for key in ('name', 'model')):
                return True
        return False
    except (OSError, ValueError, TypeError, TimeoutError):
        return None


def _preload_message(available_bytes, model):
    gib = available_bytes / (1024 ** 3)
    return (
        f'[RAM][ADVISORY] {gib:.2f} GiB RAM available before loading '
        f'{model}; 5.00 GiB pre-load guidance threshold. '
        'Consider an already-installed lighter model such as qwen3:4b '
        'or a smaller Nemotron variant if the selected model cannot load. '
        'No automatic model switch is performed.'
    )


def _critical_message(available_bytes, model=None):
    gib = available_bytes / (1024 ** 3)
    selected = f' while running {model}' if model else ''
    return (
        f'[RAM][CRITICAL] Only {gib:.2f} GiB physical RAM available'
        f'{selected} (critical threshold: 1.00 GiB). '
        'Check swap activity, system responsiveness and Ollama logs. '
        'Do not infer that switching models mid-run is required.'
    )


def print_ram_status(model=None, host='http://127.0.0.1:11434',
                     model_status_reader=None):
    """Startup status: recommend lighter model only if selected model is unloaded."""
    try:
        stats = physical_memory_bytes()
        if stats is None:
            print('[RAM] Physical memory data unavailable.', flush=True)
            return
        total, available = stats
        gb = 1024 ** 3
        print('\n[RAM] System memory (at startup)', flush=True)
        print('TotalRAM_GB UsedRAM_GB FreeRAM_GB', flush=True)
        print('----------- ---------- ----------', flush=True)
        print(f'{total / gb:11.2f} {(total - available) / gb:10.2f} '
              f'{available / gb:10.2f}', flush=True)
        print('[RAM] FreeRAM_GB represents OS-available physical RAM '
              '(Linux MemAvailable, Windows ullAvailPhys).', flush=True)
        loaded = None
        if model:
            reader = model_status_reader or ollama_model_loaded
            loaded = reader(model, host)
            if loaded is True:
                print(f'[RAM] Ollama model {model} is already loaded; '
                      'the 5 GiB pre-load guidance does not apply.', flush=True)
            elif loaded is False:
                print(f'[RAM] Ollama model {model} is not currently loaded.', flush=True)
            else:
                print(f'[RAM] Ollama residency for {model} cannot be verified; '
                      'model-selection advice suppressed.', flush=True)
        if available <= CRITICAL_RAM_THRESHOLD_BYTES:
            print(_critical_message(available, model=model if loaded else None),
                  flush=True)
        elif model and loaded is False and available <= LOW_RAM_THRESHOLD_BYTES:
            print(_preload_message(available, model), flush=True)
        print('', flush=True)
    except Exception as exc:
        print(f'[RAM] Memory check unavailable: {exc}', flush=True)


class RamMonitor:
    """Monitor actual RAM pressure during work, never re-advise model selection.

    A model normally remains resident in RAM during an investigation. Its
    reserved memory is not "newly needed" on every subsequent sample, so
    the 5 GiB pre-load threshold is ONLY checked by print_ram_status().
    """

    def __init__(self, *, model=None, interval_seconds=RAM_POLL_SECONDS,
                 repeat_seconds=RAM_WARNING_REPEAT_SECONDS,
                 memory_reader=None, output=None, clock=None):
        if interval_seconds <= 0 or repeat_seconds <= 0:
            raise ValueError('RAM polling intervals must be positive')
        self.model = model
        self.interval_seconds = float(interval_seconds)
        self.repeat_seconds = float(repeat_seconds)
        self.memory_reader = memory_reader or physical_memory_bytes
        self.output = output or (lambda message: print(message, flush=True))
        self.clock = clock or time.monotonic
        self._stop_event = threading.Event()
        self._thread = None
        self._last_warn = None
        self._was_critical = False
        self.samples = 0

    def check(self):
        """Check now; useful for repeatable tests and service health checks."""
        self.samples += 1
        try:
            stats = self.memory_reader()
            if stats is None:
                return None
            _, available = stats
            if available < 0:
                return None
            critical = available <= CRITICAL_RAM_THRESHOLD_BYTES
            now = self.clock()
            if critical and (
                not self._was_critical or self._last_warn is None
                or now - self._last_warn >= self.repeat_seconds
            ):
                self.output(_critical_message(available, self.model))
                self._last_warn = now
            elif not critical and self._was_critical:
                self.output(
                    f'[RAM] Available physical memory recovered to '
                    f'{available / (1024 ** 3):.2f} GiB.')
            self._was_critical = critical
            return available
        except Exception:
            # Never abort a user workload because a memory probe failed.
            return None

    def _run(self):
        while not self._stop_event.wait(self.interval_seconds):
            self.check()

    def start(self):
        if self._thread is not None:
            return self
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name='agent-ram-monitor', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=min(2.0, self.interval_seconds + 0.5))
            self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
