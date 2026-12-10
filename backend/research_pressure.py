"""Lightweight readings used to reduce optional work on the local host."""

import ctypes
import os
from time import monotonic, process_time, time


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                *[(field, ctypes.c_ulonglong) for field in
                  ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "extended")]]


class ResearchPressure:
    def __init__(self):
        self.sampled_at = monotonic()
        self.cpu_at = process_time()
        self.readings = {}

    def sample(self, market):
        wall, cpu = monotonic(), process_time()
        elapsed = wall - self.sampled_at
        if elapsed >= 2:
            process_cpu = min(100, 100 * (cpu - self.cpu_at) / elapsed / (os.cpu_count() or 1))
            available = None
            if os.name == "nt":
                state = MemoryStatus()
                state.length = ctypes.sizeof(state)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
                    available = state.available // 2 ** 20
            self.readings = {"process_cpu_pct": round(process_cpu, 1), "available_ram_mib": available}
            self.sampled_at, self.cpu_at = wall, cpu
        available = self.readings.get("available_ram_mib")
        latency = getattr(market, "api_latency_ms", None)
        cooling = getattr(market, "limited_until", 0) > time()
        reasons = []
        if available is not None and available < 768:
            reasons.append("Available RAM below 768 MiB")
        if self.readings.get("process_cpu_pct", 0) > 60:
            reasons.append("NEXUS process CPU above 60% of logical capacity")
        if latency and latency > 1500:
            reasons.append("Latest Upstox REST latency above 1.5 seconds")
        if cooling:
            reasons.append("Upstox quota cooldown")
        return {**self.readings, "latest_upstox_latency_ms": latency, "background_reduction": reasons}
