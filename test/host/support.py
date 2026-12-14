"""Shared register, dispatcher and asyncio fixtures."""

import asyncio
from collections import namedtuple

from microharp.clock import Clock
from microharp.dispatch import Dispatcher
from microharp.framing import (
    MSG_WRITE,
    encode_into,
    parse_header,
)
from microharp.registers import (
    R_DEVICE_NAME,
    R_RESET_DEV,
    RegisterBank,
    install_common_registers,
)
from microharp.transport import SlabPool

Core = namedtuple("Core", "bank dispatcher slabs tx_q clock reboots")


def make_core(nvm=None, **kw):
    """Build an isolated dispatcher with a record of requested reboots."""
    clock = Clock()
    bank = RegisterBank()
    slabs = SlabPool(count=64, size=64)
    tx_q = asyncio.Queue(64)
    reboots = []
    install_common_registers(
        bank, clock=clock, tx_q=tx_q, slab_pool=slabs, nvm=nvm, reboot=lambda: reboots.append(1), **kw
    )
    dispatcher = Dispatcher(bank, clock, asyncio.Queue(4), tx_q, slabs)
    return Core(bank, dispatcher, slabs, tx_q, clock, reboots)


def drain(slabs, tx_q):
    """Decode pending replies and return their buffers to the pool."""
    replies = []
    while not tx_q.empty():
        idx = tx_q.get_nowait()
        try:
            frame = memoryview(slabs.buf(idx))[: slabs.length(idx)]
            msg, addr, _, _, _, _, _, offset, size = parse_header(frame)
            replies.append((msg, addr, bytes(frame[offset : offset + size])))
        finally:
            slabs.release(idx)
            tx_q.task_done()
    return replies


async def request(core, msg, addr, pt, payload=None):
    """Send a frame to a Core fixture or a HarpDevice and collect all replies."""
    idx = await core.slabs.lease()
    try:
        buf = core.slabs.buf(idx)
        n = encode_into(buf, msg, addr, 255, pt, payload=payload, payload_len=len(payload) if payload else 0)
        await core.dispatcher._handle_one(buf, n)
    finally:
        core.slabs.release(idx)
    replies = drain(core.slabs, core.tx_q)
    if msg == MSG_WRITE and addr in (R_RESET_DEV, R_DEVICE_NAME):
        # Allow the deferred reboot callback to run after draining TX.
        await asyncio.sleep(0.12)
    return replies


async def spin(coro, turns=4):
    """Let a background task work for a few loop turns and join it on exit."""
    task = asyncio.create_task(coro)
    try:
        for _ in range(turns):
            await asyncio.sleep(0)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
