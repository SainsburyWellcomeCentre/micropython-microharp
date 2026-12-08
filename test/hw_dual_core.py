# On-device script (MicroPython, RP2040 / RP2350 only).
# pyright: reportAttributeAccessIssue=false, reportMissingImports=false
"""Dual-core hardware checks: framework on core 1, test driver on core 0.

Install the package, then run this file from the host:

    mpremote cp -r src/ :lib/microharp
    mpremote run test/hw_dual_core.py

No Harp host is needed: core 1 runs a real HarpDevice over an in-memory
transport that core 0 feeds with request frames and drains of replies.

Edges on TEST_PIN are made by switching its internal pull-up / pull-down
only (never driven as an output), so it is harmless if something is wired
to it; pick any GPIO your board does not use.

Checks:
  1. Platform facts the dual-core design relies on: which core runs
     `micropython.schedule` callbacks, and whether a pin IRQ set up on
     core 1 fires (on MicroPython 1.29 it does not).
  2. Dispatcher on core 1 answers READ / WRITE requests sent from core 0.
  3. `add_posted_event` from busy core 0 → EVENTs in order, timestamps
     never going backwards.
  4. `write_reg` / `read_reg` consistency.
  5. Pin IRQ (bound on core 0) → TaskSequence transition on core 1 via
     the Mailbox; bind_pin_event refuses to run on core 1.
  6. Clock seqlock under a core-1 task re-anchoring as fast as it can:
     raw two-field reads on core 0 tear, `timestamp_now()` never does.
  7. Reply round-trip latency with core 0 busy-polling, napping, and
     churning the GC (compare: ~4.3 ms single-core on RP2350 @ 150 MHz).
"""

import asyncio
import gc
import time
import _thread
import micropython
from machine import Pin, mem32

from microharp import HarpDevice, PT_U8, PT_U16
from microharp.framing import encode_into, FrameDecoder, parse_header, MSG_READ, MSG_WRITE, MSG_EVENT
from microharp.registers import R_WHO_AM_I, R_OPERATION_CONTROL, OP_OP_MODE_MASK, OP_OP_MODE_ACTIVE

TEST_PIN = 14  # any GPIO not used by the board; only its pulls are switched
PROBE_PIN = 15  # second unused GPIO for the core-1 IRQ probe (must differ)
WHO = 0x1234
A_POST = 40
A_SETPOINT = 43


def drive(level, n=TEST_PIN):
    # Edge without driving the pad: flip the internal pull.  Re-init keeps
    # the pin's IRQ configuration.
    Pin(n, Pin.IN, Pin.PULL_UP if level else Pin.PULL_DOWN)


def core_id():
    return mem32[0xD0000000]  # SIO CPUID: 0 or 1 (same address on RP2040 / RP2350)


passed = 0
failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("PASS", label)
    else:
        failed += 1
        print("FAIL", label)


# ---------------------------------------------------------------------------
# In-memory transport: core 0 pushes request bytes, core 1 writes replies.
# Shared lists are guarded by a _thread lock (no GIL on rp2).
# ---------------------------------------------------------------------------


class LoopTransport:
    def __init__(self):
        self.lock = _thread.allocate_lock()
        self.inbox = []
        self.outbox = bytearray()

    # core 0 side
    def send(self, frame):
        with self.lock:
            self.inbox.append(bytes(frame))

    def take(self):
        if not self.outbox:  # unlocked peek: no allocation while polling
            return b""
        with self.lock:
            out = bytes(self.outbox)
            self.outbox[:] = b""
        return out

    # core 1 side (HarpDevice transport API)
    async def read_some(self, buf):
        while True:
            with self.lock:
                data = self.inbox.pop(0) if self.inbox else None
            if data is not None:
                n = len(data)
                buf[:n] = data
                return n
            await asyncio.sleep_ms(1)

    async def write(self, mv):
        with self.lock:
            self.outbox.extend(mv)


tp = LoopTransport()
dec = FrameDecoder(max_payload=64)


def frame(msg, addr, pt, payload=b""):
    buf = bytearray(64)
    n = encode_into(buf, msg, addr, 255, pt, payload=payload, payload_len=len(payload))
    return buf[:n]


def replies(timeout_ms=200, want=1):
    """Collect decoded frames → list of (msg, addr, payload, secs, ticks)."""
    out = []
    t0 = time.ticks_ms()
    while len(out) < want and time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
        data = tp.take()
        if data:
            for mv in dec.feed(data):
                mt, addr, _, _, _, secs, ticks, po, pl = parse_header(mv)
                out.append((mt & 0x07, addr, bytes(mv[po : po + pl]), secs, ticks))
        else:
            time.sleep_ms(1)
    return out


