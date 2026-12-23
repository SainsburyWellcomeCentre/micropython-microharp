"""Harp synchronization clock.

Use a dedicated sync UART carrying AA AF and a little-endian U32 seconds
counter once per second. The decoder currently assumes the header is valid.
sync_task tries an RX-idle IRQ first, then a stream reader or polling.
See docs/ARCHITECTURE.md for timing compensation and free-running ticks.
"""

import asyncio
import struct
import sys
import time

import micropython
from micropython import const

if "ptr32" not in globals():
    # Fallback for static analysis and non-viper contexts.
    def ptr32(_addr):
        return (0,)


_native = getattr(micropython, "native", lambda fn: fn)

# ---------------------------------------------------------------------------
# Fast tick source.  On RP2040 / RP2350 we read the hardware TIMERAWL register
# directly via viper — this skips the MicroPython VM call overhead that
# `time.ticks_us()` carries.  Borrowed from SainsburyWellcomeCentre/microharp
# clock.py.  Falls back to `time.ticks_us()` everywhere else.
# ---------------------------------------------------------------------------

_machine_str = getattr(sys.implementation, "_machine", "")
_RP2350 = sys.platform == "rp2" and "RP2350" in _machine_str
_RP2040 = sys.platform == "rp2" and not _RP2350

# Viper's ptr32() requires a compile-time integer LITERAL — it cannot
# resolve a Python name like `_TIMER_TIMERAWL` at viper-compile time
# (you get "can't assign to expression").  So we install one of two
# platform-specific variants with the address spelled inline.
#
# 30-bit mask: keeps the return value inside MicroPython's small-int
# window (~30 bits on 32-bit ports).  Without the mask, the raw TIMERAWL
# register exceeds small-int range ~17.9 minutes after boot, at which
# point every read boxes a big-int — fatal in hard IRQ context
# (MemoryError).  The 30-bit period matches `time.ticks_us`, so
# `time.ticks_diff` / `time.ticks_add` semantics are unchanged.

if _RP2040:
    try:

        @micropython.viper
        def _ticks_us() -> int:
            return int(ptr32(0x40054028)[0]) & 0x3FFFFFFF

    except (AttributeError, NameError, SyntaxError):
        _ticks_us = time.ticks_us
elif _RP2350:
    try:

        @micropython.viper
        def _ticks_us() -> int:
            return int(ptr32(0x400B0028)[0]) & 0x3FFFFFFF

    except (AttributeError, NameError, SyntaxError):
        _ticks_us = time.ticks_us
else:
    _ticks_us = time.ticks_us

# 32 us per Harp tick → 31250 ticks per second.
US_PER_TICK = const(32)
TICKS_PER_SECOND = const(31250)

_SYNC_B0 = const(0xAA)
_SYNC_B1 = const(0xAF)


def _decode_sync_seconds(buf):
    """Decode a 6-byte Harp sync packet's little-endian U32 seconds field.

    Packet layout is: 0xAA 0xAF [seconds:U32 little-endian].  The 32-bit
    value begins immediately after the two-byte sync header.
    """
    return buf[2] | (buf[3] << 8) | (buf[4] << 16) | (buf[5] << 24)


# apply_sync subtracts this fixed offset and the supplied latency from
# the first-byte time. The RX-idle handler accounts for packet duration
# separately before handing the estimate to the task.
SYNC_OFFSET_US = const(672)

# Readers re-anchor the clock themselves only once the anchor is this
# stale (2**28 us ≈ 268 s), i.e. when nothing calls `Clock.maintain()`.
_RENORM_US = const(268_435_456)


class TickBroadcaster:
    """Per-subscriber asyncio.Event broadcaster.

    Single producer fires `fire()` on every second rollover; each subscriber
    waits on its own Event so a slow consumer can't block another.
    """

    __slots__ = ("_subs",)

    def __init__(self):
        self._subs = []

    def subscribe(self):
        ev = asyncio.Event()
        self._subs.append(ev)
        return ev

    def fire(self):
        for ev in self._subs:
            ev.set()


