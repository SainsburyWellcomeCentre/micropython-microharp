"""Run task A, task B, or neither on a single-core RP2 board.

Connect a button from GP27 to ground. UART1 RX on GP9 accepts optional
100 kbaud clock sync. Harp uses USB CDC.

0x20 reads the button level and reports edges in Active mode.
0x21 holds the last host command (initially 255). Press or write 1 for A,
release or write 0 for B. Other values are stored without a transition.
Repeating the running state leaves its deadline unchanged.
0x22 holds the most recent timeout code. A times out after 5 s (code 1)
and B after 10 s (code 2). A timeout ends the task and sends an event
in Active mode. Button transitions do not overwrite the host command.
"""

import asyncio

from machine import UART, Pin
from microharp import PT_U8, HarpDevice
from microharp.registers import OP_OP_MODE_ACTIVE, OP_OP_MODE_MASK, R_OPERATION_CONTROL
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.

ADDR_BUTTON = 0x20
ADDR_STATE = 0x21
ADDR_ERROR = 0x22

device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    fw_version=(1, 0),
    hw_version=(1, 0),
    device_name=b"microharp-3state",
    serial_number=4,
)


async def taskA():
    n = 0
    try:
        while True:
            n += 1
            print("A", n)
            await asyncio.sleep_ms(200)
    except asyncio.CancelledError:
        print("A cancelled at", n)
        raise


async def taskB():
    n = 0
    try:
        while True:
            n += 1
            print("B", n)
            await asyncio.sleep_ms(200)
    except asyncio.CancelledError:
        print("B cancelled at", n)
        raise


# Error register: one helper call sets up the R/O EVENT register and
# returns an `await emit_error(value)` closure.  No drain task added.
emit_error = device.bind_event_register(ADDR_ERROR, PT_U8, name="Error")


async def on_timeout(name):
    code = 1 if name == "A" else 2
    device.write_reg(ADDR_ERROR, code)
    if device.read_reg(R_OPERATION_CONTROL)[0] & OP_OP_MODE_MASK == OP_OP_MODE_ACTIVE:
        await emit_error(code)
    print("timeout", name)


sequence = device.add_task_sequence(
    states={
        "A": (taskA, 5),
        "B": (taskB, 10),
    },
    on_timeout=on_timeout,
)

button = Pin(27, Pin.IN, Pin.PULL_UP)
device.bind_pin_event(
    button,
    address=ADDR_BUTTON,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    sequence=sequence,
    level_state={0: "A", 1: "B"},
    name="Button",
)

device.bind_state_register(
    address=ADDR_STATE,
    payload_type=PT_U8,
    sequence=sequence,
    mapping={1: "A", 0: "B"},
    name="Command",
)

device.write_reg(ADDR_STATE, 255)

asyncio.run(device.run())
