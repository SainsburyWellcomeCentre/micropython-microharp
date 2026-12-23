"""Run Harp on RP2 core 1 and a blocking ADC loop on core 0.

Harp uses UART0 TX GP0 and RX GP1 at 921600 baud, 8N1. Optional sync
uses UART1 RX GP9 at 100000 baud. Connect a button from GP27 to ground
and an analog signal to GP26. The USB REPL remains on core 0.

Register 32 reads the pin and reports both edges in Active mode. U16
register 33 holds the latest sample and posts events on threshold crossings.
Register 34 is the writable U16 threshold, initially 30000. Only core 0
posts samples. See docs/ARCHITECTURE.md for the cross-core access rules.
"""

import time

from machine import ADC, UART, Pin
from microharp import PT_U8, PT_U16, HarpDevice, UartTransport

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
    dev.sync_uart = UART(1, baudrate=100_000, rx=Pin(9), timeout=0)


# Pin IRQs must be set up on core 0; events still go out from core 1.
device.bind_pin_event(
    Pin(27, Pin.IN, Pin.PULL_UP),
    address=ADDR_DIGITAL_IN,
    payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    name="DigitalInput",
)


# ---- core 0: the application -------------------------------------------------
# Keep it in a function: once core 1 runs, new *module globals* must not be
# created (no GIL — resizing this module's dict races core 1's name lookups).
def app():
    adc = ADC(Pin(26))
    above = False
    while True:
        if device.core1_error is not None:
            raise device.core1_error
        level = adc.read_u16()
        device.write_reg(ADDR_ANALOG_IN, level)
        threshold = int.from_bytes(device.read_reg(ADDR_THRESHOLD), "little")  # host-writable
        if (level > threshold) != above:  # post on threshold crossings only
            above = level > threshold
            post_analog(level)
        time.sleep_ms(1)  # sleeping (not spinning) keeps core 1's latency low


def main():
    device.start_on_core1(setup)
    app()


main()