class Clock:
    """Holds sync state and provides timestamp queries.

    Timestamp queries return a (seconds, ticks) tuple.

    Threading:
        Writers — `apply_sync()`, `set_seconds()`, `maintain()` — must all
        run on the core that owns the asyncio loop (they do: sync_task,
        the dispatcher, and second_ticker).  They publish the
        `(_seconds, _epoch_us)` anchor pair under a seqlock (`_seq`, odd
        while a write is in progress).

        Readers — `now()`, `now_into()`, `ts_at()` — never write the
        anchor (except for a far-overdue fallback re-anchor when nothing
        calls `maintain()`), so they are safe to call from the *other*
        core while the framework runs on core 1.  Do not call them from
        a hard IRQ on the owner core: a reader that preempts a writer
        gives up after a few retries and may see a torn pair.
    """

    __slots__ = (
        "_epoch_us",  # ticks_us() at the start of `_seconds`
        # Hard-IRQ scratch: array.array('I', [t_first_byte_us, packet_seq])
        "_irq_buf",
        "_last_sync_us",
        "_seconds",  # seconds value at _epoch_us
        "_seq",  # array.array('I', [n]) — seqlock counter, odd = write in progress
        "_synced",
        # Per-tick timestamp snapshot (for heartbeat / LED / any periodic
        # consumer that needs the second-boundary timestamp without
        # picking up asyncio wake jitter).  See apply_sync / second_ticker.
        "_tick_secs",  # array.array('I', [secs])  — captured at tick-fire time
        "_unsync_timeout_us",
        "sync_flag",  # ThreadSafeFlag set by sync IRQ (wakes sync_task)
        "synced_event",  # set/cleared as sync gained/lost
        "tick",  # TickBroadcaster fired on second rollover
    )

    def __init__(self, unsync_timeout_ms: int = 1500):
        import array

        self._seconds = 0
        self._epoch_us = _ticks_us()
        self._seq = array.array("I", [0])
        self._synced = False
        self._last_sync_us = 0
        self._unsync_timeout_us = unsync_timeout_ms * 1000
        self.tick = TickBroadcaster()
        self.synced_event = asyncio.Event()
        # Slot 0: ticks_us at most recent first-byte arrival.
        # Slot 1: monotonic packet counter (lets sync_task detect new arrivals).
        self._irq_buf = array.array("I", [0, 0])
        # IRQ→task wake.  ThreadSafeFlag (not asyncio.Event) because the
        # producer is a hard IRQ — Event.set() would corrupt the asyncio
        # scheduler's wait list when called from that context.
        self.sync_flag = asyncio.ThreadSafeFlag()
        # Tick-time snapshot (see __slots__ comment).
        self._tick_secs = array.array("I", [0])

    # -- queries -------------------------------------------------------------

    @property
    def synced(self):
        return self._synced

    def now(self):
        """Return (seconds, ticks). Allocates a tuple — for hot paths use
        `now_into` to write into a pre-allocated bytearray instead."""
        return self._compute()

    def now_into(self, out: bytearray, offset: int = 0):
        """Write 6 bytes (U32 seconds LE, U16 ticks LE) into `out[offset:]`.
        `out` must have at least `offset + 6` bytes."""
        secs, ticks = self._compute()
        struct.pack_into("<IH", out, offset, secs & 0xFFFFFFFF, ticks & 0xFFFF)

    def _compute(self):
        return self.ts_at(_ticks_us())

    @_native
    def ts_at(self, t_us: int):
        """Translate a `_ticks_us()` value into Harp `(seconds, ticks)`.

        Read-only and seqlock-consistent — safe from either core.  `t_us`
        must not be more than ~268 s away from the anchor; `maintain()`
        (driven by second_ticker) keeps the anchor within ~1 s of now.
        """
        seq = self._seq
        # Seqlock read.  Bounded retries: a reader that preempted the
        # writer on the same core (hard IRQ) would otherwise spin forever.
        # Real writers run ≤ ~5×/s, so a cross-core reader needs at most
        # one retry; 64 only matters under a pathological writer.
        tries = 0
        while True:
            s0 = seq[0]
            secs = self._seconds
            epoch = self._epoch_us
            if (not (s0 & 1) and seq[0] == s0) or tries >= 64:
                break
            tries += 1
        delta_us = time.ticks_diff(t_us, epoch)
        delta_us = max(delta_us, 0)
        if delta_us >= 1_000_000:
            if delta_us >= _RENORM_US:
                # Nobody is calling maintain() (bare Clock, no
                # second_ticker): fall back to re-anchoring here so
                # ticks_diff never wraps (it does at 2**29 us ≈ 537 s).
                self.maintain()
            extra = delta_us // 1_000_000
            delta_us -= extra * 1_000_000
            secs = (secs + extra) & 0xFFFFFFFF
        return secs, delta_us // US_PER_TICK

    # -- anchor writers (owner core only) -------------------------------------

    def _store(self, seconds: int, epoch_us: int):
        seq = self._seq
        seq[0] = (seq[0] + 1) & 0xFFFF  # odd → write in progress
        self._seconds = seconds & 0xFFFFFFFF
        self._epoch_us = epoch_us
        seq[0] = (seq[0] + 1) & 0xFFFF  # even → stable

    def maintain(self):
        """Advance the anchor by whole elapsed seconds so it stays within
        1 s of now.  Called by `second_ticker`; owner core only."""
        delta_us = time.ticks_diff(_ticks_us(), self._epoch_us)
        if delta_us >= 1_000_000:
            extra = delta_us // 1_000_000
            self._store(
                self._seconds + extra, time.ticks_add(self._epoch_us, extra * 1_000_000)
            )

    # -- IRQ-side hook -------------------------------------------------------

    def irq_record_first_byte(self):
        """Hard-IRQ-safe.  Stamp first-byte arrival time and bump the seq.

        The handler does *only* this: no UART reads, no parsing, no
        ThreadSafeFlag.set(). The built-in sync task uses its own RX-idle
        callback to record the time and signal the waiting task.

        The seq mask is 0xFFFF (16 bits) — large enough that the consumer
        will never confuse old vs. new in practice, and small enough that
        the increment + mask stays inside MicroPython small-int range
        (no big-int allocation in IRQ context).
        """
        self._irq_buf[0] = _ticks_us()
        self._irq_buf[1] = (self._irq_buf[1] + 1) & 0xFFFF

    def irq_seq(self):
        return self._irq_buf[1]

    def irq_first_byte_us(self):
        return self._irq_buf[0]

    # -- Sync-task side ------------------------------------------------------

    def apply_sync(
        self, t_first_byte_us: int, encoded_seconds: int, *, latency_us: int = 0
    ):
        """Discipline the clock to a freshly-arrived sync packet.

        `t_first_byte_us` estimates first-byte arrival from the RX-idle
        IRQ or the task wake time.  Pass an additional
        `latency_us` to shift the epoch backward by a known constant
        offset — useful when measurements show e.g. ~100 µs of consistent
        delay between physical byte arrival and IRQ entry.
        """
        self._store(
            encoded_seconds,
            time.ticks_add(t_first_byte_us, -(SYNC_OFFSET_US + latency_us)),
        )
        self._last_sync_us = _ticks_us()
        if not self._synced:
            self._synced = True
            self.synced_event.set()
        # Snapshot the second value as of this boundary BEFORE firing the
        # tick — heartbeat / LED read this snapshot at their own pace and
        # therefore see the boundary timestamp regardless of asyncio wake
        # jitter (which can spike to hundreds of ms under USB-drain back-
        # pressure, dispatcher DUMPs, etc.).  Fire the broadcaster.  Wake
        # arrives at consumers within one scheduler iteration; the value
        # they read is the value captured at *this* line.
        self._tick_secs[0] = self._seconds
        self.tick.fire()

    def set_seconds(self, seconds: int, *, anchor_us=None, latency_us: int = 0):
        """Re-anchor the clock so that at `anchor_us` (default: now), the
        seconds counter equals `seconds`.  Used by writes to the
        TimestampSecond register.  `latency_us` lets you compensate for
        the known constant latency between request-processing and this
        call (e.g. ~100 µs of dispatch + handler overhead) — the anchor
        is shifted back by that amount so subsequent `now()` queries
        return values aligned with the caller's intended moment.
        """
        if anchor_us is None:
            anchor_us = _ticks_us()
        self._store(seconds, time.ticks_add(anchor_us, -latency_us))

    def check_sync_loss(self):
        """Returns True if the synced flag transitioned to False."""
        if not self._synced:
            return False
        if time.ticks_diff(_ticks_us(), self._last_sync_us) > self._unsync_timeout_us:
            self._synced = False
            self.synced_event.clear()
            return True
        return False


