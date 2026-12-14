"""Harp over USB CDC on Raspberry Pi Pico 2.

Connect a button from GP27 to ground. UART1 RX on GP9 accepts optional
100 kbaud sync. Register 32 reads the pin level.
Active mode also reports both edges as U8 events.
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
    led_pin=Pin(25, Pin.OUT, value=0),  # Pico 2 onboard status LED
    who_am_i=1234,
    device_name=b"microharp-cdc",
    serial_number=2,
)

button = Pin(INPUT_PIN, Pin.IN, Pin.PULL_UP)
device.bind_pin_event(
    button,
    address=ADDR_DIGITAL_IN,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    name="DigitalInput",
)

asyncio.run(device.run())
