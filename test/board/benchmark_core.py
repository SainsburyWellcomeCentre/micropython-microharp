"""RP2 in-memory HarpDevice benchmark. Run via mpremote connect COM8 run test/board/benchmark_core.py."""

import asyncio
import gc
import time

from microharp import HarpDevice, PT_U16
from microharp.framing import encode_into

N = 256


def request(address, data=b""):
    buf = bytearray(64)
    n = encode_into(buf, 2 if data else 1, address, 255, PT_U16, data, len(data))
    return bytes(buf[:n])


class Loopback:
    # One outstanding chunk. Each sample starts when read_some hands the
    # request to the framework and stops at the transport's write boundary.
    def __init__(self):
        self.arrived = asyncio.Event()
        self.ready = asyncio.Event()
        self.received = 0
        self.reply = bytearray(256)
        self.complete = False

    async def read_some(self, buf):
        while not self.complete:
            await self.ready.wait()
            self.ready.clear()
        self.complete = False
        buf[:len(self.chunk)] = self.chunk
        self.start = time.ticks_us()
        return len(self.chunk)

    async def write(self, mv):
        elapsed = time.ticks_diff(time.ticks_us(), self.start)
        offset = self.received
        self.received += len(mv)
        self.reply[offset:self.received] = mv
        if self.received >= self.expected:
            self.elapsed = elapsed
            self.arrived.set()

    async def measure(self, label, req, expected, batch):
        self.chunk = req * batch
        self.expected = (12 + len(expected)) * batch
        total = 0
        count = N // batch
        gc.collect()
        for k in range(count + 1):
            self.received = 0
            self.complete = True
            self.ready.set()
            await self.arrived.wait()
            self.arrived.clear()
            if k:
                total += self.elapsed
            assert self.received == self.expected
            for i in range(0, self.received, 12 + len(expected)):
                f = self.reply[i:i + 12 + len(expected)]
                assert sum(f[:-1]) & 255 == f[-1] and f[0] == req[0] and f[2:4] == req[2:4]
                assert f[11:-1] == expected
        print(label, batch, total / N, "us/request")


async def main():
    stream = Loopback()
    dev = HarpDevice(stream)
    dev.add_u16(32)
    dev.add_u16(33)
    dev.write_reg(32, 0x1234)
    dev.add_u16(34)
    dev.add_u16(35)

    @dev.on_read(34, PT_U16)
    async def sample(reg):
        reg.storage[0] = 42

    @dev.on_write(35, PT_U16)
    async def set_value(reg, data):
        reg.storage[:] = data

    task = asyncio.create_task(dev.run())
    for batch in (1, 8):
        await stream.measure("U16 read", request(32), b"\x34\x12", batch)
        await stream.measure("U16 write", request(33, b"\xcd\xab"), b"\xcd\xab", batch)
        await stream.measure("async read", request(34), b"\x2a\0", batch)
        await stream.measure("async write", request(35, b"\xcd\xab"), b"\xcd\xab", batch)
    assert dev.read_reg(35) == b"\xcd\xab"
    assert dev.read_reg(33) == b"\xcd\xab" and dev.dispatcher.errors == 0
    task.cancel()


asyncio.run(main())