# ---------------------------------------------------------------------------
# sync_task — IRQ-driven where the port supports it
# ---------------------------------------------------------------------------

# Sync packet duration at 100 kbaud (6 bytes × 10 bits / 100 000 bps = 600 µs).
# Used to backdate from end-of-burst (RXIDLE) to start-of-first-byte.
_SYNC_PACKET_US = const(600)


async def sync_task(uart, clock: Clock, *, baudrate: int = 100_000):
    """Drain a UART carrying Harp sync packets and update `clock`.

    The RX-idle IRQ estimates first-byte time by subtracting the packet
    duration from the end of a burst. Without this IRQ, a stream reader
    or polling loop captures time when the task observes the data.
    Scheduling delays affect the fallback timestamp.

    `baudrate` is used only to compute the back-dated offset for the IRQ
    path, in case you run the sync line at a non-standard rate.
    """
    buf = bytearray(11)  # 6 bytes expected; over-sized is fine
    mv = memoryview(buf)

    # Bytes-per-second × 10 bits each ⇒ µs/byte = 10_000_000 / baudrate.
    # Total packet duration in µs:
    packet_us = (10 * 6 * 1_000_000) // baudrate

    # ---- Try to install IRQ_RXIDLE handler -------------------------------
    irq_installed = False
    if hasattr(uart, "IRQ_RXIDLE"):
        try:
            # Pre-bind every callable used in the IRQ body so the handler
            # body performs no attribute lookups — protects against
            # bound-method allocation on MicroPython builds without the
            # LOAD_METHOD optimization (fatal in hard IRQ).
            _buf = clock._irq_buf
            _ticks = _ticks_us
            _add = time.ticks_add
            _flag_set = clock.sync_flag.set

            def _idle_irq(u, _b=_buf, _t=_ticks, _a=_add, _pus=packet_us, _s=_flag_set):
                # End-of-burst → back-date to start of first byte.  Mask
                # is 0xFFFF (small-int safe, no IRQ allocation).
                _b[0] = _a(_t(), -_pus)
                _b[1] = (_b[1] + 1) & 0xFFFF
                _s()

            uart.irq(handler=_idle_irq, trigger=uart.IRQ_RXIDLE, hard=True)
            irq_installed = True
        except (TypeError, OSError):
            pass  # port refused hard=True or this trigger; fall through

    # Polling fallback uses StreamReader so the asyncio loop wakes the
    # task as soon as the UART has bytes — no fixed 1 ms latency.
    sreader = None
    sreader_readinto = None
    if not irq_installed:
        try:
            sreader = asyncio.StreamReader(uart)  # type: ignore[attr-defined]  # missing from MicroPico stubs
            if hasattr(sreader, "readinto"):
                sreader_readinto = sreader.readinto  # type: ignore[attr-defined]
            else:
                sreader = None
        except (TypeError, AttributeError):
            sreader = None  # port doesn't support stream wrapping

    while True:
        # ---- Wait for a packet --------------------------------------------
        if irq_installed:
            # Auto-clearing wait — wakes within one scheduler iteration of
            # the IRQ.  Timestamp was already captured *inside* the IRQ.
            await clock.sync_flag.wait()
            t_first = clock.irq_first_byte_us()
        elif sreader_readinto is not None:
            # Stream-based wait: loop wakes as soon as bytes arrive.
            await sreader_readinto(mv[:1])
            t_first = _ticks_us()
        else:
            # Last-resort polling — kept for ports without stream support.
            while not uart.any():
                await asyncio.sleep_ms(1)
            t_first = _ticks_us()

        # ---- Read the rest of the packet ----------------------------------
        if irq_installed:
            # IRQ already fired at end-of-burst — full packet is in the FIFO.
            got = 0
            while got < 6:
                n = uart.readinto(mv[got:6])
                if n:
                    got += n
                else:
                    break
            if got < 6:
                continue
        elif sreader_readinto is not None:
            await sreader_readinto(mv[1:6])
        else:
            deadline = time.ticks_add(_ticks_us(), 5000)
            got = 0
            while got < 6 and time.ticks_diff(deadline, _ticks_us()) > 0:
                n = uart.readinto(mv[got:6])
                if n:
                    got += n
                else:
                    await asyncio.sleep_ms(0)
            if got < 6:
                continue

        # if buf[0] != _SYNC_B0 or buf[1] != _SYNC_B1:
        #     # Bad header — flush and resync.
        #     while uart.any():
        #         uart.read(1)
        #     continue

        secs = _decode_sync_seconds(buf)

        clock.apply_sync(t_first, secs, latency_us=1160)


