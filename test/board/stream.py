"""Exercise HarpDevice.run over a fragmented in-memory stream on RP2."""

import asyncio

from microharp import PT_U16, HarpDevice
from microharp.framing import FrameDecoder, encode_into


def frame(addr, payload=None, ts=None):
    result = bytearray(64)
    n = encode_into(result, 1 if payload is None else 2, addr, 255, 2, payload,
                    len(payload) if payload else 0, ts, 0)
    return bytes(result[:n])


class Stream:
    def __init__(self):
        self.data = []
        self.frames = []
        self.decoder = FrameDecoder()
        self.ready = asyncio.Event()
        self.done = asyncio.Event()
        self.writing = False
        self.post = None

    async def read_some(self, data):
        while not self.data:
            await self.ready.wait()
            self.ready.clear()
        chunk = self.data.pop(0)
        data[:len(chunk)] = chunk
        return len(chunk)

    async def write(self, data):
        assert not self.writing, "overlapping writes"
        self.writing = True
        if self.post:
            self.post(42)
            self.post = None
            await asyncio.sleep_ms(10)
        for f in self.decoder.feed(data):
            self.frames.append((f[0], f[2], bytes(f[11:-1])))
        self.writing = False
        self.done.set()

    async def check(self, chunks, expected):
        self.data.extend(chunks)
        self.ready.set()
        while len(self.frames) < len(expected):
            await asyncio.wait_for(self.done.wait(), 1)
            self.done.clear()
        assert self.frames == expected, (self.frames, expected)
        self.frames = []


async def test():
    s = Stream()
    device = HarpDevice(s)
    device.add_u16(32)
    device.add_u16(33)
    post = device.add_posted_event(35, PT_U16)
    calls = []

    @device.on_write(33, PT_U16)
    async def update(reg, data):
        await asyncio.sleep_ms(1)
        calls.append(data[0])
        if data[0] == 2:
            return 1
        if data[0] == 3:
            raise ValueError("test")
        reg.storage[0] = data[0] + 10

    task = asyncio.create_task(device.run())
    read = frame(32)
    write = frame(32, b"ab")
    ack = (1, 32, b"ab")
    await s.check([write[:1], write[1:3], write[3:] + read], [(2, 32, b"ab"), ack])
    await s.check([read + frame(33, bytes((1, 0))) + frame(33) + read],
                  [ack, (2, 33, bytes((11, 0))), (1, 33, bytes((11, 0))), ack])
    await s.check([frame(33, bytes((2, 0))) + frame(33, bytes((3, 0))) + read], [(10, 33, b""), ack])
    assert calls == [1, 2, 3] and device.dispatcher.errors == 1
    stamped = frame(32, b"xy", 10)
    await s.check([read[:-1] + b"\xff" + stamped[:6], stamped[6:] + read], [(2, 32, b"xy"), (1, 32, b"xy")])
    # Lookups and handler replacement must also work after the pump starts.
    device.add_u16(36)
    await s.check([frame(36)], [(1, 36, bytes(2))])

    @device.on_read(36, PT_U16)
    async def late(reg):
        await asyncio.sleep_ms(1)
        reg.storage[0] = 7

    await s.check([frame(36)], [(1, 36, bytes((7, 0)))])
    await s.check([frame(10, b"\x10") + write + read + frame(10, b"\x01") + read],
                  [(2, 10, b"\x01"), ack])
    s.post = post
    await s.check([read, read], [ack, (3, 35, b"*\x00"), ack])
    assert device.dispatcher.errors == 1
    task.cancel()


asyncio.run(test())
print("Stream checks passed")
