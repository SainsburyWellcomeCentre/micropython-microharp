"""Three task patterns on RP2 with USB CDC and optional sync on GP9.

The host can read the latest U16 values in Standby or Active mode.
In Active mode each update also sends an event.
"""

import asyncio
from machine import Pin, UART

from microharp import HarpDevice, PT_U16
from microharp.registers import OP_OP_MODE_ACTIVE, OP_OP_MODE_MASK, R_OPERATION_CONTROL
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.

ADDR_TICK_COUNT = 34
ADDR_PER_SECOND = 35
ADDR_ALERT = 36

device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    device_name=b"microharp-tasks",
    serial_number=5,
)

emit_count = device.bind_event_register(ADDR_TICK_COUNT, PT_U16, name="TickCount")
emit_second = device.bind_event_register(ADDR_PER_SECOND, PT_U16, name="PerSecond")
emit_alert = device.bind_event_register(ADDR_ALERT, PT_U16, name="Alert")


def active():
    return device.read_reg(R_OPERATION_CONTROL)[0] & OP_OP_MODE_MASK == OP_OP_MODE_ACTIVE


@device.task
async def counter_loop():
    count = 0
    while True:
        count = (count + 1) & 0xFFFF
        device.write_reg(ADDR_TICK_COUNT, count)
        if active():
            await emit_count(count)
        await asyncio.sleep_ms(500)


@device.task
async def per_second_work():
    tick = device.clock.tick.subscribe()
    while True:
        await tick.wait()
        tick.clear()
        seconds = device.timestamp_now()[0] & 0xFFFF
        device.write_reg(ADDR_PER_SECOND, seconds)
        if active():
            await emit_second(seconds)


async def threshold_watcher(threshold):
    """Report each upward crossing of the counter threshold."""
    above = False
    while True:
        count = int.from_bytes(device.read_reg(ADDR_TICK_COUNT), "little")
        if count >= threshold and not above:
            device.write_reg(ADDR_ALERT, count)
            if active():
                await emit_alert(count)
        above = count >= threshold
        await asyncio.sleep_ms(50)


device.task(threshold_watcher(10))
asyncio.run(device.run())
