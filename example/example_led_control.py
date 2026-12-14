"""Drive the user LED with U8 register 0x20 over USB CDC.

Write 0 for off, 1 for steady light or 2 for a 1 Hz blink. Other values
leave the mode unchanged. A READ returns the selected mode.
The Raspberry Pi Pico 2 onboard LED is active high on GP25.
Leave the status task disabled so only this example drives the LED.
UART1 RX on GP9 accepts optional 100 kbaud clock sync.
"""

import asyncio

from machine import UART, Pin
from microharp import PT_U8, HarpDevice
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.

USER_LED_PIN = 25
ADDR_LED = 0x20

device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    device_name=b"microharp-led",
    serial_number=5,
)

led = Pin(USER_LED_PIN, Pin.OUT, value=0)
led_reg = device.add_u8(ADDR_LED, name="LEDControl")
changed = asyncio.Event()


@device.on_write(ADDR_LED, PT_U8)
async def write_led(reg, payload):
    mode = payload[0]
    if mode <= 2 and mode != reg.storage[0]:
        reg.storage[0] = mode
        led.value(mode != 0)
        changed.set()


@device.task
async def blink():
    while True:
        await changed.wait()
        changed.clear()
        on = True
        while led_reg.storage[0] == 2:
            await asyncio.sleep_ms(500)
            if changed.is_set():
                break
            on = not on
            led.value(on)


asyncio.run(device.run())
