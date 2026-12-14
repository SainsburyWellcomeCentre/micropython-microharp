import struct
import unittest

from microharp.framing import (
    MSG_EVENT,
    MSG_READ,
    MSG_WRITE,
    PT_FLOAT,
    PT_U8,
    PT_U16,
    PT_U32,
    FrameDecoder,
    encode_into,
    parse_header,
)


def frame(msg, address, payload_type, payload):
    buf = bytearray(64)
    size = encode_into(buf, msg, address, 0, payload_type, payload, len(payload))
    return buf[:size]


class FramingTests(unittest.TestCase):
    def setUp(self):
        self.decoder = FrameDecoder(max_payload=32)

    def test_float_round_trip(self):
        buf = bytearray(64)
        _float_val = 3.14
        _float_bytes = struct.pack("<f", _float_val)
        n = encode_into(
            buf, MSG_WRITE, address=42, port=0, payload_type=PT_FLOAT, payload=_float_bytes, payload_len=4
        )
        frames = list(self.decoder.feed(buf[:n]))
        self.assertEqual(len(frames), 1, "decoded 1 frame")
        mv = frames[0]
        mt, addr, port, pt, has_ts, _, _, po, pl = parse_header(mv)
        self.assertEqual(mt, MSG_WRITE, "msg_type=WRITE")
        self.assertEqual(addr, 42, "address=42")
        self.assertEqual(port, 0, "port=0")
        self.assertEqual(pt, PT_FLOAT, "payload_type=FLOAT")
        self.assertFalse(has_ts, "no timestamp")
        self.assertEqual(pl, 4, "payload_len=4")
        _decoded_val = struct.unpack("<f", bytes(mv[po : po + pl]))[0]
        self.assertLess(abs(_decoded_val - _float_val), 1e-05, "payload float ≈ 3.14")

    def test_timestamped_event(self):
        buf = bytearray(64)
        n = encode_into(
            buf,
            MSG_EVENT,
            address=32,
            port=0,
            payload_type=PT_U32,
            payload=b"\x01\x02\x03\x04",
            payload_len=4,
            ts_seconds=0xDEADBEEF,
            ts_ticks=0x1234,
        )
        frames = list(self.decoder.feed(buf[:n]))
        self.assertEqual(len(frames), 1, "decoded 1 frame")
        mv = frames[0]
        mt, addr, _, pt, has_ts, secs, ticks, po, pl = parse_header(mv)
        self.assertEqual(mt, MSG_EVENT, "msg_type=EVENT")
        self.assertEqual(addr, 32, "address=32")
        self.assertEqual(pt & 0x0F, PT_U32 & 0x0F, "payload_type lower nibble = U32")
        self.assertTrue(has_ts, "has_timestamp=True")
        self.assertEqual(secs, 0xDEADBEEF, "ts_seconds")
        self.assertEqual(ticks, 0x1234, "ts_ticks")
        self.assertEqual(pl, 4, "payload_len=4")
        self.assertEqual(bytes(mv[po : po + pl]), b"\x01\x02\x03\x04", "payload bytes")

    def test_concatenated_frames(self):
        first = frame(MSG_READ, 1, PT_U8, b"\x00")
        second = frame(MSG_WRITE, 2, PT_U16, b"\xaa\xbb")
        # The decoder reuses its buffer, so snapshot each frame as it arrives.
        frames = [bytes(view) for view in self.decoder.feed(first + second)]
        self.assertEqual(frames, [first, second])

    def test_byte_at_a_time(self):
        data = frame(MSG_WRITE, 7, PT_U16, b"\x12\x34")
        frames = []
        for byte in data:
            frames.extend(bytes(view) for view in self.decoder.feed(bytes([byte])))
        self.assertEqual(frames, [data])

    def test_bad_checksum(self):
        data = frame(MSG_WRITE, 9, PT_U8, b"\x55")
        data[-1] ^= 0xFF
        self.assertEqual(list(self.decoder.feed(data)), [])

    def test_garbage_prefix(self):
        data = frame(MSG_READ, 1, PT_U8, b"\x00")
        frames = [bytes(view) for view in self.decoder.feed(b"\x00\xff\x55" + data)]
        self.assertEqual(frames, [data])
