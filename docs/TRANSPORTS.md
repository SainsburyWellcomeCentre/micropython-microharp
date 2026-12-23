# Transports

Choose one transport for each device. The examples below are independent.
By default, `UsbCdcTransport()` exposes a single USB CDC port for Harp.
Use `UsbCdcTransport(repl=True)` to keep MicroPython's USB REPL alongside it.
On the tested Windows host, Harp used COM8 alone or COM9 with the REPL
on COM8. Check the assigned ports after each change. UART transports
leave the firmware USB configuration alone.

| Transport | Use it for | Request handling |
| --- | --- | --- |
| `UsbCdcTransport` | Dedicated CDC on single-core RP2 with Viper | USB callback with asyncio fallback |
| `CdcTransport` | An existing buffered CDC or a composite device | Stream |
| `UartTransport` | A hardware UART, including dual-core RP2 | Stream |
| `StreamTransport` | Another compatible MicroPython stream | Stream |

Ordinary single-core RP2 streams can use the accelerated
[request loop](ARCHITECTURE.md#single-core-rp2-streams) automatically.
Other configurations use the queued dispatcher.

## Dedicated RP2 CDC

Install `usb-device-cdc` and use a firmware build with `machine.USBDevice`
and Viper. Import this transport from its submodule. It owns the runtime
USB configuration as soon as you create it. Do not call
`usb.device.get().init()` in the same setup.

```python
import asyncio
from microharp import HarpDevice
from microharp.usb_cdc import UsbCdcTransport

REPL = False
device = HarpDevice(UsbCdcTransport(repl=REPL), who_am_i=1234)
device.add_u16(32)
asyncio.run(device.run())
```

Set `REPL = True` before creating the transport if you use USB
`mpremote` or want to see console output. Changing the variable later
does not reconfigure USB. A Harp-only `main.py` disables the USB console
again at each boot. Plan for recovery before installing it.

Plain register requests can run between bytecodes of an application task.
Use `device.write_reg` or a single slice assignment for a complete value.
Use an async handler for a read or write that requires several steps.
Custom handlers, DUMP and timestamped requests run on the asyncio path.
See [example_secondary_cdc.py](../example/example_secondary_cdc.py).

## Buffered CDC

Use `CdcTransport` when the application manages the CDC interface or
adds other runtime USB interfaces. The board needs the
`usb.device.cdc` module and runtime USB support.

```python
import asyncio
import usb.device
from usb.device.cdc import CDCInterface
from microharp import HarpDevice, CdcTransport

REPL = False
cdc = CDCInterface(baudrate=1_000_000, timeout=0, txbuf=2048, rxbuf=512)
usb.device.get().init(cdc, builtin_driver=REPL)
device = HarpDevice(CdcTransport(cdc), who_am_i=1234)
asyncio.run(device.run())
```

For both CDC transports a line-state change with DTR high clears the
OperationControl mode bits. Other flags remain unchanged. After connecting,
the host should set the desired mode explicitly. Opening a port does not
guarantee that previously buffered bytes have been discarded.

## UART

For the [UART example](../example/example_uart.py), connect adapter RX to
GP0, adapter TX to GP1 and share ground. Match the host baud rate to UART0.
Optional clock sync uses a separate UART at 100000 baud.

```python
import asyncio
from machine import Pin, UART
from microharp import HarpDevice, UartTransport

data = UART(0, baudrate=921_600, tx=Pin(0), rx=Pin(1), timeout=0)
device = HarpDevice(UartTransport(data), who_am_i=1234)
asyncio.run(device.run())
```

For a host adapter on COM12, use
`uv run --no-project --with pyserial test/benchmark.py --port COM12 --baud 921600`. The adapter port
is independent of any USB interfaces on the board.

## Custom streams

`StreamTransport(stream)` expects a stream with `readinto(buf)` and
`write(data)`. It tries MicroPython's asyncio stream wrappers first. If
construction raises `TypeError` or `AttributeError`, it uses nonblocking
I/O with cooperative yields. In this fallback, `write` returns a byte count
or `None` when it needs to retry.

You can also supply a transport directly. Its `async read_some(buf)`
should fill the provided buffer and return the number of bytes read.
Its `async write(data)` must consume all bytes before returning, or copy
them into transport-owned storage. A read can split a frame and a write
can contain several frames. See [the in-memory test](../test/board/stream.py).

## Buffer sizing

Each queued message occupies one preallocated bytearray (a slab).
The defaults are 16 slabs of 64 bytes, an RX queue of 8 and a TX queue
of 16. A timestamped frame needs 12 bytes plus its payload. The default
slab therefore fits 52 payload bytes. Increase `slab_size` before adding
larger registers. The fast processor handles up to 64 bytes per frame and
hands larger requests or replies to the regular path. The one-byte length
field limits a timestamped frame to 245 payload bytes.

Queues carry slab indices. When the pool is empty, `await slabs.lease()`
waits for a release. Event IRQs use a separate finite ring. A full ring
drops the new entry. Increasing slab count alone does not resize the ring.