# ---------------------------------------------------------------------------
# Device + core-1 setup
# ---------------------------------------------------------------------------

device = HarpDevice(None, who_am_i=WHO)
post = device.add_posted_event(A_POST, PT_U8, name="Posted")
device.add_register(A_SETPOINT, PT_U16, name="Setpoint")

probe = {}  # written by core 1 before the loop starts, read by core 0 after `ready`
seq_log = bytearray(4)  # [entries into A, entries into B]


async def _state_a():
    seq_log[0] += 1
    await asyncio.sleep(60)


async def _state_b():
    seq_log[1] += 1
    await asyncio.sleep(60)


sequence = device.add_task_sequence(states={"A": _state_a, "B": _state_b})

# Clock hammer: flips the anchor between two equivalent pairs once per
# loop iteration (thousands of re-anchors per second, vs. ~5/s in real
# use).  Enabled by core 0 via hammer[0].
hammer = bytearray(1)


@device.task
async def _clock_hammer():
    clk = device.clock
    while True:
        if hammer[0]:
            s = clk._seconds
            e = clk._epoch_us
            clk._store(s - 1, time.ticks_add(e, -1_000_000))
            clk._store(s, e)
        await asyncio.sleep_ms(0)


def setup(dev):
    probe["core1"] = core_id()

    # (a) where does micropython.schedule run when called from core 1?
    probe["sched"] = -1

    def _cb(_):
        probe["sched"] = core_id()

    micropython.schedule(_cb, 0)
    t0 = time.ticks_ms()
    while probe["sched"] < 0 and time.ticks_diff(time.ticks_ms(), t0) < 200:
        time.sleep_ms(1)

    # (b) pin IRQ enabled on core 1 — does it fire, and on which core?
    pin = Pin(PROBE_PIN, Pin.IN, Pin.PULL_DOWN)
    time.sleep_ms(2)
    probe["irq"] = -1

    def _irq(_p):
        probe["irq"] = core_id()

    pin.irq(handler=_irq, trigger=Pin.IRQ_RISING, hard=True)
    drive(1, PROBE_PIN)
    time.sleep_ms(5)
    drive(0, PROBE_PIN)
    time.sleep_ms(5)
    pin.irq(handler=None)

    # (c) bind_pin_event must refuse to run on core 1.
    try:
        dev.bind_pin_event(pin, address=None, on_irq=lambda v: None, trigger=Pin.IRQ_RISING)
        probe["guard"] = 0
    except RuntimeError:
        probe["guard"] = 1
    dev.transport = tp
    probe["ready"] = 1


# The real binding, on core 0: pin edges drive the TaskSequence through the
# Mailbox, whose ring is drained on core 1.
device.bind_pin_event(
    Pin(TEST_PIN, Pin.IN, Pin.PULL_DOWN),
    address=None,
    sequence=sequence,
    level_state={1: "A", 0: "B"},
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
)


def rtt_us(k=50, churn=False, nap_us=0):
    worst = 0
    tot = 0
    for _ in range(k):
        if churn:
            _junk = [bytearray(128) for _ in range(30)]
        t = time.ticks_us()
        tp.send(frame(MSG_READ, R_WHO_AM_I, PT_U16))
        while True:
            data = tp.take()
            if data:
                list(dec.feed(data))
                break
            if nap_us:
                time.sleep_us(nap_us)  # application-like: core 0 not spinning
            if time.ticks_diff(time.ticks_us(), t) > 1_000_000:
                print("  no reply in 1 s: inbox %d, outbox %d, core1_error %r, dispatcher errors %d"
                      % (len(tp.inbox), len(tp.outbox), device.core1_error, device.dispatcher.errors))
                return -1, -1
        dt = time.ticks_diff(time.ticks_us(), t)
        tot += dt
        worst = max(worst, dt)
    return tot // k, worst


# Everything core 0 does after start_on_core1 lives inside main(): new
# *module globals* created while core 1 runs would resize this module's
# globals dict under core 1's feet (no GIL) and make its name lookups fail
# with spurious NameErrors.  Locals are safe.


