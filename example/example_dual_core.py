"""Dual-core (RP2040 / RP2350): Harp on core 1, application on core 0.

The framework, its asyncio loop, the Harp UART and the sync UART live
on core 1.  The input pin is bound on core 0 (rp2 GPIO IRQs only fire
there); its IRQ just timestamps the edge and hands it to core 1.  Core 0
runs ordinary blocking code (no asyncio) and talks to the framework only
through the cross-core API:

    post = device.add_posted_event(...)   # post(value): EVENT from core 0
    device.write_reg(addr, value)          # update a register atomically
    device.read_reg(addr)                  # consistent copy of a register
    device.timestamp_now()                 # Harp (seconds, ticks)

UART transport is used deliberately: USB CDC is serviced by core 0, so a
busy core 0 would stall Harp traffic.  See doc/ARCHITECTURE.md
(Dual-core) for the full rules.

Wiring (Pico example):
    Harp data UART : UART(0) TX=GP0, RX=GP1, 921 600 baud, 8N1
    Sync UART      : UART(1) RX=GP5, 100 000 baud, 8N1
    Status LED     : GP25
    Input pin      : GP14 with pull-up, IRQ on both edges -> EVENT @ 32
    Analog input   : ADC0 (GP26), sampled on core 0 -> EVENT @ 33
"""

import time
from machine import ADC, Pin, UART

from microharp import HarpDevice, UartTransport, PT_U8, PT_U16

ADDR_DIGITAL_IN = 32
ADDR_ANALOG_IN = 33
ADDR_THRESHOLD = 34

device = HarpDevice(
    None,  # transport is created on core 1, in setup()
    who_am_i=1234,
    device_name=b"microharp-2core",
)

# Created on core 0 before start; posted to from core 0 only.
post_analog = device.add_posted_event(ADDR_ANALOG_IN, PT_U16, name="AnalogInput")
device.add_register(ADDR_THRESHOLD, PT_U16, name="Threshold")
device.write_reg(ADDR_THRESHOLD, 30_000)


def setup(dev):
    """Runs on core 1: UARTs created here have their IRQs on core 1."""
    dev.transport = UartTransport(UART(0, baudrate=921_600, tx=Pin(0), rx=Pin(1), timeout=0))
    dev.sync_uart = UART(1, baudrate=100_000, rx=Pin(5), timeout=0)
    dev.led_pin = Pin(25, Pin.OUT)


# Pin IRQs must be set up on core 0; events still go out from core 1.
device.bind_pin_event(
    Pin(14, Pin.IN, Pin.PULL_UP),
    address=ADDR_DIGITAL_IN,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    name="DigitalInput",
)


# ---- core 0: the application -------------------------------------------------
# Keep it in a function: once core 1 runs, new *module globals* must not be
# created (no GIL — resizing this module's dict races core 1's name lookups).
def app():
    adc = ADC(26)
    above = False
    while True:
        if device.core1_error is not None:
            raise device.core1_error
        level = adc.read_u16()
        threshold = int.from_bytes(device.read_reg(ADDR_THRESHOLD), "little")  # host-writable
        if (level > threshold) != above:  # post on threshold crossings only
            above = not above
            post_analog(level)
        time.sleep_ms(1)  # sleeping (not spinning) keeps core 1's latency low


device.start_on_core1(setup)
app()
