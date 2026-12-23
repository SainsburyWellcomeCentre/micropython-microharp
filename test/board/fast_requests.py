"""RP2 Viper regression checks. Run with mpremote connect COM8 run test/board/fast_requests.py.

Uses the real clock and register table without activating USB or touching GPIO.
"""

import struct

from microharp import PT_U8, PT_U16, HarpDevice
from microharp.fast import FastRequests
from microharp.framing import encode_into, parse_header


def request(address, data=None, pt=PT_U8):
    buf = bytearray(64)
    op = 1 if data is None else 2
    n = encode_into(buf, op, address, 37, pt, data, len(data) if data else 0)
    return bytes(buf[:n])


dev = HarpDevice(None, who_am_i=1234)
dev.add_u16(32)
rx = bytearray(128)
tx = bytearray(256)
fast = FastRequests(dev.dispatcher, rx, tx)


def feed(chunk, deferred=False, tail=b""):
    size = fast.remaining + len(chunk)
    assert size <= len(rx)
    rx[fast.remaining:size] = chunk
    n = fast.process(size)
    assert fast.defer == deferred and rx[:fast.remaining] == tail
    if deferred:
        fast.remaining = 0  # simulate handoff to FrameDecoder
    replies = []
    start = 0
    while start < n:
        end = start + tx[start + 1] + 2
        assert end <= n and sum(tx[start:end - 1]) & 255 == tx[end - 1]
        msg, addr, port, pt, stamped, secs, ticks, off, length = parse_header(memoryview(tx)[start:end])
        assert stamped and port == 37 and ticks < 31250
        data = bytes(tx[start + off:start + off + length])
        if addr == 8:
            assert data == struct.pack("<I", secs)
        if addr == 9:
            assert data == struct.pack("<H", ticks)
        replies.append((msg, addr, pt, data))
        start = end
    return replies


read = request(32)
write = request(32, b"\x34\x12", PT_U16)
ok = (1, 32, 0x12, b"\x34\x12")
for i in range(1, len(write)):
    assert not feed(write[:i], tail=write[:i])
    assert feed(write[i:] + read) == [(2, 32, 0x12, ok[3]), ok]

assert feed(request(255) + request(0, b"xx") + request(32, b"x") + read) == [
    (9, 255, 0x11, b""), (10, 0, 0x11, b""), (10, 32, 0x11, b""), ok
]
for secs in (123, 0x80000000, 0xFFFFFFFF):
    dev.clock.set_seconds(secs)
    frames = feed(request(8) + request(9))
    assert frames[0][3] == struct.pack("<I", secs)
assert feed(request(10, b"\x10") + request(255) + write + read) == []
assert feed(request(10, b"\x00") + read) == [(2, 10, 0x11, b"\x00"), ok]

# A full TX buffer stops before the next request, preserving the entire suffix.
large = request(19)
assert len(feed(large * 7, True, large * 2)) == 5
for slow in (request(10, b"\x08"), request(10, b"\x02"), request(18),
             write[:-1] + b"\x00", b"\x01\xff", b"\xff", request(8, bytes(4))):
    assert feed(read + slow, True, slow) == [ok]


async def custom(*args):
    raise AssertionError("custom callback must run on asyncio")


dev.bank.get(8).on_read = custom
dev.bank.get(10).on_write = custom
dev.bank.get(32).on_write = custom
for slow in (request(8), request(10, b"\x01"), write):
    assert not feed(slow, True, slow)
dev.clock._seq[0] |= 1
assert not feed(read, True, read)
print("RP2 fast requests passed")
