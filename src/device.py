"""HarpDevice — top-level orchestrator with high-level helpers.

Replaces the boilerplate of wiring up Clock, RegisterBank, SlabPool,
queues, transport, dispatcher, sync/LED/heartbeat tasks, and event
sources.  Application code becomes:

    from microharp import HarpDevice, CdcTransport, PT_U8, READ_ONLY, EVENT
    from machine import Pin, UART
    from usb.device.cdc import CDCInterface
    import usb.device

    cdc = CDCInterface(baudrate=1_000_000, timeout=0, txbuf=2048, rxbuf=512)
    usb.device.get().init(cdc, builtin_driver=True)

    device = HarpDevice(
        transport   = CdcTransport(cdc),
        sync_uart   = UART(1, baudrate=100_000, rx=Pin(5)),
        led_pin     = Pin(25, Pin.OUT),
        who_am_i    = 1234,
        device_name = b"my-harp",
    )

    @device.on_read(address=32, payload_type=PT_U8, name="DigitalInput")
    async def read_di(reg):
        reg.storage[0] = button.value()

    device.bind_pin_event(button, address=32, payload_type=PT_U8,
                          trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING)

    @device.task
    async def my_extra_loop():
        while True:
            await asyncio.sleep(1)
            ...

    asyncio.run(device.run())
"""

import asyncio
import time

try:
    from asyncio import Queue  # type: ignore[attr-defined]  # missing from MicroPico stubs
except (ImportError, AttributeError):
    from .queue import Queue  # fallback for bare RP2 / stripped MicroPython builds

from .clock import Clock, sync_task, second_ticker
from .registers import (
    R_HARP_VERSION_H,
    R_HARP_VERSION_L,
    R_VERSION,
    RegisterEntry,
    RegisterBank,
    READ_ONLY,
    WRITE_ONLY,
    READ_WRITE,
    EVENT,
    R_DEVICE_NAME,
    R_OPERATION_CONTROL,
    OP_OP_MODE_MASK,
    DEVICE_NAME_LEN,
    install_common_registers,
)
from .nvm import Nvm, apply_boot_state
from .framing import FrameDecoder
from .transport import (
    StreamTransport,
    SlabPool,
    usb_rx_task,
    usb_tx_task,
    DEFAULT_SLAB_COUNT,
    DEFAULT_SLAB_SIZE,
)
from .dispatch import Dispatcher, dispatch_task
from .events import EventSource, Mailbox
from .framing import payload_elem_size
from .led import led_task
from .heartbeat import heartbeat_task

from machine import Pin, UART


# Sentinel used by bind_pin_event(level_state=...) and bind_state_register(mapping=...)
# to distinguish "this key is absent → no transition" from "this key maps to None →
# transition to the idle state".  Module-private; users never see it.
_NO_TRANSITION = object()


def _core_num() -> int:
    """Index of the calling core on RP2 (SIO CPUID), else 0."""
    try:
        import sys

        if sys.platform == "rp2":
            from machine import mem32

            return mem32[0xD0000000]  # SIO CPUID — same address on RP2040 / RP2350
    except Exception:
        pass
    return 0


def _semver(v) -> tuple:
    """Normalize a `(major, minor[, patch])` tuple to 3 elements."""
    return (v[0], v[1], v[2] if len(v) > 2 else 0)


