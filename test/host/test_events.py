import unittest

from microharp.device import HarpDevice
from microharp.framing import (
    MSG_EVENT,
    PT_FLOAT,
    PT_U8,
    PT_U16,
    PT_U32,
)
from microharp.registers import (
    EVENT,
    OP_DEFAULT,
    OP_OP_MODE_ACTIVE,
    OP_OP_MODE_MASK,
    R_OPERATION_CONTROL,
    READ_ONLY,
)

from .support import drain, spin


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_and_standby(self):
        dev = HarpDevice(None)
        source = dev.add_event_source(33, PT_U8)
        dev.write_reg(R_OPERATION_CONTROL, OP_DEFAULT | OP_OP_MODE_ACTIVE)
        source.emit(0x42)
        await spin(source.run())
        self.assertEqual(drain(dev.slabs, dev.tx_q), [(MSG_EVENT, 33, bytes([0x42]))])
        dev.write_reg(R_OPERATION_CONTROL, OP_DEFAULT)
        source.emit(0x99)
        await spin(source.run())
        self.assertTrue(source.ring.empty())
        self.assertTrue(dev.tx_q.empty())

    async def test_posted_payloads(self):
        dev = HarpDevice(None)
        post = dev.add_posted_event(40, PT_U16, name="Level")
        reg40 = dev.bank.get(40)
        self.assertTrue(
            reg40 is not None and reg40.access == READ_ONLY | EVENT and reg40.name == "Level",
            "posted event register",
        )
        opd = dev.bank.get(R_OPERATION_CONTROL)
        opd.storage[0] = (opd.storage[0] & ~OP_OP_MODE_MASK) | OP_OP_MODE_ACTIVE  # type: ignore[union-attr]
        post(0x1234)
        await spin(dev._event_sources[-1].run())
        self.assertEqual(drain(dev.slabs, dev.tx_q), [(MSG_EVENT, 40, b"4\x12")], "post(0x1234) → U16 EVENT")
        post32 = dev.add_posted_event(41, PT_U32)
        post32(0xABCDEF)
        await spin(dev._event_sources[-1].run())
        self.assertEqual(
            drain(dev.slabs, dev.tx_q),
            [(MSG_EVENT, 41, b"\xef\xcd\xab\x00")],
            "U32 posted event keeps 4-byte width",
        )
        with self.assertRaises(ValueError):
            dev.add_posted_event(42, PT_FLOAT)
