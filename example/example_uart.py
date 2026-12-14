"""Harp data on UART0 with an independent optional sync input.

Connect GP0 (TX) to adapter RX, GP1 (RX) to adapter TX and share ground.
Use 921600 baud, 8N1 for Harp. UART1 RX on GP9 accepts 100 kbaud sync.
A button from GP27 to ground supplies U8 register 32. Active mode also
reports both edges. Use the UART adapter's port for the host client.
"""

import asyncio
from machine import Pin, UART

from microharp import HarpDevice, UartTransport, PT_U8

DATA_UART_TX = 0
DATA_UART_RX = 1
DATA_UART_BAUD = 921_600

INPUT_PIN = 27
ADDR_DIGITAL_IN = 32

data_uart = UART(
    0,
    baudrate=DATA_UART_BAUD,
    tx=Pin(DATA_UART_TX),
    rx=Pin(DATA_UART_RX),
    timeout=0,
)

device = HarpDevice(
    transport=UartTransport(data_uart),
    sync_uart=UART(1, baudrate=100_000, rx=Pin(9), timeout=0),
    who_am_i=1234,
    fw_version=(1, 0),
    hw_version=(1, 0),
    device_name=b"microharp-uart",
    serial_number=3,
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
