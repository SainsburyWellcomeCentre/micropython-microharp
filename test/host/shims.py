"""Minimal MicroPython substitutes for CPython."""

import asyncio
import importlib.util
import sys
import time as _t
import types
from pathlib import Path

# ---- micropython shim ------------------------------------------------------
mp = types.ModuleType("micropython")
mp.const = lambda x: x
mp.native = lambda fn: fn
# Intentionally NO `viper` attribute — framing falls back to plain-Python checksum.
sys.modules["micropython"] = mp

# ---- machine shim ----------------------------------------------------------
# microharp/__init__.py re-exports led/device/transport, which import
# `from machine import Pin/UART` at module load.  CPython has no `machine`,
# so we install a tiny stub.  These tests don't drive any GPIO.
machine = types.ModuleType("machine")


class _Pin:
    OUT = 0
    IN = 1
    PULL_UP = 2
    PULL_DOWN = 3
    IRQ_RISING = 4
    IRQ_FALLING = 8

    def __init__(self, pin, mode=None, pull=None, *, value=0):
        self.number = pin
        self.level = value

    def value(self, level=None):
        if level is not None:
            self.level = int(level)
        return self.level

    def irq(self, *a, **kw):
        return None


class _UART:
    def __init__(self, *a, **kw):
        pass

    def irq(self, *a, **kw):
        return None

    def read(self, *a):
        return b""

    def any(self):
        return 0


machine.Pin = _Pin
machine.UART = _UART
sys.modules["machine"] = machine

# ---- time shim -------------------------------------------------------------

if not hasattr(_t, "ticks_us"):
    _epoch_ns = _t.monotonic_ns()
    _t.ticks_us = lambda: (_t.monotonic_ns() - _epoch_ns) // 1000 & 1073741823
    _t.ticks_ms = lambda: (_t.monotonic_ns() - _epoch_ns) // 1000000 & 1073741823
    _t.ticks_diff = lambda a, b: a - b
    _t.ticks_add = lambda t, d: t + d

# ---- asyncio.ThreadSafeFlag shim -------------------------------------------
# MicroPython-only class.  CPython's asyncio has no equivalent.  We
# substitute a thin auto-clearing wrapper around asyncio.Event so the
# Clock constructor (which instantiates one) doesn't blow up.
if not hasattr(asyncio, "ThreadSafeFlag"):

    class _ThreadSafeFlagShim(asyncio.Event):
        async def wait(self) -> bool:  # type: ignore[override]
            await super().wait()
            self.clear()
            return True

    asyncio.ThreadSafeFlag = _ThreadSafeFlagShim

# Make the package in src/ importable as `microharp`.
ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("microharp", ROOT / "src" / "__init__.py")
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["microharp"] = _pkg
_spec.loader.exec_module(_pkg)
