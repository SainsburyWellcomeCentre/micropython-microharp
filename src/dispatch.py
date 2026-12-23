"""Dispatch decoded Harp requests to registers and queue replies.

READ and successful WRITE replies carry current register storage.
Handlers run before sampling the reply timestamp. Validation failures
and handler rejections produce error replies unless muted. Mute is
checked after writes and suppresses replies independently of events.
An unmuted DUMP queues its WRITE reply, clears the trigger bit and
then sends a READ reply for each readable register.
"""

from .clock import Clock
from .framing import (
    MSG_FLAG_ERROR,
    MSG_READ,
    MSG_WRITE,
    PT_HAS_TIMESTAMP,
    encode_into,
)
from .queue import Queue
from .registers import (
    OP_DUMP,
    OP_MUTE_REPLIES,
    R_OPERATION_CONTROL,
    READ_ONLY,
    WRITE_ONLY,
    RegisterBank,
    RegisterEntry,
)
from .transport import SlabPool


class Dispatcher:
    """Owns the register bank, slab pool, and TX queue references."""

    __slots__ = (
        "bank",
        "clock",
        "default_port",
        "errors",
        "lock",
        "rx_q",
        "slabs",
        "tx_q",
    )

    def __init__(
        self,
        bank: RegisterBank,
        clock: Clock,
        rx_queue: Queue,
        tx_queue: Queue,
        slab_pool: SlabPool,
        default_port: int = 255,
    ):
        self.bank = bank
        self.clock = clock
        self.rx_q = rx_queue
        self.tx_q = tx_queue
        self.slabs = slab_pool
        self.default_port = default_port
        # Error counter: incremented on any handler exception.  Exposed for
        # apps that want to publish it in a register.  We deliberately do
        # NOT print, because stdout may be the Harp wire.
        self.errors = 0
        # Optional `_thread` lock guarding register storage against the
        # other core (set by HarpDevice.start_on_core1).  Held only around
        # the synchronous storage copy / store, never across an await.
        self.lock = None

    # ---- helpers ---------------------------------------------------------

    def _replies_muted(self):
        op = self.bank.get(R_OPERATION_CONTROL)
        return op is not None and (op.storage[0] & OP_MUTE_REPLIES)

    async def _send_error(
        self, msg_type: int, address: int, port: int, secs: int, ticks: int
    ):
        slab_idx = await self.slabs.lease()
        slab = self.slabs.buf(slab_idx)
        # Error reply: same operation, ERROR flag set, no payload (or zero).
        # `secs`/`ticks` are the request-processing timestamp captured by
        # the caller; do NOT recompute here — `slabs.lease()` may have
        # blocked, and the spec demands the request-processing time.
        n = encode_into(
            slab,
            msg_type | MSG_FLAG_ERROR,
            address,
            port,
            0x01,  # PT_U8 dummy
            payload=None,
            payload_len=0,
            ts_seconds=secs,
            ts_ticks=ticks,
        )
        self.slabs.set_length(slab_idx, n)
        await self.tx_q.put(slab_idx)

    async def _send_reg_reply(
        self, msg_type: int, reg: RegisterEntry, port: int, secs: int, ticks: int
    ):
        slab_idx = await self.slabs.lease()
        slab = self.slabs.buf(slab_idx)
        # See _send_error: timestamp comes from the caller, not from now().
        lock = self.lock
        if lock is not None:
            lock.acquire()
        try:
            n = encode_into(
                slab,
                msg_type,
                reg.address,
                port,
                reg.payload_type,
                payload=reg.storage,
                payload_len=len(reg.storage),
                ts_seconds=secs,
                ts_ticks=ticks,
            )
        finally:
            if lock is not None:
                lock.release()
        self.slabs.set_length(slab_idx, n)
        await self.tx_q.put(slab_idx)

    # ---- main loop -------------------------------------------------------

    async def run(self):
        # Cache bound methods so the inner loop is LOAD_FAST, not LOAD_ATTR.
        rx_get = self.rx_q.get
        slabs = self.slabs
        slabs_buf = slabs.buf
        slabs_length = slabs.length
        slabs_release = slabs.release
        task_done = self.rx_q.task_done
        handle_one = self._handle_one

        while True:
            slab_idx = await rx_get()
            try:
                await handle_one(slabs_buf(slab_idx), slabs_length(slab_idx))
            except Exception:  # noqa: BLE001
                # Don't kill the dispatcher; do not print() (stdout may be
                # the Harp wire).  Bump a counter the app can expose.
                self.errors = (self.errors + 1) & 0xFFFFFFFF
            finally:
                slabs_release(slab_idx)
                task_done()

    async def _handle_one(self, slab: bytearray, length: int):
        # The decoder validated the frame. Host timestamps are ignored, so
        # skip unpacking them and only make a payload view for valid writes.
        address = slab[2]
        port = slab[3]
        po = 11 if slab[4] & PT_HAS_TIMESTAMP else 5
        if length <= po:
            return
        # Strip error-bit if a host echo'd one back.
        op = slab[0] & 0x07

        reg = self.bank.get(address)

        if op == MSG_READ:
            # Validate — then run the handler immediately, before any reply
            # preparation (muted check, timestamp, slab lease, encode).
            if reg is None or not (reg.access & READ_ONLY):
                secs, ticks = self.clock.now()
                if not self._replies_muted():
                    await self._send_error(op, address, port, secs, ticks)
                return
            if reg.on_read is not None:
                await reg.on_read(reg)
            # Timestamp after handler — reflects when the value was sampled.
            secs, ticks = self.clock.now()
            if not self._replies_muted():
                await self._send_reg_reply(MSG_READ, reg, port, secs, ticks)

        elif op == MSG_WRITE:
            # Validate — no handler runs on a bad request.
            if (
                reg is None
                or not (reg.access & WRITE_ONLY)
                or length - po - 1 != len(reg.storage)
            ):
                secs, ticks = self.clock.now()
                if not self._replies_muted():
                    await self._send_error(op, address, port, secs, ticks)
                return
            # Run the handler immediately — before any reply preparation.
            payload_mv = memoryview(slab)[po : length - 1]
            err = None
            if reg.on_write is not None:
                err = await reg.on_write(reg, payload_mv)
            else:
                lock = self.lock
                if lock is not None:
                    lock.acquire()
                reg.storage[:] = payload_mv
                if lock is not None:
                    lock.release()
            # Timestamp after write completes — reply carries write-done time.
            secs, ticks = self.clock.now()
            muted = self._replies_muted()
            if err is not None:
                if not muted:
                    await self._send_error(op, address, port, secs, ticks)
                return
            # Spec ordering: WRITE reply first, then DUMP messages (if any).
            if not muted:
                await self._send_reg_reply(MSG_WRITE, reg, port, secs, ticks)
            if address == R_OPERATION_CONTROL and (reg.storage[0] & OP_DUMP):
                # DUMP is a one-shot trigger: clear it *before* the dump so
                # the OperationControl READ inside the dump shows it clear
                # (spec: Read replies MUST clear DUMP).
                reg.storage[0] = reg.storage[0] & ~OP_DUMP
                if not muted:
                    await self._dump_all_registers(port)

        else:
            # MSG_EVENT received from host?  Not defined; ignore.
            return

    async def _dump_all_registers(self, port: int):
        """Emit one READ reply per register in the bank.  Each carries
        its own timestamp (the moment that register was sampled), per
        Harp convention for DUMP replies."""
        for r in self.bank:
            if not (r.access & READ_ONLY):
                # Write-only register — skip in DUMP.
                continue
            if r.on_read is not None:
                await r.on_read(r)
            secs, ticks = self.clock.now()
            await self._send_reg_reply(MSG_READ, r, port, secs, ticks)


async def dispatch_task(dispatcher: Dispatcher):
    await dispatcher.run()
