"""Sample ADC0 on GP26 at a nominal 10 Hz and publish U16 register 33.

A READ samples the ADC on demand. The periodic task also samples in
Standby. Only Active mode sends events on USB CDC. UART1 RX
on GP9 accepts optional 100 kbaud clock sync.
"""

import asyncio
import time
from machine import ADC, Pin, UART

from microharp import HarpDevice, PT_U16
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True to keep the USB REPL alongside Harp.

ADDR_ADC = 33
SAMPLE_PERIOD_MS = 100
adc = ADC(Pin(26))

device = HarpDevice(
    transport=UsbCdcTransport(repl=REPL),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    device_name=b"microharp-adc",
    serial_number=4,
)

# The posted-event helper packs both bytes and gates events on Active mode.
post_sample = device.add_posted_event(ADDR_ADC, PT_U16, name="ADC")


@device.on_read(ADDR_ADC, PT_U16)
async def read_adc(reg):
    device.write_reg(ADDR_ADC, adc.read_u16())


@device.task
async def adc_stream():
    deadline = time.ticks_ms()
    while True:
        raw = adc.read_u16()
        post_sample(raw)
        device.write_reg(ADDR_ADC, raw)
        deadline = time.ticks_add(deadline, SAMPLE_PERIOD_MS)
        delay = time.ticks_diff(deadline, time.ticks_ms())
        if delay <= 0:
            # Skip missed samples instead of emitting a burst.
            deadline = time.ticks_add(time.ticks_ms(), SAMPLE_PERIOD_MS)
            delay = SAMPLE_PERIOD_MS
        await asyncio.sleep_ms(delay)


asyncio.run(device.run())
