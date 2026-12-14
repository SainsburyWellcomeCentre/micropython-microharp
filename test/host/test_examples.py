import asyncio
import struct
import sys
import time as _t
import types
import unittest
from runpy import run_path
from unittest.mock import patch

from microharp.device import HarpDevice
from microharp.registers import (
    R_OPERATION_CONTROL,
)

from .shims import ROOT, machine


class _ADC:
    def __init__(self, pin):
        self.pin = pin

    def read_u16(self):
        return 0xABCD


class ExampleTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_and_handlers(self):
        _usb = types.ModuleType("microharp.usb_cdc")

        def transport(*, repl):
            self.assertIs(repl, False)
            return object()

        _usb.UsbCdcTransport = transport
        with (
            patch.dict(sys.modules, {"microharp.usb_cdc": _usb}),
            patch.object(machine, "ADC", _ADC, create=True),
            patch.object(asyncio, "run", lambda coro: coro.close()),
        ):
            examples = sorted((ROOT / "example").glob("example_*.py"))
            self.assertTrue(examples, "No examples found")
            for path in examples:
                with self.subTest(example=path.name):
                    await self._check_example(path)

    async def _check_example(self, path):
        # Stop at asyncio.run, or after the first iteration of the core 0 loop.
        devices = []

        def start(dev, setup):
            setup(dev)
            devices.append(dev)

        class StopLoop(Exception):
            pass

        try:
            with (
                patch.object(HarpDevice, "start_on_core1", start),
                patch.object(_t, "sleep_ms", side_effect=StopLoop, create=True),
            ):
                env = run_path(str(path))
        except StopLoop:
            dev = devices[0]
            self.assertEqual(dev.read_reg(33), b"\xcd\xab", "dual core stores the full ADC sample")
            self.assertEqual(dev.read_reg(34), struct.pack("<H", 30000), "dual core threshold")
        else:
            dev = env["device"]
            for task in dev._user_tasks:
                if asyncio.iscoroutine(task):
                    task.close()

        self.assertTrue(
            dev.transport is not None and dev.sync_uart is not None, path.name + " transport setup"
        )
        self.assertEqual(dev.read_reg(R_OPERATION_CONTROL), b"\xe4", path.name + " starts in Standby")
        if path.stem == "example_periodic_event":
            adc = dev.bank.get(33)
            await adc.on_read(adc)
            self.assertEqual(dev.read_reg(33), b"\xcd\xab", "ADC read keeps both bytes")
        elif path.stem == "example_secondary_cdc":
            self.assertEqual(dev.led_pin.number, 25)
            self.assertEqual(dev.led_pin.value(), 0)
        elif path.stem == "example_led_control":
            self.assertIsNone(dev.led_pin)
            pin = env["led"]
            self.assertEqual(pin.number, 25)
            self.assertEqual(pin.value(), 0)
            led = dev.bank.get(32)
            for mode in (1, 2, 255, 0):
                await led.on_write(led, bytes([mode]))
                expected = 2 if mode == 255 else mode
                self.assertEqual(led.storage[0], expected, f"LED mode {mode}")
                self.assertEqual(pin.value(), int(expected != 0))
        elif path.stem == "example_motor_chain":
            status = dev.bank.get(34)
            await env["set_status"](3)
            self.assertTrue(dev.tx_q.empty(), "no status event in Standby")
            error = await status.on_write(status, b"\x01")
            self.assertTrue(
                error is not None and status.storage[0] == 3, "host cannot overwrite a sticky error"
            )
            await status.on_write(status, b"\x00")
            self.assertEqual(status.storage[0], 0, "host can clear a sticky error")
