# Architecture and performance

## Request paths

[`HarpDevice.run()`](../src/device.py) applies nonvolatile state, connects
the transport and starts the request path, TX worker, heartbeat and
second ticker. It adds sync, LED, event, mailbox and user tasks as needed.

| Path | Used by | Where handlers run |
| --- | --- | --- |
| Stream pump | Single-core RP2 streams with native and Viper support and a queue exposing `unfinished` | The receive task awaits ordinary handlers and delegates special cases to the dispatcher. |
| Dedicated CDC | `microharp.usb_cdc.UsbCdcTransport` | The completion callback handles simple requests. The dispatcher runs custom handlers. |
| Queued | Dual-core mode, other ports and fallback configurations | Separate RX, dispatch and TX tasks. |

On the queued path [FrameDecoder](../src/framing.py) validates complete
frames. RX copies each frame into a leased slab. The [dispatcher](../src/dispatch.py)
checks access and write size, calls handlers and queues replies. The TX
task releases a slab after its write completes. Queues carry indices.

The bundled [queue](../src/queue.py) supplies `unfinished`, which counts
queued items and writes still in progress. `HarpDevice` prefers
`asyncio.Queue` where available. A missing `unfinished` counter selects
the queued path for ordinary streams.

### Single-core RP2 streams

On a Viper-enabled RP2 build with the bundled queue, `HarpDevice.run()`
uses `StreamPump` for ordinary transports. The same task reads bytes,
validates requests, awaits register handlers, and sends the replies.
It processes up to eight chunks before yielding explicitly. The 256-entry
lookup table holds references to live registers and checks the bank on
cache misses. Late registration and handler replacement remain supported.

The pump owns its buffers across awaits. A pending handler runs once and
its result determines the reply. Invalid or special frames such as DUMP
go to the streaming decoder and dispatcher. Events keep using the TX
queue. If a queued write is pending, the pump queues replies behind it.
An event arriving during a direct write waits for the write to finish.

Dual-core devices, other ports and builds without the accelerator keep
the separate RX, dispatcher and TX tasks. A transport with its own Harp
binding also keeps its existing tasks.

### Dedicated RP2 CDC

`UsbCdcTransport` configures only the Harp CDC by default. With `repl=True`
it retains the built-in USB interfaces and appends Harp after them.
Both modes use a 128-byte receive buffer and a 256-byte reply
buffer. `FastRequests.process` checks lengths, checksums, access bits and
handler identities before committing writes. It processes a prefix of
requests per USB completion. A partial request stays at the start of the
receive buffer for the next packet. The next OUT transfer waits for the
combined IN reply to complete, so USB keeps exclusive use of the reply
buffer while sending.

When a request needs asyncio, the unprocessed suffix goes to the stream
decoder. The transport waits for the RX and TX queues to drain before
resuming inline dispatch. This keeps mixed requests and DUMP replies in
order. A clock update in progress also forces this handoff. The callback
only runs on the clock owner's core.

## Clock and sync

[Clock](../src/clock.py) represents a timestamp as unsigned seconds and
32 µs ticks within the second. There are 31,250 ticks per second.
`second_ticker` maintains the anchor and publishes second changes when
there is no sync master. Each subscriber uses its own asyncio event.

The optional sync input expects a dedicated UART at 100000 baud, 8N1.
A packet contains `AA AF` followed by a little-endian U32 seconds value.
The current decoder reads bytes 2–5 without validating the header.
Keep unrelated serial traffic off that UART.

When available, an RX-idle interrupt timestamps the end of a burst and
subtracts the six-byte transmission time (600 µs at 100000 baud).
The fallback uses a stream reader or polling. The sync task passes
`latency_us=1160` to `apply_sync`, which subtracts that adjustment and
the 672 µs offset from the estimated first-byte time. These are the
implementation's compensation values. Verify alignment against your
own timing source if absolute phase matters.

## Events and status

An [EventSource](../src/events.py) captures a timestamp and a 24-bit word
in a single-producer ring and sets a `ThreadSafeFlag`. A task drains it,
translates the captured time, packs the payload and leases a TX slab.
The ring can drop entries if the producer overtakes the consumer.
See [Tasks and events](TASKS.md) for the separate direct emission API.

In Active mode the [heartbeat](../src/heartbeat.py) publishes register 18
at clock ticks when `OP_HEARTBEAT_EN` is enabled. Bit 0 reports synchronization
and bit 1 reports Active. The deprecated `OP_ALIVE_EN` sends register 8
instead when heartbeat is disabled. The message carries the clock's
second snapshot with ticks set to zero.

The [status LED](../src/led.py) requires both `OP_VISUAL_EN` and
`OP_OPLED_EN`. It toggles every two seconds in Active and every four
seconds in Standby. When synchronized it derives phase from the seconds
counter. Otherwise it sleeps between toggles. The driver uses logical
zero for off. The Pico 2 USB button example drives the onboard
GP25 LED directly. The LED control example leaves the status task disabled
so register 32 has exclusive control of the LED.

## OperationControl

The boot value is `0xE4` (Standby). Both CDC transports clear the two
mode bits on a line-state notification with DTR high. The other bits
remain unchanged.

- Mute suppresses READ, WRITE and error replies, including the DUMP
  sequence. Writes can still change state. The dispatcher checks mute
  after a control write, so setting it silences the acknowledgment.
- A successful unmuted DUMP write queues its WRITE reply first. The
  dispatcher clears DUMP before reading registers, so the dumped control
  byte shows the bit clear. Each readable register gets a timestamped reply.
- The ring drain and heartbeat check Active mode. Direct `device.emit`
  calls require application-level gating. Mute does not disable events.

## Dual-core (RP2)

Use [example_dual_core.py](../example/example_dual_core.py) with
`device.start_on_core1(setup)`. The RP2350 build used for testing
runs the cores without a shared interpreter lock.

| Core | Responsibilities |
| --- | --- |
| 0 | Bind GPIO interrupts before startup, run the blocking application and use the cross-core helpers. |
| 1 | Create UARTs inside `setup(device)`, run asyncio, dispatch requests and handle events. |

Use UART for data. Dedicated CDC requires single-core operation.
The framework rejects `bind_pin_event` on core 1. On the tested board,
GPIO interrupts bound there did not fire.

- Keep core 0 work in a function. Adding module globals while core 1 is
  looking up names can resize the shared dictionary. Check
  `device.core1_error` periodically and allow the second core time to run.
- Use only one producer for each `post(value)` function. A post sends an
  event. Use `write_reg` separately when host reads need the latest value.
- `read_reg` and `write_reg` share a lock with the dispatcher's synchronous
  storage operations. The lock does not cover arbitrary handler code.
  Avoid competing writers to the same storage.
- `timestamp_now()` reads the clock anchor with a sequence counter.
  Anchor writers run on the framework core. Reads retry up to 64 times when a write is
  in progress. An interrupted writer can outlast that limit. Avoid clock queries in a hard IRQ on the writer's core.
- The mailbox forwards pin-driven task transitions to core 1. In
  single-core mode the equivalent work uses `micropython.schedule`.
  Keep asyncio calls and direct event emission on the framework core.

See [Testing](TESTING.md) for the dual-core checks and separate
measurements of core processing time and host round trips.
