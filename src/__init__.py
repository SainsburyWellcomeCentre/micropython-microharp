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

from .framing import (
    MSG_READ,
    MSG_WRITE,
    MSG_EVENT,
    MSG_FLAG_ERROR,
    PT_U8,
    PT_S8,
    PT_U16,
    PT_S16,
    PT_U32,
    PT_S32,
    PT_U64,
    PT_S64,
    PT_FLOAT,
    PT_HAS_TIMESTAMP,
)
from .clock import Clock
from .registers import RegisterEntry, RegisterBank, READ_ONLY, WRITE_ONLY, READ_WRITE, EVENT, NONVOLATILE
from .nvm import Nvm
from .transport import (
    CdcTransport,
    UartTransport,
    StreamTransport,
    SlabPool,
    usb_rx_task,
    usb_tx_task,
)
from .dispatch import Dispatcher
from .led import led_task
from .heartbeat import heartbeat_task
from .events import emit_event_from_irq, EventSource
from .device import HarpDevice