# ---------------------------------------------------------------------------
# second_ticker — fires `clock.tick` on every second-boundary crossing,
# whether the device is synced or running on its free-running local clock.
# This is what gives the heartbeat task and LED a 1 Hz wake source even
# when no sync master is attached (Device.md §R_OPERATION_CTRL says
# HEARTBEAT_EN MUST emit every second).
# ---------------------------------------------------------------------------


async def second_ticker(clock: Clock, *, poll_ms: int = 20):
    """Watch `clock.now()[0]` for changes; fire `clock.tick` on each new
    second when no sync master is attached.

    When `clock.synced` is True, the sync IRQ → `apply_sync` path owns
    tick firing (with µs-level boundary precision).  This task then just
    keeps `last` aligned so we don't fire spuriously when sync drops.

    When unsynced, this task sleeps until close to the next boundary,
    then polls at `poll_ms`, so heartbeat/LED phase still lags the
    local-clock boundary by at most that many ms while using far fewer
    wakeups than a fixed-rate loop.
    """
    last = clock.now()[0]
    # While synced, `apply_sync` drives second ticks.  We only need a
    # low-rate maintenance loop to keep `last` aligned and detect sync loss.
    synced_check_ms = 200
    while True:
        clock.check_sync_loss()
        # Keep the anchor within 1 s of now so `now()` stays read-only
        # (and therefore safe to call from the other core).
        clock.maintain()

        if clock.synced:
            # apply_sync owns the tick path while synced.
            last = clock.now()[0]
            await asyncio.sleep_ms(synced_check_ms)
            continue

        s, ticks = clock.now()
        if s != last:
            last = s
            # Snapshot before firing so consumers see this boundary's
            # value regardless of when they wake up (see apply_sync
            # for the synced-path version of this comment).
            clock._tick_secs[0] = s
            clock.tick.fire()

        # Adaptive schedule: sleep until we enter a `poll_ms` guard window
        # before the next second, then poll at `poll_ms` cadence.
        ticks_to_next = (TICKS_PER_SECOND - 1) - ticks
        ms_to_next = (ticks_to_next * US_PER_TICK) // 1000
        if ms_to_next > poll_ms:
            sleep_ms = ms_to_next - poll_ms
        else:
            sleep_ms = poll_ms
        await asyncio.sleep_ms(sleep_ms)
