import asyncio
import struct
import unittest

from microharp.framing import (
    MSG_EVENT,
    MSG_FLAG_ERROR,
    MSG_READ,
    MSG_WRITE,
    PT_U8,
    PT_U16,
    PT_U32,
)
from microharp.heartbeat import heartbeat_task
from microharp.registers import (
    CLK_GEN,
    CLK_LOCK,
    CLK_UNLOCK,
    HB_IS_ACTIVE,
    HB_IS_SYNCHRONIZED,
    OP_ALIVE_EN,
    OP_DEFAULT,
    OP_DUMP,
    OP_HEARTBEAT_EN,
    OP_MUTE_REPLIES,
    OP_OP_MODE_ACTIVE,
    OP_OP_MODE_MASK,
    OP_OP_MODE_STANDBY,
    OP_OPLED_EN,
    OP_VISUAL_EN,
    R_CLOCK_CONFIG,
    R_HEARTBEAT,
    R_OPERATION_CONTROL,
    R_TAG,
    R_TIMESTAMP_SECOND,
    R_UID,
    R_VERSION,
    READ_WRITE,
)

from .support import drain, make_core, request

W_ERR = MSG_WRITE | MSG_FLAG_ERROR


class RegisterTests(unittest.IsolatedAsyncioTestCase):
    async def test_timestamp_access(self):
        core = make_core()
        bank, clk = core.bank, core.clock
        ts_reg = bank.get(R_TIMESTAMP_SECOND)
        self.assertIsNotNone(ts_reg)
        self.assertEqual(ts_reg.access, READ_WRITE, "R_TIMESTAMP_SECOND is READ_WRITE")
        self.assertIsNot(ts_reg.on_read, None, "R_TIMESTAMP_SECOND has on_read")
        self.assertIsNot(ts_reg.on_write, None, "R_TIMESTAMP_SECOND has on_write")

        await ts_reg.on_write(ts_reg, struct.pack("<I", 7777))
        secs, _ = clk.now()
        self.assertEqual(secs, 7777, "after WRITE TimestampSecond=7777, clock.now() seconds == 7777")
        stored = struct.unpack_from("<I", ts_reg.storage, 0)[0]
        self.assertEqual(stored, 7777, "register storage reflects written value")

    async def test_defaults(self):
        bank = make_core(fw_major=1).bank
        op = bank.get(R_OPERATION_CONTROL)
        self.assertIsNotNone(op)
        self.assertEqual(op.access, READ_WRITE, "R_OPERATION_CONTROL is READ_WRITE")
        default = op.storage[0]
        # Spec default 0xE4 = ALIVE_EN | OPLED_EN | VISUAL_EN | HEARTBEAT_EN.
        self.assertEqual(default, OP_DEFAULT, "default value == OP_DEFAULT (0xE4)")
        self.assertEqual(default, 0xE4, "default value == 0xE4 numerically")
        self.assertEqual(default & OP_OP_MODE_MASK, OP_OP_MODE_STANDBY, "default OP_MODE is STANDBY")
        self.assertTrue(bool(default & OP_VISUAL_EN), "default has VISUAL_EN set")
        self.assertTrue(bool(default & OP_OPLED_EN), "default has OPLED_EN set")
        self.assertTrue(bool(default & OP_HEARTBEAT_EN), "default has HEARTBEAT_EN set")
        self.assertTrue(bool(default & OP_ALIVE_EN), "default has ALIVE_EN set")
        self.assertTrue(not (default & OP_DUMP), "default does NOT have DUMP")
        self.assertTrue(not (default & OP_MUTE_REPLIES), "default does NOT have MUTE_REPLIES")
        self.assertEqual(OP_HEARTBEAT_EN, 4, "HEARTBEAT_EN == 0x04 (bit 2)")
        self.assertEqual(OP_ALIVE_EN, 0x80, "ALIVE_EN == 0x80 (bit 7)")

        # R_VERSION must be a 32-byte array per spec §R_VERSION.
        ver = bank.get(R_VERSION)
        self.assertIsNotNone(ver)
        self.assertEqual(len(ver.storage), 32, "R_VERSION storage is 32 bytes")
        self.assertEqual(ver.storage[3], 1, "R_VERSION FIRMWARE major == fw_major")

        active = OP_OP_MODE_ACTIVE | OP_HEARTBEAT_EN | OP_VISUAL_EN
        await op.on_write(op, bytes([active]))
        self.assertEqual(op.storage[0] & OP_OP_MODE_MASK, OP_OP_MODE_ACTIVE, "after write: OP_MODE == ACTIVE")
        self.assertTrue(bool(op.storage[0] & OP_HEARTBEAT_EN), "after write: HEARTBEAT_EN bit set")

    async def test_clock_lock(self):
        core = make_core()
        bk = core.bank
        cc = bk.get(R_CLOCK_CONFIG)
        self.assertIsNotNone(cc)
        self.assertEqual(cc.storage[0], CLK_UNLOCK, "ClockConfig boots unlocked (0x40)")
        r = await request(core, MSG_WRITE, R_CLOCK_CONFIG, PT_U8, bytes([CLK_LOCK]))
        self.assertEqual(
            r[0], (MSG_WRITE, R_CLOCK_CONFIG, bytes([CLK_LOCK])), "LOCK → reply shows CLK_LOCK only"
        )
        r = await request(core, MSG_WRITE, R_TIMESTAMP_SECOND, PT_U32, struct.pack("<I", 1234))
        self.assertEqual(r[0][0], W_ERR, "TimestampSecond write while locked → error")
        self.assertNotEqual(core.clock.now()[0], 1234, "TimestampSecond write while locked → clock untouched")
        r = await request(core, MSG_WRITE, R_CLOCK_CONFIG, PT_U8, bytes([CLK_UNLOCK | CLK_GEN]))
        self.assertEqual(
            r[0][2], bytes([CLK_UNLOCK]), "UNLOCK|CLK_GEN → unlocked, CLK_GEN ignored (no clock output)"
        )
        r = await request(core, MSG_WRITE, R_TIMESTAMP_SECOND, PT_U32, struct.pack("<I", 1234))
        self.assertTrue(
            r[0][0] == MSG_WRITE and core.clock.now()[0] == 1234,
            "TimestampSecond write while unlocked → applied",
        )
        r = await request(core, MSG_WRITE, R_CLOCK_CONFIG, PT_U8, bytes([CLK_LOCK | CLK_UNLOCK]))
        self.assertEqual(r[0][0], W_ERR, "LOCK|UNLOCK together → error")

    def test_identity(self):
        core = make_core(
            uid=b"\x01\x02\x03",
            tag=b"abc1234",
            fw_major=2,
            fw_minor=3,
            fw_patch=4,
            hw_patch=7,
            harp_patch=1,
            core_id=b"MPY",
            interface_hash=bytes(range(20)),
        )
        bk = core.bank
        self.assertEqual(
            bytes(bk.get(R_UID).storage), b"\x01\x02\x03" + bytes(13), "UID zero-padded to 16 bytes"
        )  # type: ignore[union-attr]
        self.assertEqual(bytes(bk.get(R_TAG).storage), b"abc1234\x00", "TAG zero-padded to 8 bytes")  # type: ignore[union-attr]
        v = bytes(bk.get(R_VERSION).storage)  # type: ignore[union-attr]
        self.assertEqual(
            v[0:9], bytes((1, 13, 1, 2, 3, 4, 1, 0, 7)), "VERSION protocol/firmware/hardware semver"
        )
        self.assertEqual(v[9:12], b"MPY", "VERSION CORE_ID")
        self.assertEqual(v[12:32], bytes(range(20)), "VERSION INTERFACE_HASH")
        with self.assertRaises(ValueError):
            make_core(tag=b"123456789")

    async def test_heartbeat(self):
        core = make_core()
        bk, clkh = core.bank, core.clock
        r = await request(core, MSG_READ, R_HEARTBEAT, PT_U16)
        self.assertEqual(r[0][2], b"\x00\x00", "Heartbeat in Standby, unsynced → 0")
        bk.get(R_OPERATION_CONTROL).storage[0] = OP_DEFAULT | OP_OP_MODE_ACTIVE  # type: ignore[union-attr]
        clkh._synced = True
        r = await request(core, MSG_READ, R_HEARTBEAT, PT_U16)
        self.assertEqual(
            struct.unpack("<H", r[0][2])[0],
            HB_IS_ACTIVE | HB_IS_SYNCHRONIZED,
            "Heartbeat Active+synced → IS_ACTIVE(bit1)|IS_SYNCHRONIZED(bit0)",
        )
        self.assertTrue(
            HB_IS_SYNCHRONIZED == 0x01 and HB_IS_ACTIVE == 0x02, "Heartbeat bit positions per spec"
        )

        async def one_heartbeat(c, b, tq, s):
            t = asyncio.ensure_future(heartbeat_task(c, b, tq, s))
            await asyncio.sleep(0)
            c.tick.fire()
            await asyncio.sleep(0.01)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)

        clkh._synced = False
        await one_heartbeat(clkh, bk, core.tx_q, core.slabs)
        r = drain(core.slabs, core.tx_q)
        self.assertEqual(
            r, [(MSG_EVENT, R_HEARTBEAT, struct.pack("<H", HB_IS_ACTIVE))], "HEARTBEAT_EN → R_HEARTBEAT EVENT"
        )
