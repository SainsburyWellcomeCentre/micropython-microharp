import asyncio
import threading
import unittest

from microharp.device import HarpDevice
from microharp.events import Mailbox, TaskSequence
from microharp.framing import (
    MSG_WRITE,
    PT_U16,
)
from microharp.registers import (
    READ_WRITE,
)

from .support import request, spin


class DualCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_mailbox_order(self):
        mb = Mailbox()
        got = []
        fid = mb.register(got.append)
        mb.via_loop = True
        mb.call(fid, 7)
        mb.call(fid, 9)
        await spin(mb.run())
        self.assertEqual(got, [7, 9], "Mailbox(via_loop): calls run in order on the loop")

    async def test_sequence_transitions(self):
        mb = Mailbox()
        mb.via_loop = True
        _log = []

        async def _state_a():
            _log.append("A")
            await asyncio.sleep(10)

        seqn = TaskSequence({"A": _state_a, "B": None}, mailbox=mb)

        async def _drive(name):
            seqn(name)
            await spin(mb.run(), 6)

        await _drive("A")
        self.assertTrue(
            seqn._cur_state == "A" and _log == ["A"], "TaskSequence via mailbox → enters A, starts task"
        )
        _task_a = seqn._cur_task
        await _drive("B")
        self.assertTrue(seqn._cur_state == "B" and _task_a.done(), "TaskSequence via mailbox → B cancels A")  # type: ignore[union-attr]
        await _drive("nope")
        self.assertIs(seqn._cur_state, None, "TaskSequence via mailbox → unknown state goes idle")

    async def test_register_lock(self):
        dev = HarpDevice(None)
        dev.reg_lock = threading.Lock()
        dev.dispatcher.lock = dev.reg_lock
        dev.add_register(43, PT_U16, access=READ_WRITE, name="Setpoint")
        dev.write_reg(43, 0xBEEF)
        self.assertTrue(
            dev.read_reg(43) == b"\xef\xbe" and not dev.reg_lock.locked(), "write_reg/read_reg under lock"
        )
        with self.assertRaises(ValueError):
            dev.write_reg(43, b"\x01")
        r = await request(dev, MSG_WRITE, 43, PT_U16, b"\x01\x02")
        self.assertTrue(
            r == [(MSG_WRITE, 43, b"\x01\x02")] and not dev.reg_lock.locked(),
            "dispatcher WRITE/reply with lock",
        )
        self.assertEqual(dev.read_reg(43), b"\x01\x02", "dispatcher WRITE visible to read_reg")

    async def test_startup_errors(self):
        with self.assertRaises(ValueError):
            await HarpDevice(None).run()

        dev2 = HarpDevice(None)

        def _bad_setup(d):
            raise RuntimeError("boom")

        dev2.start_on_core1(_bad_setup, stack_size=0)
        for _ in range(200):
            if dev2.core1_error is not None:
                break
            await asyncio.sleep(0.005)
        self.assertTrue(
            isinstance(dev2.core1_error, RuntimeError), "start_on_core1: setup exception kept in core1_error"
        )
        self.assertTrue(
            dev2.mailbox.via_loop and dev2.dispatcher.lock is dev2.reg_lock,
            "start_on_core1: dual-core wiring",
        )
