"""Print host physical RAM usage at startup, without external dependencies."""
from __future__ import annotations
import os
import threading
import time

LOW_RAM_THRESHOLD_BYTES = 5 * 1024 ** 3  # GiB of available physical memory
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
    except (OSError, KeyError, ValueError):
        return None


def _low_ram_message(available_bytes, model=None):
    available_gib = available_bytes / (1024 ** 3)
    model_text = f' (selected reasoning model: {model})' if model else ''
    return (
        f'[RAM][WARNING] Only {available_gib:.2f} GiB physical RAM available'
        f'{model_text}; threshold 5.00 GiB. Consider qwen3:4b or a '
        'smaller installed Nemotron variant. '
        'nemotron-3.5-bolt:e4b may exceed this RAM budget; '
        'no automatic model switch is performed.'
    )


def print_ram_status(model=None):
    """Display host memory snapshot; never prevent agent execution on failure."""
    try:
        stats = physical_memory_bytes()
        if stats is None:
            print('[RAM] Physical memory data unavailable.', flush=True)
            return
        total, free = stats
        used = total - free
        gb = 1024 ** 3
        print('\n[RAM] System memory (at startup)', flush=True)
        print('TotalRAM_GB UsedRAM_GB FreeRAM_GB', flush=True)
        print('----------- ---------- ----------', flush=True)
        print(f'{total / gb:11.2f} {used / gb:10.2f} {free / gb:10.2f}', flush=True)
        print('[RAM] FreeRAM_GB represents OS-available physical RAM '
              '(Linux MemAvailable, Windows ullAvailPhys).', flush=True)
        if free <= LOW_RAM_THRESHOLD_BYTES:
            print(_low_ram_message(free, model=model), flush=True)
        print('', flush=True)
    except Exception as exc:
        print(f'[RAM] Memory check unavailable: {exc}', flush=True)


class RamMonitor:
    """Periodic nonblocking host RAM checks for the duration of one CLI run.

    Sampling is stopped in the CLI's finally block. Warnings are throttled
    and never change a running model or interrupt an investigation.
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
        self.output = output or (lambda text: print(text, flush=True))
        self.clock = clock or time.monotonic
        self._stop_event = threading.Event()
        self._thread = None
        self._last_warn = None
        self._was_low = False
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
            low = available <= LOW_RAM_THRESHOLD_BYTES
            now = self.clock()
            if low and (not self._was_low or self._last_warn is None
                        or now - self._last_warn >= self.repeat_seconds):
                self.output(_low_ram_message(available, self.model))
                self._last_warn = now
            elif not low and self._was_low:
                self.output(
                    f'[RAM] Available physical memory recovered to '
                    f'{available / (1024 ** 3):.2f} GiB.')
            self._was_low = low
            return available
        except Exception:
            # Monitoring is observational: never abort user workloads.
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
