"""A simulated motor with guarded transitions and sticky errors.

On RP2, connect GP27 to ground to start A. Drive GP28 high to switch
from A to B. UART1 RX on GP9 accepts optional 100 kbaud sync.
The motor is simulated. Only the input pins and sync UART are needed.

Harp CDC registers (U8)
    0x21  Run flag. Write 1 from idle to start A. Writing 0 has no effect.
    0x22  Status. Idle 0, moving A 1, returning B 2, error A 3, error B 4.
          Write 0 to clear a sticky error. Other writes are rejected.
    0x23  Cancel pin level. Only a rising edge requests B.

A targets position 100 in 30 seconds, with a 20 second timeout.
B returns to zero in 5 seconds, with a 30 second timeout. In Active mode
the host receives status changes, run flag transitions and both GP28 edges.
"""

import asyncio
import time

from machine import UART, Pin
from microharp import EVENT, PT_U8, READ_WRITE, HarpDevice
from microharp.registers import OP_OP_MODE_ACTIVE, OP_OP_MODE_MASK, R_OPERATION_CONTROL
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.


class FakeMotor:
    """Simulated position-seeking motor.

    Position interpolates linearly from `start_pos` to `target` over
    `duration_ms`.  `poll()` returns "moving", "done", or "error" — and
    "done" the moment current position equals target (no extra wait).
    """

    __slots__ = ("_duration_ms", "_fail", "_start_ms", "_start_pos", "_target")

    def __init__(self):
        self._start_ms = 0
        self._duration_ms = 0
        self._start_pos = 0
        self._target = 0
        self._fail = False

    @property
    def position(self):
        if self._duration_ms <= 0:
            return self._target
        elapsed = time.ticks_diff(time.ticks_ms(), self._start_ms)
        if elapsed >= self._duration_ms:
            return self._target
        return self._start_pos + (self._target - self._start_pos) * elapsed // self._duration_ms

    def move_to(self, target, duration_ms, *, fail=False):
        self._start_pos = self.position
        self._start_ms = time.ticks_ms()
        self._duration_ms = duration_ms
        self._target = target
        self._fail = fail

    def stop(self):
        self._target = self.position
        self._duration_ms = 0

    def poll(self):
        elapsed = time.ticks_diff(time.ticks_ms(), self._start_ms)
        if self._fail and elapsed >= self._duration_ms:
            return "error"
        if self.position == self._target:
            return "done"
        return "moving"


# ---- Device + registers ----------------------------------------------------

ADDR_RUN = 0x21
ADDR_STATUS = 0x22
ADDR_PIN_CANCEL = 0x23


device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    device_name=b"microharp-motor",
    serial_number=5,
)

run_reg = device.add_u8(ADDR_RUN, access=READ_WRITE | EVENT, name="Run")
status_reg = device.add_u8(ADDR_STATUS, access=READ_WRITE | EVENT, name="Status")
motor = FakeMotor()


async def set_status(code):
    running = 1 if code in (1, 2) else 0
    was_running = status_reg.storage[0] in (1, 2)
    status_reg.storage[0] = code
    run_reg.storage[0] = running
    if device.read_reg(R_OPERATION_CONTROL)[0] & OP_OP_MODE_MASK == OP_OP_MODE_ACTIVE:
        if running != was_running:
            await device.emit(ADDR_RUN, running)
        await device.emit(ADDR_STATUS, code)


async def drive(state, target, duration_ms):
    await set_status(state)
    motor.move_to(target, duration_ms)
    try:
        while True:
            result = motor.poll()
            if result != "moving":
                await set_status(0 if result == "done" else state + 2)
                return
            await asyncio.sleep_ms(50)
    finally:
        # A replacement task may already own the motor when cancellation lands.
        if status_reg.storage[0] == state:
            motor.stop()


async def on_timeout(name):
    await set_status(3 if name == "A" else 4)


sequence = device.add_task_sequence(
    states={"A": (lambda: drive(1, 100, 30_000), 20), "B": (lambda: drive(2, 0, 5_000), 30)},
    on_timeout=on_timeout,
    guards={
        "A": lambda: status_reg.storage[0] == 0,
        "B": lambda: status_reg.storage[0] == 1,
    },
)


@device.on_write(ADDR_RUN, PT_U8)
async def request_run(reg, payload):
    if payload[0] == 0:
        return
    if payload[0] != 1 or status_reg.storage[0] != 0:
        return 1
    reg.storage[0] = 1
    sequence("A")


@device.on_write(ADDR_STATUS, PT_U8)
async def clear_error(reg, payload):
    if payload[0] != 0 or reg.storage[0] in (1, 2):
        return 1
    if reg.storage[0] in (3, 4):
        await set_status(0)


# The start pin is a pure trigger. The sequence guard applies to both sources.
device.bind_pin_event(
    Pin(27, Pin.IN, Pin.PULL_UP),
    address=None,
    trigger=Pin.IRQ_FALLING,
    sequence=sequence,
    level_state={0: "A"},
)

device.bind_pin_event(
    Pin(28, Pin.IN, Pin.PULL_DOWN),
    address=ADDR_PIN_CANCEL,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    sequence=sequence,
    level_state={1: "B"},
    name="PinCancel",
)

asyncio.run(device.run())
