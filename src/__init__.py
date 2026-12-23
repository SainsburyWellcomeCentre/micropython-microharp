"""Harp devices for MicroPython asyncio.

Install the checkout with 'mpremote connect COM8 mip install package.json'.
See README.md for installation paths, wiring and startup. In the Raspberry Pi
Pico 2 USB example, the button uses GP27 and
the optional 100 kbaud sync input uses UART1 RX on GP9.

Import the dedicated RP2 transport from microharp.usb_cdc. Set
repl=True on UsbCdcTransport to keep the USB REPL. The package
exports stream transports, device helpers and low-level protocol tools.
Run 'python -B test/test.py' on the host for the CPython checks.
"""

from .clock import Clock
from .device import HarpDevice
from .dispatch import Dispatcher
from .events import EventSource, emit_event_from_irq
from .framing import (
    MSG_EVENT,
    MSG_FLAG_ERROR,
    MSG_READ,
    MSG_WRITE,
    PT_FLOAT,
    PT_HAS_TIMESTAMP,
    PT_S8,
    PT_S16,
    PT_S32,
    PT_S64,
    PT_U8,
    PT_U16,
    PT_U32,
    PT_U64,
)
from .heartbeat import heartbeat_task
from .led import led_task
from .nvm import Nvm
from .registers import (
    EVENT,
    NONVOLATILE,
    READ_ONLY,
    READ_WRITE,
    WRITE_ONLY,
    RegisterBank,
    RegisterEntry,
)
from .transport import (
    CdcTransport,
    SlabPool,
    StreamTransport,
    UartTransport,
    usb_rx_task,
    usb_tx_task,
)

__all__ = [
    "EVENT",
    "MSG_EVENT",
    "MSG_FLAG_ERROR",
    "MSG_READ",
    "MSG_WRITE",
    "NONVOLATILE",
    "PT_FLOAT",
    "PT_HAS_TIMESTAMP",
    "PT_S8",
    "PT_S16",
    "PT_S32",
    "PT_S64",
    "PT_U8",
    "PT_U16",
    "PT_U32",
    "PT_U64",
    "READ_ONLY",
    "READ_WRITE",
    "WRITE_ONLY",
    "CdcTransport",
    "Clock",
    "Dispatcher",
    "EventSource",
    "HarpDevice",
    "Nvm",
    "RegisterBank",
    "RegisterEntry",
    "SlabPool",
    "StreamTransport",
    "UartTransport",
    "emit_event_from_irq",
    "heartbeat_task",
    "led_task",
    "usb_rx_task",
    "usb_tx_task",
]