class HarpDevice:
    """Assembles all components and runs them.

    Parameters
    ----------
    transport :
        Any object exposing `read_some(buf) -> int` and `write(mv) -> None`
        (CdcTransport, UartTransport, or your own).  May be None if it is
        assigned to `device.transport` before run() (e.g. in the
        `start_on_core1` setup, so its IRQ lands on core 1).
    sync_uart : machine.UART | None
        UART receiving 100 kbaud Harp sync packets.  None disables sync.
    led_pin : machine.Pin | None
        Status LED.  None disables the LED task.
    who_am_i, fw_version, hw_version, harp_version, device_name, serial_number :
        Identity broadcast in the standard registers.  Versions are
        `(major, minor)` or `(major, minor, patch)` tuples.
    core_id : bytes
        Up to 3 chars, R_VERSION CORE_ID field (default zeros).
    interface_hash : bytes
        20-byte SHA-1 of the device.yml, R_VERSION INTERFACE_HASH field
        (default zeros = host skips schema validation).
    uid : bytes | None
        R_UID (≤ 16 bytes).  None → `machine.unique_id()`.
    tag : bytes
        R_TAG (≤ 8 bytes), e.g. a short git hash.
    nvm_path : str | None
        File used as non-volatile storage for R_DEVICE_NAME and any
        register added with the NONVOLATILE access flag.  None (default)
        means no NVM: R_RESET_DEV SAVE / RST_EE reply with an error and
        DeviceName writes keep the default.
    slab_count, slab_size, rx_q_size, tx_q_size :
        Resource sizing for the slab pool and queues.
    """

    def __init__(
        self,
        transport: StreamTransport | None,
        *,
        sync_uart: UART | None = None,
        led_pin: Pin | None = None,
        who_am_i: int = 0,
        fw_version: tuple = (1, 0),
        hw_version: tuple = (1, 0),
        harp_version: tuple = (1, 13),
        device_name: bytes = b"harp-mpy",
        serial_number: int = 0,
        core_id: bytes = b"",
        interface_hash: bytes = b"",
        uid: bytes | None = None,
        tag: bytes = b"",
        nvm_path: str | None = None,
        slab_count: int = DEFAULT_SLAB_COUNT,
        slab_size: int = DEFAULT_SLAB_SIZE,
        rx_q_size: int = 8,
        tx_q_size: int = 16
    ):

        self.clock = Clock()
        self.bank = RegisterBank()
        self.slabs = SlabPool(slab_count, slab_size)
        self.rx_q = Queue(rx_q_size)
        self.tx_q = Queue(tx_q_size)
        self.transport = transport
        self.sync_uart = sync_uart
        self.led_pin = led_pin
        self.decoder = FrameDecoder(max_payload=slab_size - 12)
        self.nvm = Nvm(nvm_path) if nvm_path else None

        fw = _semver(fw_version)
        hw = _semver(hw_version)
        harp = _semver(harp_version)
        install_common_registers(
            self.bank,
            who_am_i=who_am_i,
            fw_major=fw[0],
            fw_minor=fw[1],
            fw_patch=fw[2],
            hw_major=hw[0],
            hw_minor=hw[1],
            hw_patch=hw[2],
            harp_major=harp[0],
            harp_minor=harp[1],
            harp_patch=harp[2],
            core_id=core_id,
            interface_hash=interface_hash,
            device_name=device_name,
            serial_number=serial_number,
            uid=uid,
            tag=tag,
            clock=self.clock,
            tx_q=self.tx_q,
            slab_pool=self.slabs,
            nvm=self.nvm,
        )
        self.dispatcher = Dispatcher(self.bank, self.clock, self.rx_q, self.tx_q, self.slabs)

        self._user_tasks = []  # list of coroutines or factories
        self._event_sources = []  # list of EventSource instances

        # IRQ → asyncio deferral (micropython.schedule single-core, a ring
        # drained on core 1 in dual-core mode).
        self.mailbox = Mailbox()
        # Dual-core state, set by start_on_core1().
        self.reg_lock = None
        self.core1_error = None

        # A CdcTransport exposing set_line_state_cb is hooked up in run()
        # so the device drops to STANDBY on DTR-high (no stale events from
        # a previous session) — pattern adopted from microharp v2.

    def _line_state_cb(self, line_state: int):
        """Called by the CDC stack on DTR/RTS state change.

        DTR-high (bit 0) means the host has just opened the port.  Clear
        OP_MODE to STANDBY and disable heartbeat — the host will write
        OperationControl explicitly when it wants events.
        """
        if line_state & 0x01:
            op = self.bank.get(R_OPERATION_CONTROL)
            if op is not None:
                op.storage[0] &= ~OP_OP_MODE_MASK  # → STANDBY

    # ------------------------------------------------------------------
    # Register HOFs
    # ------------------------------------------------------------------

    def add_register(
        self,
        address: int,
        payload_type: int,
        *,
        n_elements: int = 1,
        access: int = READ_WRITE,
        on_read=None,
        on_write=None,
        name: str = ""
    ):
        """Create and register a RegisterEntry; return it."""
        reg = RegisterEntry(address, payload_type, n_elements, access, on_read=on_read, on_write=on_write, name=name)
        self.bank.add(reg)
        return reg

    def set_name(self, name: str):
        """Set the default DeviceName (max 24 chars, null-padded to 25 bytes).

        A name stored in NVM (written by the host) overrides this at run().
        """
        encoded = name.encode("ascii")[: DEVICE_NAME_LEN - 1]
        reg = self.bank.get(R_DEVICE_NAME)
        assert reg is not None  # installed by install_common_registers()
        reg.storage[:] = encoded + bytes(DEVICE_NAME_LEN - len(encoded))

    def set_harp_version(self, version: tuple):
        """Set the HARP_VERSION registers and the Version register's PROTOCOL field.

        `version` is `(major, minor)` or `(major, minor, patch)`.
        """
        version = _semver(version)
        reg_h = self.bank.get(R_HARP_VERSION_H)
        reg_l = self.bank.get(R_HARP_VERSION_L)
        reg_v = self.bank.get(R_VERSION)
        assert reg_h is not None and reg_l is not None and reg_v is not None  # installed by install_common_registers()
        reg_h.storage[0] = version[0]
        reg_l.storage[0] = version[1]
        reg_v.storage[0] = version[0]
        reg_v.storage[1] = version[1]
        reg_v.storage[2] = version[2]

    # Typed shortcuts (just sugar over add_register with PT_* preset).
    def add_u8(self, address: int, **kw):
        from .framing import PT_U8

        return self.add_register(address, PT_U8, **kw)

    def add_u16(self, address: int, **kw):
        from .framing import PT_U16

        return self.add_register(address, PT_U16, **kw)

    def add_u32(self, address: int, **kw):
        from .framing import PT_U32

        return self.add_register(address, PT_U32, **kw)

    def add_s8(self, address: int, **kw):
        from .framing import PT_S8

        return self.add_register(address, PT_S8, **kw)

    def add_s16(self, address: int, **kw):
        from .framing import PT_S16

        return self.add_register(address, PT_S16, **kw)

    def add_float(self, address: int, **kw):
        from .framing import PT_FLOAT

        return self.add_register(address, PT_FLOAT, **kw)

    def on_read(self, address: int, payload_type: int, *, n_elements: int = 1, name: str = ""):
        """Decorator: declare an async read handler.

        Creates the register if it doesn't exist (READ_ONLY by default);
        otherwise just attaches the handler::

            @device.on_read(address=32, payload_type=PT_U8)
            async def read_di(reg):
                reg.storage[0] = pin.value()
        """

        def deco(fn):
            reg = self.bank.get(address)
            if reg is None:
                if payload_type is None:
                    raise ValueError("payload_type required for new register")
                reg = self.add_register(address, payload_type, n_elements=n_elements, access=READ_ONLY, name=name)
            else:
                reg.access |= READ_ONLY
            reg.on_read = fn
            return fn

        return deco

    def on_write(self, address: int, payload_type: int, *, n_elements: int = 1, name: str = ""):
        """Decorator: declare an async write handler.

        The handler signature is `async def(reg, payload_mv) -> err_or_None`.
        Returning a non-None error number sends a WRITE_ERROR reply.
        """

        def deco(fn):
            reg = self.bank.get(address)
            if reg is None:
                if payload_type is None:
                    raise ValueError("payload_type required for new register")
                reg = self.add_register(address, payload_type, n_elements=n_elements, access=WRITE_ONLY, name=name)
            else:
                reg.access |= WRITE_ONLY
            reg.on_write = fn
            return fn

        return deco

    # ------------------------------------------------------------------
    # Event source HOFs
    # ------------------------------------------------------------------

    def add_event_source(self, address: int, payload_type: int, *, port: int = 255, ring_size: int = 16, pack=None):
        """Create + return an EventSource for an application register.

        `pack(payload_word, scratch) -> n_bytes` controls how the IRQ's
        32-bit word becomes the on-wire payload.  Default packs as U8.
        """
        # If no register exists, create one as READ_ONLY|EVENT.
        if self.bank.get(address) is None:
            self.add_register(address, payload_type, access=READ_ONLY | EVENT, name="event_%d" % address)

        # Pass `bank` so the source can self-gate on Active mode (Device.md
        # §Operation Mode: events MUST NOT be sent in Standby).
        src = EventSource(
            address,
            payload_type,
            self.clock,
            self.tx_q,
            self.slabs,
            port=port,
            ring_size=ring_size,
            pack=pack,
            bank=self.bank,
        )
        self._event_sources.append(src)
        return src

    def add_periodic_event(self, address: int, payload_type: int, period_ms: int, *, pack=None, port: int = 255):
        """Emit an EVENT for `address` every `period_ms` ms.

        Implemented as a drift-corrected asyncio task — no `machine.Timer`
        is consumed, and the body runs in normal task context (so you
        could swap in any logic you like by setting a custom `pack`).
        Wake jitter is bounded by the asyncio loop period (~1 ms typical,
        well below Harp's 32 µs tick where it matters).  Timestamp
        accuracy is preserved because `EventSource.emit()` captures
        `_ticks_us()` *inside the call*, not at the scheduler wake.

        For sub-millisecond precision (kHz sampling, encoder polling,
        etc.) construct your own `machine.Timer` and call the returned
        EventSource's `.emit(payload_word)` from its callback.

        Returns the EventSource.
        """
        src = self.add_event_source(address, payload_type, port=port, pack=pack)

        async def _periodic(_src=src, _bank=self.bank, _addr=address, _period_ms=period_ms):
            # Drift-corrected: aim for an absolute deadline that advances
            # by exactly `_period_ms` each iteration, regardless of how
            # long the work took.
            deadline = time.ticks_add(time.ticks_ms(), _period_ms)
            while True:
                reg = _bank.get(_addr)
                if reg is not None:
                    _src.emit(reg.storage[0])
                wait = time.ticks_diff(deadline, time.ticks_ms())
                if wait > 0:
                    await asyncio.sleep_ms(wait)
                else:
                    # Fell behind by more than a period — resync the
                    # deadline so we don't spin emitting back-to-back.
                    deadline = time.ticks_ms()
                deadline = time.ticks_add(deadline, _period_ms)

        self._user_tasks.append(_periodic)
        return src

    def bind_pin_event(
        self,
        pin: Pin,
        *,
        address=None,
        payload_type=None,
        trigger: int,
        hard: bool = True,
        port: int = 255,
        name: str = "",
        on_read=None,
        on_irq=None,
        task=None,
        active_level: int = 0,
        sequence=None,
        level_state=None
    ):
        """Wire a `machine.Pin` to a Harp register: read + event in one call.

        This single call does everything an input-pin register needs:

          1. Creates the register at `address` (READ_ONLY | EVENT) if it
             doesn't already exist, with the given `name`.
          2. Mirrors the current pin level into the register's storage so
             READ requests return a sensible value immediately.
          3. Installs an `on_read` handler that refreshes storage from
             `pin.value()` on every host READ — unless you pass a custom
             `on_read` (or had one declared on the register already, e.g.
             via `@device.on_read`), in which case yours wins.
          4. Installs a hard IRQ on `trigger` that captures the pin level
             at the IRQ moment and queues a Harp EVENT with that exact
             timestamp.  Falls back to soft IRQ on ports without `hard=`.

        Example::

            device.bind_pin_event(button,
                                  address=32, payload_type=PT_U8,
                                  trigger=Pin.IRQ_RISING|Pin.IRQ_FALLING,
                                  name="DigitalInput")

        Optional `on_irq(level)` is invoked from the same hard IRQ after
        the Harp event is emitted, with the captured pin level (0/1) the
        EVENT will carry.  Runs in **hard IRQ context** — it MUST be
        allocation-free and MUST NOT touch asyncio internals.

        Optional `task` is a coroutine factory (callable returning a
        coroutine).  When the pin transitions to `active_level`, the
        framework starts a new task from `task()`; on the opposite
        transition it cancels that task.  Create/cancel happen via
        `micropython.schedule` — the IRQ stays allocation-free and no
        always-on controller task is added.  `active_level` defaults to
        0 (active-low, matches `Pin.PULL_UP`).  Example::

            async def worker():
                while True:
                    print("running")
                    await asyncio.sleep_ms(200)

            device.bind_pin_event(button, ..., task=worker)

        Optional `sequence` (a `TaskSequence`) drives a multi-state
        machine from the same IRQ.  Requires `level_state`, a dict
        mapping pin level (0/1) to state name::

            sequence = device.add_task_sequence(states={"A": taskA, "B": taskB})
            device.bind_pin_event(button, ...,
                                  sequence=sequence,
                                  level_state={0: "A", 1: "B"})

        `task=` and `sequence=` are mutually exclusive.

        Pass `address=None` to skip the register and event-emission setup —
        the pin then acts as a pure trigger (use `on_irq=`, `task=`, or
        `sequence=` to react to edges) and no Harp EVENT is sent on each
        edge.

        Returns the underlying EventSource (or None when address=None).
        """
        from .framing import PT_U8

        # rp2 enables the GPIO bank interrupt only in core 0's NVIC, but a
        # pin.irq() made on core 1 routes the pin to core 1 — where it then
        # never fires (verified on MicroPython 1.29 / RP2350).  Fail loudly.
        if _core_num() != 0:
            raise RuntimeError("bind_pin_event: call on core 0 (rp2 GPIO IRQs set up on core 1 never fire)")

        if payload_type is None:
            payload_type = PT_U8

        # When address is None, skip register creation and event emission
        # — the pin becomes a pure IRQ trigger.  Otherwise, create the
        # source (and the register if needed).
        if address is not None:
            existing = self.bank.get(address)
            src = self.add_event_source(address, payload_type, port=port)
            reg = self.bank.get(address)
            if existing is None and name and reg is not None:
                reg.name = name

            # Mirror current level into storage so reads return current state.
            try:
                if reg is not None:
                    reg.storage[0] = pin.value()
            except Exception:
                pass

            # Install on_read.  Caller's explicit on_read wins; otherwise, if
            # nothing was set yet, install a refresh-from-pin reader.
            if on_read is not None and reg is not None:
                reg.on_read = on_read
            elif reg is not None and reg.on_read is None:

                async def _refresh(r, _p=pin):
                    r.storage[0] = _p.value()

                reg.on_read = _refresh

            _emit = src.emit  # bound method, created once here
        else:
            src = None
            _emit = None  # no event emission on this pin

        # Hard IRQ — every call goes through pre-bound default args so
        # the body performs no attribute lookups (and therefore no
        # bound-method allocation, which is fatal in hard IRQ context on
        # MicroPython builds without LOAD_METHOD optimization).
        _pin_value = pin.value  # bound method, created once here

        # If `task=` was given, build a `_task_hook(level)` that schedules
        # the create/cancel via micropython.schedule.  asyncio.create_task
        # and Task.cancel allocate / touch the run queue and so cannot run
        # in hard IRQ context — micropython.schedule defers them to the
        # next safe main-loop point (no extra always-on task needed).
        # `sequence=` + `level_state=` is the multi-state alternative; it
        # routes each IRQ to sequence(level_state.get(level)).  The
        # sequence's __call__ is itself a single pre-bound schedule call.
        if task is not None and sequence is not None:
            raise ValueError("pass at most one of task=, sequence=")
        _task_hook = None
        if sequence is not None:
            if level_state is None:
                raise ValueError("sequence= requires level_state= mapping")
            _lc = sequence
            _ls = level_state

            def _sequence_hook(level, _l=_lc, _ls=_ls, _nt=_NO_TRANSITION):
                s = _ls.get(level, _nt)
                if s is not _nt:
                    _l(s)

            _task_hook = _sequence_hook

        elif task is not None:
            _factory = task
            _active = active_level
            _state = [None]  # 1-cell mutable holder for the live Task
            _create_task = asyncio.create_task

            def _sequence_cb(level, _f=_factory, _a=_active, _st=_state, _ct=_create_task):
                cur = _st[0]
                if level == _a:
                    if cur is None or cur.done():
                        _st[0] = _ct(_f())
                else:
                    if cur is not None and not cur.done():
                        cur.cancel()
                    _st[0] = None

            # Mailbox.call = micropython.schedule on one core; a ring drained
            # by a core-1 task in dual-core mode (see start_on_core1).
            _call = self.mailbox.call
            _fid = self.mailbox.register(_sequence_cb)

            def _schedule_hook(level, _c=_call, _id=_fid):
                _c(_id, level)

            _task_hook = _schedule_hook

        # Compose the final IRQ handler with up to 2 hooks (on_irq + _task_hook).
        # Hand-roll each arity so the no-hook and 1-hook paths stay byte-identical
        # to before — extra branches in the IRQ body would defeat the purpose of
        # pre-binding the calls.  When `_emit is None` (address=None case), the
        # Harp-event emission is skipped entirely.
        if _emit is not None:
            if on_irq is None:
                if _task_hook is None:

                    def _irq_emit(p, _e=_emit, _v=_pin_value):
                        _e(_v())

                    _irq_handler = _irq_emit
                else:

                    def _irq_emit_task(p, _e=_emit, _v=_pin_value, _h=_task_hook):
                        v = _v()
                        _e(v)
                        _h(v)

                    _irq_handler = _irq_emit_task
            elif _task_hook is None:

                def _irq_emit_cb(p, _e=_emit, _v=_pin_value, _h=on_irq):
                    v = _v()
                    _e(v)
                    _h(v)

                _irq_handler = _irq_emit_cb
            else:

                def _irq_emit_cb_task(p, _e=_emit, _v=_pin_value, _h1=on_irq, _h2=_task_hook):
                    v = _v()
                    _e(v)
                    _h1(v)
                    _h2(v)

                _irq_handler = _irq_emit_cb_task

        else:
            # No event emission (address=None).  At least one of on_irq /
            # _task_hook must be present for the pin to do anything.
            if on_irq is None:
                if _task_hook is None:
                    raise ValueError("address=None requires on_irq, task, or sequence")

                def _irq_task(p, _v=_pin_value, _h=_task_hook):
                    _h(_v())

                _irq_handler = _irq_task
            elif _task_hook is None:

                def _irq_cb(p, _v=_pin_value, _h=on_irq):
                    _h(_v())

                _irq_handler = _irq_cb
            else:

                def _irq_cb_task(p, _v=_pin_value, _h1=on_irq, _h2=_task_hook):
                    v = _v()
                    _h1(v)
                    _h2(v)

                _irq_handler = _irq_cb_task

        kw = {"handler": _irq_handler, "trigger": trigger}
        try:
            pin.irq(hard=hard, **kw)
        except TypeError:
            pin.irq(**kw)
        return src

    # ------------------------------------------------------------------
    # Manual emission helpers
    # ------------------------------------------------------------------

    async def emit(self, address: int, payload, payload_type: int | None = None):
        """Push an ad-hoc EVENT message for `address`.

        `payload` may be:
          - a bytes-like (`bytes` / `bytearray` / `memoryview`) — used as-is
          - an int / float — packed per `payload_type` (or the register's
            declared type if `payload_type` is None)
          - a list / tuple of scalars — packed as N elements of that type

        Use when you don't have an IRQ source — e.g. emitting from a
        polling task or in response to a subsystem callback.  Timestamp
        is captured at the moment of this call (not at IRQ).
        """
        from .framing import MSG_EVENT, encode_into

        reg = self.bank.get(address)
        if reg is None:
            raise ValueError("no register at %d" % address)
        pt = payload_type if payload_type is not None else reg.payload_type

        if isinstance(payload, (bytes, bytearray, memoryview)):
            buf_payload = payload
        else:
            from .framing import _pack_value

            buf_payload = _pack_value(payload, pt)

        secs, ticks = self.clock.now()
        idx = await self.slabs.lease()
        buf = self.slabs.buf(idx)
        n = encode_into(
            buf,
            MSG_EVENT,
            address,
            255,
            pt,
            payload=buf_payload,
            payload_len=len(buf_payload),
            ts_seconds=secs,
            ts_ticks=ticks,
        )
        self.slabs.set_length(idx, n)
        await self.tx_q.put(idx)

    def bind_event_register(self, address: int, payload_type: int, *, n_elements: int = 1, name: str = ""):
        """Create a `READ_ONLY | EVENT` register and return an
        `async emit(value)` closure.

        No always-on drain task — every call enqueues one EVENT frame
        via the standard ad-hoc emit path.  The returned closure bakes
        in the address and payload type so the caller passes only the
        value::

            emit_error = device.bind_event_register(0x22, PT_U8, name="Error")
            ...
            await emit_error(1)        # send EVENT 0x22 with payload byte 1
        """
        if self.bank.get(address) is None:
            self.add_register(
                address,
                payload_type,
                n_elements=n_elements,
                access=READ_ONLY | EVENT,
                name=name,
            )

        async def _emit(value, _self=self, _addr=address, _pt=payload_type):
            await _self.emit(_addr, value, _pt)

        return _emit

    def bind_state_register(self, address: int, payload_type: int, sequence, mapping, *, name: str = ""):
        """Create a `READ_WRITE` register whose written byte drives a
        `TaskSequence`.

        `mapping[written_value]` -> state name passed to `sequence(...)`.
        Written values not present in `mapping` are silently ignored (no
        transition, no cancel).  To map a value to "transition to idle",
        include it explicitly with value `None` (e.g. `{1: "A", 0: None}`).
        Storage mirrors the most-recently-written value so READs return
        current state.
        """
        reg = self.add_register(address, payload_type, access=READ_WRITE, name=name)

        async def _on_write(r, payload, _l=sequence, _m=mapping, _nt=_NO_TRANSITION):
            v = payload[0]
            r.storage[0] = v
            s = _m.get(v, _nt)
            if s is not _nt:
                _l(s)

        reg.on_write = _on_write
        return reg

    def add_task_sequence(self, states, *, guards=None, on_timeout=None):
        """Construct a `TaskSequence` driven by this device's loop.

        `states` is a dict mapping state names to one of:
          - None                       : passive state, no task
          - factory                    : run factory() until next transition
          - (factory, timeout_seconds) : factory wrapped in `asyncio.wait_for`

        `guards` is an optional `{state_name: predicate}` dict; transitions
        to a guarded state are silently dropped when `predicate()` returns
        False.

        On natural task completion or timeout, `_cur_state` resets to None.
        On timeout, `await on_timeout(name)` fires first (typically used to
        emit an error EVENT), then the reset.

        See `microharp.events.TaskSequence` for full semantics.
        """
        from .events import TaskSequence

        return TaskSequence(states, guards=guards, on_timeout=on_timeout, mailbox=self.mailbox)

    def timestamp_now(self):
        """`(seconds, ticks)` pair — current Harp time.  Allocates a tuple."""
        return self.clock.now()

    # ------------------------------------------------------------------
    # Task HOF
    # ------------------------------------------------------------------

    def task(
        self,
        coro_or_factory,
    ):
        """Decorator / function: enqueue an extra coroutine.

        Accepts either a no-arg async function (called once at run()) or a
        coroutine object directly::

            @device.task
            async def blink_extra():
                while True:
                    await asyncio.sleep(5)

            device.task(my_coroutine_object)
        """
        self._user_tasks.append(coro_or_factory)
        return coro_or_factory

    # ------------------------------------------------------------------
    # Dual-core (RP2): framework on core 1, application on core 0
    # ------------------------------------------------------------------

    def add_posted_event(self, address: int, payload_type: int, *, name: str = "", pack=None, ring_size: int = 16):
        """Create a `READ_ONLY | EVENT` register and return a synchronous
        `post(value)` function that is safe to call from the *other core*
        (and from hard IRQs).

        `post` timestamps the event at the call and pushes it onto a
        lock-free single-producer ring drained on the framework's core —
        unlike `emit()` / `bind_event_register()`, which touch asyncio
        and must only run on the core that owns the loop.  One producer
        per register: don't call the same `post` from two contexts that
        can preempt each other.

        Values are masked to 24 bits (fine for U8/S8/U16/S16; U32/S32
        carry the low 24 bits).  The default `pack` writes the register's
        element width little-endian; pass your own
        `pack(word, scratch) -> n` for other layouts.  `post` does not
        touch register storage — use `write_reg` if READs should see it.
        """
        if pack is None:
            size = payload_elem_size(payload_type)
            if size > 4 or (payload_type & 0x40):
                raise ValueError("add_posted_event: integer types up to 32 bits only (pass pack=)")

            def pack(word, scratch, _n=size):
                for i in range(_n):
                    scratch[i] = (word >> (8 * i)) & 0xFF
                return _n

        existing = self.bank.get(address)
        src = self.add_event_source(address, payload_type, pack=pack, ring_size=ring_size)
        reg = self.bank.get(address)
        if existing is None and name and reg is not None:
            reg.name = name
        return src.emit

    def read_reg(self, address: int) -> bytes:
        """Copy of a register's storage, consistent against the dispatcher
        on the other core (takes `reg_lock` when running dual-core)."""
        reg = self.bank.get(address)
        if reg is None:
            raise ValueError("no register at %d" % address)
        lock = self.reg_lock
        if lock is not None:
            lock.acquire()
        try:
            return bytes(reg.storage)
        finally:
            if lock is not None:
                lock.release()

    def write_reg(self, address: int, data):
        """Overwrite a register's storage (bytes-like of the exact length,
        or a scalar packed per the register's type) without the dispatcher
        on the other core seeing a half-written value.  Sends no event."""
        reg = self.bank.get(address)
        if reg is None:
            raise ValueError("no register at %d" % address)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            from .framing import _pack_value

            data = _pack_value(data, reg.payload_type)
        if len(data) != len(reg.storage):
            raise ValueError("register %d holds %d bytes" % (address, len(reg.storage)))
        lock = self.reg_lock
        if lock is not None:
            lock.acquire()
        try:
            reg.storage[:] = data
        finally:
            if lock is not None:
                lock.release()

    def start_on_core1(self, setup=None, *, stack_size: int = 16 * 1024):
        """Run the framework on core 1 (RP2040 / RP2350) and return at once,
        leaving the calling core (core 0) free for application code.

        `setup(device)`, if given, runs *on core 1* before the loop starts.
        Create the transport and sync UART there: a UART's IRQ is serviced
        by the core that constructed it.  Bind pins (`bind_pin_event`) on
        core 0 instead — rp2 GPIO IRQs set up on core 1 never fire; their
        events still reach core 1 through the IRQ ring::

            def setup(dev):
                dev.transport = UartTransport(UART(0, 1_000_000, tx=Pin(0), rx=Pin(1)))
                dev.sync_uart = UART(1, 100_000, rx=Pin(5))

            device = HarpDevice(None, who_am_i=1234)
            device.bind_pin_event(Pin(14, Pin.IN, Pin.PULL_UP), address=32, ...)
            def app():               # core 0: plain blocking code, no asyncio
                while True:
                    post_value(adc.read_u16() >> 8)
                    time.sleep_ms(10)

            device.start_on_core1(setup)
            app()

        Rules for code on core 0 (see doc/ARCHITECTURE.md, Dual-core):
          * Run it inside a function, and create no new module globals
            once core 1 is running: without a GIL, inserting a global can
            resize the module dict while core 1 looks up a name in it
            (a spurious NameError kills the loop — seen on hardware).
          * No asyncio — the event loop belongs to core 1.
          * Bind pins (`bind_pin_event`) here, before or after start.
          * Talk to the framework only via `post` functions from
            `add_posted_event`, `read_reg` / `write_reg`, and
            `timestamp_now()`.  Never `emit()` / `bind_event_register`.
          * Register handlers (`on_read` / `on_write`) and `@device.task`
            coroutines run on core 1.

        If the loop dies, the exception is kept in `device.core1_error`.
        """
        import _thread

        self.reg_lock = _thread.allocate_lock()
        self.dispatcher.lock = self.reg_lock
        self.mailbox.via_loop = True
        self.core1_error = None

        def _core1_main():
            try:
                if setup is not None:
                    setup(self)
                asyncio.run(self.run())
            except BaseException as e:  # noqa: B036 — report, don't vanish
                self.core1_error = e

        if stack_size:
            _thread.stack_size(stack_size)
        _thread.start_new_thread(_core1_main, ())

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    async def run(self):
        """Launch all core tasks + event sources + user tasks."""
        if self.transport is None:
            raise ValueError("HarpDevice has no transport (set device.transport)")
        # A transport assigned after __init__ (e.g. in a start_on_core1
        # setup) still gets the DTR → STANDBY hook.
        try:
            cdc_iface = getattr(self.transport, "_s", None)
            if cdc_iface is not None and hasattr(cdc_iface, "set_line_state_cb"):
                cdc_iface.set_line_state_cb(self._line_state_cb)
        except Exception:
            pass
        # All registers exist now: restore NONVOLATILE values from NVM and
        # publish the boot source (BOOT_EE / BOOT_DEF) in R_RESET_DEV.
        apply_boot_state(self.bank, self.nvm)
        tasks: list = [
            usb_rx_task(self.transport, self.decoder, self.rx_q, self.slabs),
            usb_tx_task(self.transport, self.tx_q, self.slabs),
            dispatch_task(self.dispatcher),
            heartbeat_task(self.clock, self.bank, self.tx_q, self.slabs),
            # Drives the per-second tick whether or not a sync master is
            # present — required for HEARTBEAT_EN per spec.
            second_ticker(self.clock),
        ]
        if self.sync_uart is not None:
            tasks.append(sync_task(self.sync_uart, self.clock))
        if self.led_pin is not None:
            tasks.append(led_task(self.led_pin, self.clock, self.bank))
        if self.mailbox.via_loop:
            tasks.append(self.mailbox.run())
        for src in self._event_sources:
            tasks.append(src.run())
        for ut in self._user_tasks:
            tasks.append(ut() if callable(ut) else ut)
        await asyncio.gather(*tasks)
