import asyncio
import unittest

from microharp.device import HarpDevice
from microharp.framing import (
    MSG_FLAG_ERROR,
    MSG_READ,
    MSG_WRITE,
    PT_U8,
    PT_U16,
    encode_into,
)
from microharp.registers import (
    OP_DEFAULT,
    OP_DUMP,
    OP_MUTE_REPLIES,
    R_OPERATION_CONTROL,
    R_RESET_DEV,
    READ_ONLY,
    RegisterEntry,
)
from microharp.transport import usb_tx_task

from .support import make_core, request

W_ERR = MSG_WRITE | MSG_FLAG_ERROR


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_operation_control(self):
        core = make_core()
        bk = core.bank
        opr = bk.get(R_OPERATION_CONTROL)
        self.assertIsNotNone(opr)
        for bad_mode in (2, 3):
            r = await request(core, MSG_WRITE, R_OPERATION_CONTROL, PT_U8, bytes([OP_DEFAULT | bad_mode]))
            self.assertTrue(r and r[0][0] == W_ERR, f"OP_MODE={bad_mode} → WRITE error")
            self.assertEqual(opr.storage[0], OP_DEFAULT, f"OP_MODE={bad_mode} → register unchanged")

        r = await request(core, MSG_WRITE, R_OPERATION_CONTROL, PT_U8, bytes([OP_DEFAULT | OP_DUMP]))
        readable = sum(bool(reg.access & READ_ONLY) for reg in bk)
        self.assertEqual(len(r), readable + 1)
        self.assertFalse(opr.storage[0] & OP_DUMP)
        op_reads = [p for (mt, a, p) in r if mt == MSG_READ and a == R_OPERATION_CONTROL]
        self.assertEqual(r[0][0], MSG_WRITE, "DUMP → WRITE reply first")
        self.assertTrue(
            len(op_reads) == 1 and not (op_reads[0][0] & OP_DUMP),
            "DUMP → dumped OperationControl has DUMP clear",
        )
        self.assertTrue(any(a == R_RESET_DEV for (_, a, _) in r), "DUMP includes R_RESET_DEV (now readable)")

        opr.storage[0] |= OP_MUTE_REPLIES
        r = await request(
            core, MSG_WRITE, R_OPERATION_CONTROL, PT_U8, bytes([OP_DEFAULT | OP_DUMP | OP_MUTE_REPLIES])
        )
        self.assertEqual(r, [], "DUMP while muted → nothing sent")
        self.assertTrue(not (opr.storage[0] & OP_DUMP), "DUMP while muted → bit still cleared")
        opr.storage[0] = OP_DEFAULT

    async def test_mute_replies(self):
        core = make_core()
        reg = core.bank.add(RegisterEntry(32, PT_U8))
        op = core.bank.get(R_OPERATION_CONTROL)
        for muted in (False, True):
            with self.subTest(muted=muted):
                op.storage[0] = OP_DEFAULT | (OP_MUTE_REPLIES if muted else 0)
                data = bytes([0xAA if muted else 0x55])
                written = await request(core, MSG_WRITE, 32, PT_U8, data)
                self.assertEqual(written, [] if muted else [(MSG_WRITE, 32, data)])
                self.assertEqual(reg.storage, data)
                read = await request(core, MSG_READ, 32, PT_U8)
                self.assertEqual(read, [] if muted else [(MSG_READ, 32, data)])
                error = await request(core, MSG_READ, 99, PT_U8)
                self.assertEqual(len(error), 0 if muted else 1)
                if error:
                    self.assertEqual(error[0][0], MSG_READ | MSG_FLAG_ERROR)

    async def test_stream_handoff(self):
        async def _stream_handoff():
            device = HarpDevice(None, slab_count=3)
            device.add_u16(33)
            started = asyncio.Event()
            finish = asyncio.Event()
            sent = []

            class Sink:
                async def write(self, mv):
                    started.set()
                    await finish.wait()
                    sent.append(bytes(mv))

            dispatch = asyncio.create_task(device.dispatcher.run())
            tx = asyncio.create_task(usb_tx_task(Sink(), device.tx_q, device.slabs))
            try:
                idx = await device.slabs.lease()
                n = encode_into(device.slabs.buf(idx), MSG_WRITE, 33, 7, PT_U16, b"\x34\x12", 2, 123, 45)
                device.slabs.set_length(idx, n)
                await device.rx_q.put(idx)
                await device.rx_q.join()
                await started.wait()
                self.assertEqual(device.read_reg(33), b"4\x12", "timestamped WRITE skips the host timestamp")
                done = asyncio.create_task(device.tx_q.join())
                await asyncio.sleep(0)
                self.assertTrue(not done.done(), "TX join waits for the in-flight write")
                finish.set()
                await done
                self.assertTrue(
                    len(sent) == 1 and sent[0][2:4] == bytes([33, 7]), "one reply echoes address and port"
                )
                self.assertEqual(len(device.slabs._free), 3, "both RX and TX slabs returned after handoff")
            finally:
                dispatch.cancel()
                tx.cancel()
                await asyncio.gather(dispatch, tx, return_exceptions=True)

        await asyncio.wait_for(_stream_handoff(), 1)