def main():
    print("core 0 id:", core_id())
    device.start_on_core1(setup)

    t0 = time.ticks_ms()
    while "ready" not in probe and device.core1_error is None and time.ticks_diff(time.ticks_ms(), t0) < 3000:
        time.sleep_ms(5)
    if device.core1_error is not None:
        raise device.core1_error
    check(probe.get("core1") == 1, "start_on_core1 runs on core 1")
    print("  micropython.schedule from core 1 ran on core:", probe.get("sched"))
    print("  pin IRQ enabled on core 1 serviced on core:", probe.get("irq"), "(-1 = never fired)")
    check(probe.get("guard") == 1, "bind_pin_event refuses to run on core 1")
    time.sleep_ms(50)  # let the loop start

    # ---- 2. READ / WRITE ---------------------------------------------------------
    tp.send(frame(MSG_READ, R_WHO_AM_I, PT_U16))
    r = replies()
    check(r and r[0][:3] == (MSG_READ, R_WHO_AM_I, WHO.to_bytes(2, "little")), "READ WhoAmI answered from core 1")

    op = device.read_reg(R_OPERATION_CONTROL)[0]
    op = (op & ~OP_OP_MODE_MASK) | OP_OP_MODE_ACTIVE
    tp.send(frame(MSG_WRITE, R_OPERATION_CONTROL, PT_U8, bytes([op])))
    r = replies()
    check(r and r[0][:2] == (MSG_WRITE, R_OPERATION_CONTROL), "WRITE OperationControl → Active")
    replies(100, want=99)  # discard any heartbeat traffic

    # ---- 3. posted events from a busy core 0 ----------------------------------------
    N = 50
    for i in range(N):
        post(i)
        x = 0
        for _ in range(300):  # busy work between posts
            x += 1
        if i % 10 == 0:
            _junk = [bytearray(64) for _ in range(20)]  # GC pressure
    got = [f for f in replies(1000, want=N + 5) if f[1] == A_POST]
    vals = [f[2][0] for f in got]
    check(vals == list(range(N)), "posted events arrive complete and in order (%d/%d)" % (len(vals), N))
    stamps = [f[3] * 31250 + f[4] for f in got]
    check(all(b >= a for a, b in zip(stamps, stamps[1:])), "posted event timestamps never go backwards")

    # ---- 4. write_reg / read_reg ------------------------------------------------------
    device.write_reg(A_SETPOINT, 0xBEEF)
    tp.send(frame(MSG_READ, A_SETPOINT, PT_U16))
    r = [f for f in replies(200, want=1) if f[1] == A_SETPOINT]
    check(r and r[0][2] == b"\xef\xbe", "write_reg on core 0 visible to READ on core 1")
    tp.send(frame(MSG_WRITE, A_SETPOINT, PT_U16, b"\x01\x02"))
    replies(200, want=1)
    check(device.read_reg(A_SETPOINT) == b"\x01\x02", "WRITE on core 1 visible to read_reg on core 0")

    # ---- 5. pin IRQ → TaskSequence via Mailbox -----------------------------------------
    drive(1)
    time.sleep_ms(50)
    check(seq_log[0] == 1 and sequence._cur_state == "A", "pin rising edge → TaskSequence state A on core 1")
    drive(0)
    time.sleep_ms(50)
    check(seq_log[1] == 1 and sequence._cur_state == "B", "pin falling edge → TaskSequence state B on core 1")

    # ---- 6. clock seqlock under a racing writer -----------------------------------------
    clk = device.clock
    S0, E0 = clk._seconds, clk._epoch_us  # hammer off → stable reference pair
    hammer[0] = 1
    time.sleep_ms(20)
    raw_torn = 0
    back = 0
    prev = 0
    t0 = time.ticks_ms()
    n = 0
    while time.ticks_diff(time.ticks_ms(), t0) < 1500:
        # Unprotected two-field read: every anchor the writers publish lies on
        # one timeline, so a consistent pair has epoch - E0 == (s - S0) seconds.
        s = clk._seconds
        e = clk._epoch_us
        if time.ticks_diff(e, E0) != (s - S0) * 1_000_000:
            raw_torn += 1
            if raw_torn <= 3:
                print("  torn sample: s-S0=%d  e-E0=%d us" % (s - S0, time.ticks_diff(e, E0)))
        secs, ticks = device.timestamp_now()
        tot = secs * 31250 + ticks
        if tot < prev:
            back += 1
        prev = tot
        n += 1
    hammer[0] = 0
    print("  %d reads: %d torn raw (seconds, epoch) pairs" % (n, raw_torn))
    check(back == 0, "timestamp_now() on core 0 never goes backwards under re-anchoring (%d)" % back)

    # ---- 7. reply latency --------------------------------------------------------------
    replies(100, want=99)
    m, w = rtt_us()
    print("  RTT core0 busy-poll : mean %d us, worst %d us" % (m, w))
    m, w = rtt_us(nap_us=200)
    print("  RTT core0 napping   : mean %d us, worst %d us" % (m, w))
    m, w = rtt_us(churn=True)
    print("  RTT with GC churn   : mean %d us, worst %d us" % (m, w))

    check(device.core1_error is None, "core 1 loop still alive (%r)" % (device.core1_error,))
    print()
    print("Summary: %d pass, %d fail" % (passed, failed))


main()
