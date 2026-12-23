"""RP2 request processing for HarpDevice streams and synchronous transports.

FastRequests consumes a prefix of the RX buffer and compacts the remainder.
A short tail needs more bytes. When defer is true, the stream task either
runs a pending handler and resumes at its reply, or passes the remainder
to the full decoder. Synchronous callers can always hand the remainder
to the full decoder instead. No completed WRITE is replayed.
"""

import asyncio

import micropython
from micropython import const

from .clock import _ticks_us

if "ptr8" not in globals():
    # Fallback for static analysis. Viper resolves the cast at compile time.
    def ptr8(obj):
        return obj


# Viper needs literal constants for machine integer arithmetic.
_HANDLED = const(1)
_REJECTED = const(2)
_FAILED = const(3)
_READ = const(1)
_WRITE = const(2)
_TIMESTAMP = const(16)
_SECONDS = const(8)
_TICKS = const(9)
_OPERATION_CONTROL = const(10)
_MUTE = const(16)
_DUMP_OR_RESERVED_MODE = const(0x0A)


class FastRequests:
    def __init__(self, dispatcher, rx, tx):
        self.bank = dispatcher.bank
        self.clock = dispatcher.clock
        # Direct-index the 8-bit address space. Unknown addresses still
        # consult the bank for registers installed after startup.
        self.entries = [None] * 256
        for reg in self.bank:
            if 0 <= reg.address < 256:
                self.entries[reg.address] = reg
        self.control = self.bank.get(_OPERATION_CONTROL)
        if type(rx) is not bytearray or type(tx) is not bytearray:
            raise TypeError("request buffers must be bytearrays")
        self.rx_capacity = len(rx)
        self.tx_capacity = len(tx)
        self.seq = self.clock._seq
        # The owner never resizes these buffers.
        self.rx = rx
        self.tx = tx
        self.limit = min(64, len(dispatcher.slabs.buf(0)))
        self.pending = 0  # Viper integer sentinel, otherwise a RegisterEntry
        self.result = 0
        self.remaining = 0
        self.defer = False

    @micropython.viper
    def process(self, size: int) -> int:
        """Return the combined reply length. Caller supplies at most len(rx) bytes."""
        rx = ptr8(self.rx)
        tx = ptr8(self.tx)
        capacity = int(self.tx_capacity)
        limit = int(self.limit)
        entries = self.entries
        clk = self.clock
        ctrl = self.control.storage
        if size < 0 or size > int(self.rx_capacity):
            raise ValueError("invalid request buffer")
        if not ctrl:
            raise ValueError("empty OperationControl")
        op = ptr8(ctrl)
        start = 0
        out = 0
        partial = 0
        # A USB callback can interrupt an anchor update. Let asyncio handle
        # the packet once the writer has published both fields.
        if int(self.seq[0]) & 1:
            self.defer = True
            self.remaining = size
            return 0
        result = int(self.result)
        while start < size:
            msg = rx[start] & 7
            if msg != _READ and msg != _WRITE:
                break
            if size - start < 2:
                partial = 1
                break
            n = rx[start + 1] + 2
            if n < 6 or n > limit:
                break
            if size - start < n:
                partial = 1
                break
            end = start + n - 1
            field = 0
            copy = 0
            address = rx[start + 2]
            # A resumed frame was already validated. Read the handler's
            # current storage, never call it twice or copy over its result.
            if result:
                reg = self.pending
                self.pending = 0
                self.result = 0
                if result == _FAILED:
                    result = 0
                    start = end + 1
                    continue
                storage = reg.storage  # type: ignore[attr-defined]
                # Viper: len() returns an object, int() makes it a machine int.
                length = int(len(storage))
                pt = int(reg.payload_type)  # type: ignore[attr-defined]
                error = result - _HANDLED
                result = 0
                if length + 12 > limit:
                    error = 1
            else:
                checksum = 0
                for i in range(start, end):
                    checksum += rx[i]
                if checksum & 255 != rx[end]:
                    break
                # Timestamped requests and nonstandard READs use the full parser.
                if rx[start + 4] & _TIMESTAMP or (msg == _READ and n != 6):
                    break
                reg = entries[address]
                if not reg:
                    reg = self.bank.get(address)
                    entries[address] = reg
                error = 1
                if reg and int(reg.access) & msg:
                    error = 0
                length = 0
                pt = 1
                if not error:
                    if msg == _READ:
                        handler = reg.on_read
                        if handler:
                            if address == _SECONDS and handler is self.bank._read_secs:
                                field = 5
                            elif address == _TICKS and handler is self.bank._read_ticks:
                                field = 9
                            else:
                                self.pending = reg
                                break
                    storage = reg.storage
                    length = int(len(storage))
                    if field and (
                        type(storage) is not bytearray
                        or length != (4 if field == 5 else 2)
                    ):
                        break
                    if msg == _WRITE:
                        if n != length + 6:
                            error = 1
                        elif reg.on_write:
                            if address != _OPERATION_CONTROL:
                                self.pending = reg
                                break
                            if reg.on_write is not self.bank._write_op:
                                break
                            if length != 1 or rx[start + 5] & _DUMP_OR_RESERVED_MODE:
                                break
                        # Never cast immutable data to a writable pointer.
                        if type(storage) is not bytearray:
                            break
                        copy = 1
                    pt = int(reg.payload_type)
            if error:
                length = 0
                pt = 1
                msg |= 8
            if out + 12 + length > capacity or length + 12 > limit:
                break
            # No fallback after this point. The write is committed exactly once.
            if length:
                data = ptr8(storage)
                if copy:
                    for i in range(length):
                        data[i] = rx[start + 5 + i]

            # RP2 ticks_us is a 30-bit counter. This runs on the anchor's
            # owning core, with second_ticker maintaining it once per second.
            secs = int(clk._seconds)
            delta = (int(_ticks_us()) - int(clk._epoch_us)) & 0x3FFFFFFF
            if delta >= 0x20000000:
                delta = 0
            if delta >= 1000000:
                secs += delta // 1000000
                delta %= 1000000
            ticks = delta >> 5
            tx[out] = msg
            tx[out + 1] = length + 10
            tx[out + 2] = address
            tx[out + 3] = rx[start + 3]
            tx[out + 4] = pt | _TIMESTAMP
            tx[out + 5] = secs
            tx[out + 6] = secs >> 8
            tx[out + 7] = secs >> 16
            tx[out + 8] = secs >> 24
            tx[out + 9] = ticks
            tx[out + 10] = ticks >> 8
            if field:
                for i in range(length):
                    data[i] = tx[out + field + i]
            if not (op[0] & _MUTE):
                for i in range(length):
                    tx[out + 11 + i] = data[i]
                checksum = 0
                for i in range(out, out + 11 + length):
                    checksum += tx[i]
                out += 12 + length
                tx[out - 1] = checksum
            start = end + 1

        if start == size or partial:
            self.defer = False
        else:
            self.defer = True
        if start and start < size:
            for i in range(size - start):
                rx[i] = rx[start + i]
        self.remaining = size - start
        return out


