"""Press the GP27 button to start a worker and release it to cancel.

Connect the button to ground. Set REPL = True to see worker output.
In Active mode Harp also carries U8 edge events at 32.
UART1 RX on GP9 accepts optional 100 kbaud clock sync.
"""

import asyncio

from machine import UART, Pin
from microharp import PT_U8, HarpDevice
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.

INPUT_PIN = 27
ADDR_DIGITAL_IN = 32

device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    fw_version=(1, 0),
    hw_version=(1, 0),
    device_name=b"microharp-btnctl",
    serial_number=2,
)


async def worker():
    n = 0
    try:
        while True:
            n += 1
            print("worker tick", n)
            await asyncio.sleep_ms(200)
    except asyncio.CancelledError:
        print("worker cancelled at tick", n)
        raise


button = Pin(INPUT_PIN, Pin.IN, Pin.PULL_UP)

device.bind_pin_event(
    button,
    address=ADDR_DIGITAL_IN,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    name="DigitalInput",
    task=worker,
    active_level=0,
)


asyncio.run(device.run())
