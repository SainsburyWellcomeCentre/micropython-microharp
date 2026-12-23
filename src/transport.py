"""Stream transports, slab pool, and RX/TX tasks.

CdcTransport wraps a buffered CDC interface. UartTransport wraps a UART.
Both use StreamTransport for asynchronous reads and writes. For a
dedicated Harp CDC on RP2 see microharp.usb_cdc.

The queued path passes indices into a pool of preallocated bytearrays.
"""

import asyncio

from micropython import const

from .framing import FrameDecoder
from .queue import Queue

# Slab size: enough header (5) + timestamp (6) + payload (up to ~50) + cs (1).
DEFAULT_SLAB_SIZE = const(64)
DEFAULT_SLAB_COUNT = const(16)


# ---------------------------------------------------------------------------
# Slab pool
# ---------------------------------------------------------------------------


class SlabPool:
    """Reuse fixed-size bytearrays for queued messages.

    Each slab carries a `length` field tracking how many bytes are valid.
    `lease()` blocks (asynchronously) when exhausted.
    """

    __slots__ = ("_avail", "_free", "_lengths", "_slabs")

    def __init__(self, count: int = DEFAULT_SLAB_COUNT, size: int = DEFAULT_SLAB_SIZE):
        self._slabs = [bytearray(size) for _ in range(count)]
        self._lengths = [0] * count
        self._free = list(range(count))
        # asyncio.Event used as a "non-empty" signal; we use a Semaphore-ish
        # pattern by setting on release and clearing when we drain to empty.
        self._avail = asyncio.Event()
        self._avail.set()

    async def lease(self):
        while not self._free:
            self._avail.clear()
            await self._avail.wait()
        return self._free.pop()

    def lease_nowait(self):
        """Returns slab index, or -1 if pool is exhausted.

        Safe to call from soft IRQ / scheduled callback context — does NOT
        await and does NOT touch asyncio internals beyond a list pop.
        """
        if not self._free:
            return -1
        return self._free.pop()

    def release(self, idx: int):
        self._free.append(idx)
        self._avail.set()

    def buf(self, idx: int):
        return self._slabs[idx]

    def view(self, idx: int, length=None):
        if length is None:
            length = self._lengths[idx]
        return memoryview(self._slabs[idx])[:length]

    def set_length(self, idx: int, length: int):
        self._lengths[idx] = length

    def length(self, idx: int):
        return self._lengths[idx]


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


class StreamTransport:
    """Generic transport over any object with stream semantics
    (`readinto`, `write`, ideally `fileno`) — UART, custom CDC interface,
    BLE-as-stream, etc.

    Uses MicroPython's `asyncio.StreamReader` / `StreamWriter`, which
    register the underlying object with the event-loop's poll/select
    wait set.  A task awaiting `read_some` wakes within one scheduler
    iteration of bytes becoming available — no fixed 1 ms polling.

    Falls back to a non-blocking-readinto + sleep_ms(0) loop on objects
    whose wrapper construction raises TypeError or AttributeError.
    """

    __slots__ = ("_reader", "_s", "_writer")

    def __init__(self, stream):
        self._s = stream
        try:
            self._reader = asyncio.StreamReader(stream)  # type: ignore[attr-defined]  # missing from MicroPico stubs
            self._writer = asyncio.StreamWriter(stream, {})  # type: ignore[attr-defined]
        except (TypeError, AttributeError):
            self._reader = None
            self._writer = None

    async def read_some(self, buf: bytearray | memoryview):
        if self._reader is not None:
            return await self._reader.readinto(buf)  # type: ignore[attr-defined]
        s = self._s
        while True:
            n = s.readinto(buf)
            if n:
                return n
            await asyncio.sleep_ms(0)

    async def write(self, mv: memoryview):
        if self._writer is not None:
            self._writer.write(mv)
            await self._writer.drain()
            return
        s = self._s
        n = 0
        total = len(mv)
        while n < total:
            written = s.write(mv[n:])
            if written is None:
                await asyncio.sleep_ms(0)
                continue
            n += written
            if n < total:
                await asyncio.sleep_ms(0)


# Naming aliases — same behaviour, different intent at the call site.
class UartTransport(StreamTransport):
    """Harp over a `machine.UART` — set baud high enough for your traffic
    (921600+ recommended).  Use `UART(..., timeout=0)` for non-blocking RX."""



class CdcTransport(StreamTransport):
    """Harp over an application-managed CDC interface.

    On RP2 with runtime USB and usb-device-cdc::

        import usb.device
        import usb.device.cdc
        REPL = False
        cdc = usb.device.cdc.CDCInterface(timeout=0)
        usb.device.get().init(cdc, builtin_driver=REPL)
        transport = CdcTransport(cdc)

    Set REPL = True before init to retain a separate USB REPL.
    """



# ---------------------------------------------------------------------------
# RX task
# ---------------------------------------------------------------------------


async def usb_rx_task(
    transport: StreamTransport,
    decoder: FrameDecoder,
    rx_queue: Queue,
    slab_pool: SlabPool,
    *,
    chunk: int = 64,
):
    """Read raw bytes from `transport`, feed `decoder`, enqueue completed
    frames as slab indices onto `rx_queue`.

    The decoder's internal buffer holds the last frame; we copy it into a
    leased slab so it survives until the dispatcher consumes it.
    """
    chunk_buf = bytearray(chunk)
    chunk_mv = memoryview(chunk_buf)
    # Bind hot attributes once.
    read_some = transport.read_some
    feed = decoder.feed
    lease = slab_pool.lease
    buf_of = slab_pool.buf
    set_length = slab_pool.set_length
    rx_put = rx_queue.put

    while True:
        n = await read_some(chunk_mv)
        if n <= 0:
            continue
        for frame_mv in feed(chunk_mv[:n]):
            length = len(frame_mv)
            idx = await lease()
            slab = buf_of(idx)
            slab[:length] = frame_mv
            set_length(idx, length)
            await rx_put(idx)


# ---------------------------------------------------------------------------
# TX task
# ---------------------------------------------------------------------------


async def usb_tx_task(
    transport: StreamTransport,
    tx_queue: Queue,
    slab_pool: SlabPool,
    *,
    hi_queue: Queue | None = None,
):
    """Drain `tx_queue` (and optional `hi_queue`) and write to the transport.

    Keep a single slab in flight. Releasing it immediately after write
    unblocks waiting producers, and join() waits for actual completion.
    """
    write = transport.write
    view = slab_pool.view
    release = slab_pool.release
    while True:
        queue = hi_queue if hi_queue is not None and not hi_queue.empty() else tx_queue
        idx = await queue.get()
        try:
            await write(view(idx))
        finally:
            release(idx)
            queue.task_done()
