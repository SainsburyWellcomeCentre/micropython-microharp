"""Dedicated Harp CDC for RP2. Pass repl=True to retain the USB REPL.

Use UsbCdcTransport() in place of creating a CDCInterface and calling
usb.device.get().init(). This transport owns the runtime USB configuration.
"""

import asyncio
from struct import pack_into

import micropython
from machine import USBDevice
from usb.device.cdc import CDCInterface  # type: ignore[import-not-found]
from usb.device.core import Descriptor  # type: ignore[import-not-found]

from .fast import FastRequests
from .transport import StreamTransport


class UsbCdcTransport(StreamTransport):
    """Single-core RP2 transport with one outstanding request batch.

    Only the USB callback accesses the fast reply buffer. A request needing
    asyncio stops OUT transfers until the stream reader has consumed it.
    Events and ordinary replies share the IN endpoint with fast replies.
    """

    def __init__(self, *, repl=False):
        # Up to 63 trailing bytes followed by one full-speed USB packet.
        self._rx = bytearray(128)
        self._view = memoryview(self._rx)
        self._packet = self._view[:64]
        self._tx = bytearray(256)
        self._out = memoryview(self._tx)
        self._ready = asyncio.ThreadSafeFlag()
        self._sent = asyncio.ThreadSafeFlag()
        self._open = self._reading = self._writing = False
        self._sending = self._resume = False
        self._size = self._offset = 0
        # Set by _bind_harp(); _allow stays False until then.
        self._fast: FastRequests = None  # type: ignore[assignment]
        self._dispatcher = None
        self._allow = False
        self._s = cdc = CDCInterface(baudrate=1_000_000, timeout=0)
        usb = USBDevice()
        self._submit = usb.submit_xfer
        # Reuse the installed CDC descriptor and control request handler.
        # Only the bulk data endpoints bypass its buffered stream API.
        builtin = usb.BUILTIN_DEFAULT if repl else usb.BUILTIN_NONE
        strings = [None] * max(4, builtin.str_max)
        # BUILTIN_NONE has no configuration. Keep just the standard
        # nine-byte header and reserve endpoint zero for USB control.
        prefix = builtin.desc_cfg or usb.BUILTIN_DEFAULT.desc_cfg[:9]
        desc = Descriptor(bytearray(len(prefix) + 128))
        desc.extend(prefix)
        cdc.desc_cfg(desc, builtin.itf_max, max(1, builtin.ep_max), strings)
        config = desc.b[: desc.o]
        pack_into("<HB", config, 2, len(config), builtin.itf_max + cdc.num_itfs())
        device = bytearray(builtin.desc_dev)
        device[4:7] = bytes(3)  # class, subclass and protocol per interface
        self._ep_in = cdc.ep_d_in
        self._ep_out = cdc.ep_d_out
        usb.active(False)
        usb.builtin_driver = builtin  # type: ignore[attr-defined]
        usb.config(
            device,
            config,
            strings,
            self._on_open,
            self._reset,
            cdc.on_interface_control_xfer,
            self._xfer,
        )
        usb.active(True)

    def _bind_harp(self, dispatcher, decoder):
        if dispatcher.lock is not None:
            raise ValueError("UsbCdcTransport requires single-core HarpDevice.run()")
        self._dispatcher = dispatcher
        self._decoder = decoder
        self._fast = FastRequests(dispatcher, self._rx, self._tx)
        self._allow = True

    def _on_open(self, desc):
        self._open = True
        if self._reading:
            self._arm()

    def _reset(self):
        self._open = self._sending = self._resume = False
        if self._writing:
            self._sent.set()
        if self._reading:
            self._size = 0

    @micropython.native
    def _arm(self):
        start = self._size
        packet = self._view[start : start + 64] if start else self._packet
        self._submit(self._ep_out, packet)

    def _deliver(self):
        self._reading = False
        self._ready.set()

    @micropython.native
    def _xfer(self, ep, result, count):
        if ep == self._ep_in:
            # End a whole-packet transfer with a short packet so hosts
            # waiting for a larger read can consume the final bytes.
            if not result and count and count % 64 == 0:
                self._submit(ep, b"")
                return
            self._sending = False
            if self._writing:
                self._sent.set()
            if self._resume:
                self._resume = False
                self._arm()
            return
        if result or not count:
            self._arm()
            return
        self._size += count
        if (
            not self._allow
            or self._writing
            or self._sending
            or not self._dispatcher.tx_q.empty()  # type: ignore[union-attr]
        ):
            self._deliver()
            return
        fast = self._fast
        n = fast.process(self._size)
        self._size = fast.remaining
        if n:
            self._sending = True
            self._resume = not fast.defer
            self._submit(self._ep_in, self._out[:n])
        if fast.defer:
            self._deliver()
        elif not n:
            self._arm()

    async def read_some(self, buf):
        # After a fallback, let handlers and all their replies finish before
        # re-enabling inline requests. A split slow frame stays on the decoder.
        if self._offset and self._offset == self._size:
            self._size = self._offset = 0
            if self._dispatcher is not None:
                await self._dispatcher.rx_q.join()
                await self._dispatcher.tx_q.join()
                self._allow = self._decoder.idle()
        if not self._offset:
            self._reading = True
            if self._open:
                self._arm()
            await self._ready.wait()
        n = min(len(buf), self._size - self._offset)
        buf[:n] = self._view[self._offset : self._offset + n]
        self._offset += n
        return n

    async def write(self, mv):
        # usb_tx_task owns the slab until this method returns. Don't start
        # an inline reply while it is waiting for the endpoint.
        self._writing = True
        try:
            while self._sending:
                await self._sent.wait()
            if self._open:
                self._sending = True
                self._submit(self._ep_in, mv)
                while self._sending:
                    await self._sent.wait()
        finally:
            self._writing = False