class StreamPump:
    """Single owner of the receive buffer. Serialize direct replies with queued events."""

    def __init__(self, transport, dispatcher, decoder):
        self.read = transport.read_some
        self.send = transport.write
        self.dispatcher = dispatcher
        self.decoder = decoder
        self.direct = False
        self.waiting = False
        self.flushed = asyncio.Event()

    async def write(self, data):
        # Only the TX task calls this. If it wakes during a direct write,
        # leave the event in flight until the transport is available again.
        if self.direct:
            self.flushed.clear()
            self.waiting = True
            await self.flushed.wait()
            self.waiting = False
        await self.send(data)

    async def _enqueue(self, data, size):
        # A backlog can include a continuous event stream. Join the FIFO
        # behind those events without waiting for the whole queue to empty.
        slabs = self.dispatcher.slabs
        queue = self.dispatcher.tx_q
        start = 0
        while start < size:
            end = start + data[start + 1] + 2
            idx = await slabs.lease()
            try:
                slabs.buf(idx)[: end - start] = data[start:end]
                slabs.set_length(idx, end - start)
                await queue.put(idx)
            except BaseException:
                slabs.release(idx)
                raise
            start = end

    async def _fallback(self, data):
        # Once the streaming decoder owns a partial frame it must see the
        # next bytes too. No RX slab is needed while this task owns data.
        dispatcher = self.dispatcher
        for frame in self.decoder.feed(data):
            try:
                await dispatcher._handle_one(frame, len(frame))
            except Exception:  # noqa: BLE001 — keep the pump alive
                dispatcher.errors += 1

    @micropython.native
    async def run(self):
        read = self.read
        send = self.send
        dispatcher = self.dispatcher
        queue = dispatcher.tx_q
        rx = bytearray(128)
        tx = bytearray(256)
        requests = FastRequests(dispatcher, rx, tx)
        process = requests.process
        incoming = memoryview(rx)
        first = incoming[:64]
        outgoing = memoryview(tx)
        # Cache single-frame views so regular requests don't allocate slices.
        views = [outgoing[:i] for i in range(65)]
        remaining = 0
        budget = 8
        while True:
            n = await read(incoming[remaining : remaining + 64] if remaining else first)
            if not n:
                await asyncio.sleep_ms(0)
                continue
            size = remaining + n
            while True:
                used = process(size)
                remaining = requests.remaining
                if used:
                    # Includes the slab currently being written by the TX
                    # task. Event writes arriving during send() wait above.
                    if queue.unfinished:
                        await self._enqueue(outgoing, used)
                    else:
                        self.direct = True
                        try:
                            await send(views[used] if used <= 64 else outgoing[:used])
                        finally:
                            self.direct = False
                            if self.waiting:
                                self.flushed.set()
                if not requests.defer:
                    break
                reg = requests.pending
                if not reg:
                    await self._fallback(incoming[:remaining])
                    while not self.decoder.idle():
                        n = await read(first)
                        if n:
                            await self._fallback(first[:n])
                        else:
                            await asyncio.sleep_ms(0)
                    remaining = 0
                    break
                try:
                    result = None
                    if rx[0] & 7 == _READ:
                        await reg.on_read(reg)  # type: ignore[attr-defined]
                    else:
                        payload = incoming[5 : rx[1] + 1]
                        result = await reg.on_write(reg, payload)  # type: ignore[attr-defined]
                    requests.result = _HANDLED if result is None else _REJECTED
                except Exception:  # noqa: BLE001 — keep the pump alive
                    dispatcher.errors += 1
                    requests.result = _FAILED
                size = remaining
            # Bound work even if both transport methods return immediately.
            budget -= 1
            if not budget:
                await asyncio.sleep_ms(0)
                budget = 8
