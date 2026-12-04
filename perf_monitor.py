"""
perf_monitor.py — Real Engine Performance Statistics

Replaces the dashboard's former placeholder numbers (which were random) with
measurements of this process:

  cycle_ms        actual interval between update cycles (target 75ms)
  work_ms         time spent doing one cycle's work (avg)  — engine latency
  work_max_ms     worst cycle work time over the recent window
  cpu_percent     this process's CPU use, % of total machine capacity
  memory_mb       this process's working set (resident memory)
  events_per_sec  input events processed per second (clicks + keys + scrolls)

All values are smoothed so the dashboard reads steadily. Clocks and the memory
probe are injectable for deterministic tests.
"""

import ctypes
import logging
import os
import sys
import time
from collections import deque

logger = logging.getLogger("AdaptiveUI.Perf")

EMA_ALPHA = 0.1          # smoothing for cycle/work times (~10-cycle memory)
WORK_MAX_WINDOW = 64     # cycles kept for the worst-case work time (~5s)
CPU_WINDOW = 1.0         # seconds between CPU% samples
MEMORY_INTERVAL = 2.0    # seconds between memory samples
EVENTS_WINDOW = 1.0      # seconds averaged for events/sec


def _windows_memory_mb():
    """Working-set size of this process in MB via psapi (Windows)."""

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    if not kernel32.K32GetProcessMemoryInfo(
        ctypes.c_void_p(kernel32.GetCurrentProcess()), ctypes.byref(counters), counters.cb
    ):
        return None
    return counters.WorkingSetSize / (1024 * 1024)


def _default_memory_probe():
    if sys.platform == "win32":
        return _windows_memory_mb
    try:
        import resource  # POSIX: ru_maxrss is peak, best available without psutil
        return lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except Exception:
        return None


class PerfMonitor:
    def __init__(self, clock=time.perf_counter, cpu_clock=time.process_time,
                 memory_probe="default", cpu_count=None):
        self._clock = clock
        self._cpu_clock = cpu_clock
        self._memory_probe = _default_memory_probe() if memory_probe == "default" else memory_probe
        self._cpu_count = cpu_count or os.cpu_count() or 1

        self._last_start = None
        self._cycle_start = None
        self.cycle_ms = None
        self.work_ms = None
        self._work_recent = deque(maxlen=WORK_MAX_WINDOW)

        self._cpu_mark = None  # (wall, cpu)
        self.cpu_percent = None

        self._mem_at = None
        self.memory_mb = None

        self._events = deque()  # (time, count)
        self.events_per_sec = 0.0

    @staticmethod
    def _ema(prev, value):
        return value if prev is None else prev + EMA_ALPHA * (value - prev)

    def cycle_start(self, now=None):
        now = self._clock() if now is None else now
        if self._last_start is not None:
            self.cycle_ms = self._ema(self.cycle_ms, (now - self._last_start) * 1000)
        self._last_start = now
        self._cycle_start = now

    def cycle_end(self, events=0, now=None):
        now = self._clock() if now is None else now
        if self._cycle_start is not None:
            work = (now - self._cycle_start) * 1000
            self.work_ms = self._ema(self.work_ms, work)
            self._work_recent.append(work)

        # Input events/sec over a sliding window
        if events:
            self._events.append((now, events))
        cutoff = now - EVENTS_WINDOW
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()
        self.events_per_sec = sum(c for _, c in self._events) / EVENTS_WINDOW

        # CPU% (process CPU time / wall time, normalised to all cores)
        cpu = self._cpu_clock()
        if self._cpu_mark is None:
            self._cpu_mark = (now, cpu)
        elif now - self._cpu_mark[0] >= CPU_WINDOW:
            wall0, cpu0 = self._cpu_mark
            self.cpu_percent = max(0.0, (cpu - cpu0) / (now - wall0) * 100 / self._cpu_count)
            self._cpu_mark = (now, cpu)

        # Memory (sampled occasionally — it changes slowly)
        if self._memory_probe and (self._mem_at is None or now - self._mem_at >= MEMORY_INTERVAL):
            self._mem_at = now
            try:
                self.memory_mb = self._memory_probe()
            except Exception as e:
                logger.debug("Memory probe failed: %s", e)
                self._memory_probe = None

    @property
    def work_max_ms(self):
        return max(self._work_recent) if self._work_recent else None

    def snapshot(self):
        return {
            "cycle_ms": self.cycle_ms,
            "work_ms": self.work_ms,
            "work_max_ms": self.work_max_ms,
            "cpu_percent": self.cpu_percent,
            "memory_mb": self.memory_mb,
            "events_per_sec": self.events_per_sec,
        }
