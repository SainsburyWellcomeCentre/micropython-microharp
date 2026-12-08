# Architecture & performance

## Module layout

```text
src/              installed on the board as microharp/
  __init__.py     public API
  framing.py      encode/decode + viper checksum
  clock.py        Clock + sync_task (UART RX of sync packets)
  transport.py    Cdc / Uart / generic Stream transports + slab pool
  registers.py    RegisterEntry, RegisterBank, common registers 0..19
  nvm.py          File-backed non-volatile register storage
  dispatch.py     routes parsed frames to register handlers
  events.py       IRQ ring + EventSource (timestamp-at-IRQ)
  led.py          status LED task, clock-synchronized when locked
  heartbeat.py    1 Hz heartbeat EVENT when enabled
  device.py       HarpDevice — top-level orchestrator + HOFs
  queue.py        asyncio.Queue fallback for bare RP2 firmware (see below)
```

### `queue.py` — platform fallback

MicroPython's RP2 port ships with a stripped asyncio that omits
`asyncio.Queue`. `queue.py` is a self-contained implementation (Peter
Hinch, MIT) kept as a local fallback.

Callers import it with a try/except guard:

```python
try:
    from asyncio import Queue   # CPython + MicroPython ≥ 1.20 full build
except ImportError:
    from .queue import Queue    # bare RP2 / stripped firmware
```

This means:

- On CPython (used by the test suite) and on MicroPython builds that
  bundle a complete asyncio, the stdlib class is used and `queue.py`
  is never loaded.
- On a bare RP2 firmware image without asyncio.Queue the local fallback
  is loaded transparently — no source changes needed.
- If a future firmware release adds `asyncio.Queue`, the fallback
  silently becomes dead code and can be removed.

## Data flow

```text
host bytes ─▶ transport ─▶ FrameDecoder ─▶ rx_q (slab idx) ─▶ Dispatcher
                                                                   │
                                          ┌────────────────────────┴────────────────────────┐
                                          ▼                                                 ▼
                                       READ handler                                     WRITE handler
                                          │                                                 │
                                          └──▶ encode_into ──▶ tx_q (slab idx) ◀─── EventSource (IRQ)
                                                                    │
                                                                    ▼
                                                           transport ─▶ host bytes
```

Slab indices, not bytes, travel through the queues. Steady-state TX
allocates nothing.

## Clock and sync

- The sync UART RX IRQ captures `_ticks_us()` (a viper-direct read of
  the RP2 hardware timer where available, otherwise `time.ticks_us`).
- `apply_sync` back-dates the epoch by the spec's 672 µs sync offset and
  by the 600 µs packet duration so seconds align with the master's
  timeline.
- A `TickBroadcaster` fans the per-second pulse out to LED, heartbeat,
  and any other subscribers — each gets its own `asyncio.Event`.
- Without a sync master, `second_ticker` keeps the clock advancing so
  HEARTBEAT_EN still works per spec.

## IRQ → asyncio bridge

- Hard IRQs capture `_ticks_us()` and write into pre-allocated arrays,
  then set an `asyncio.ThreadSafeFlag`.
- The `Clock` has its own `sync_flag`; each `EventSource` has its own.
- Drain tasks wake within one scheduler iteration of the IRQ — no 1 ms
  polling.

## Transport wake-up

- Transports use `asyncio.StreamReader` / `StreamWriter` internally, so
  reads and writes go through the port's native poll/select wake
  mechanism. Bytes wake the task as soon as they arrive; `drain()` waits
  only when the underlying buffer is full.
- Falls back to a `sleep_ms(0)` yield-loop only on objects that can't be
  wrapped (no `fileno`).

## Slab pool

- Pre-allocated bytearrays leased by index; the index travels through
  asyncio queues, never the bytes.
- `lease()` blocks (asynchronously) when exhausted; `lease_nowait()`
  returns -1 — used by IRQ-time emission so a hard IRQ can never block.
- Zero allocation in the steady-state TX path.

## Status LED

Driven by the same per-second tick the clock publishes, so every device
on the bench blinks in unison when sync is healthy. A 4 Hz free-running
blink is the explicit "unsynced" tell. Gated by `VISUAL_EN` and
`OPLED_EN` in OperationControl.

## Heartbeat

Publishes an `R_HEARTBEAT` (U16: bit 0 `IS_SYNCHRONIZED`, bit 1
`IS_ACTIVE`) EVENT at 1 Hz when `OperationControl.HEARTBEAT_EN` (bit 2)
is set and the device is in Active mode. If only `ALIVE_EN` (bit 7,
deprecated) is set, it emits `R_TIMESTAMP_SECOND` (U32) instead.

## Operation mode gating

Per Device.md §Operation Mode, events MUST NOT be sent in Standby:

- `EventSource.run` drops entries when `OP_MODE != Active`.
- The heartbeat task does the same.
- The ring still drains, so a backlog can't grow.

## MUTE_RPL

When set, the dispatcher suppresses _every_ reply (READ, WRITE, errors,
the DUMP sequence). State-changing writes still take effect.

## DUMP

A WRITE to `OperationControl` with the DUMP bit set sends the WRITE
reply _first_, then one READ reply per readable register, then
auto-clears the DUMP bit (Device.md §Request-Reply).

## Connected / NotConnected

`HarpDevice` auto-installs a CDC line-state callback that drops
`OP_MODE` to STANDBY on DTR-high (host opens the port), so the host
never sees stale events from a previous session.

## Dual-core (RP2)

On RP2040 / RP2350, `device.start_on_core1(setup)` runs the framework on
core 1 and returns, leaving core 0 to the application. The rp2 port runs
`_thread` on core 1 **without a GIL**, so the two cores truly run in
parallel and nothing shared between them is protected implicitly. The
design: core 1 owns the whole framework, and core 0 uses a small
cross-core API.

**Core 1 owns:** the asyncio loop, dispatcher, TX/RX, sync, LED,
heartbeat, every register handler, every `@device.task`, and the UARTs
created in `setup` (a UART's IRQ is serviced by the core that constructed
it).

**Pins are bound on core 0.** On rp2 the GPIO bank interrupt is enabled
only in core 0's NVIC. A `pin.irq()` made on core 1 routes the pin to
core 1, where it never fires (verified on MicroPython 1.29, RP2350), so
`bind_pin_event` raises if called there. Core 0's IRQ only timestamps
the edge and pushes it onto the ring; core 1 encodes and sends it.

**Core 0 may use:**

| API                                   | Why it is safe                                                            |
| ------------------------------------- | ------------------------------------------------------------------------- |
| `post(value)` from `add_posted_event` | Lock-free single-producer ring + `ThreadSafeFlag`, drained on core 1.     |
| `read_reg` / `write_reg`              | Take `device.reg_lock`, which the dispatcher holds while copying/storing. |
| `timestamp_now()` / `clock.now()`     | Read-only, seqlock-consistent clock read (see below).                     |
| `core1_error`                         | Plain attribute, set if the loop dies.                                    |

**Core 0 must not:**

- **Create module globals once core 1 is running.** Put the application
  loop in a function. Without a GIL, inserting a global can resize a
  module's dict while core 1 is looking up a name in it. Core 1's tasks
  defined in that module then die with a spurious `NameError` (seen on
  hardware with core 0 code at module level). Reassigning existing
  globals is fine.
- Use asyncio at all: the loop's state is module-global and belongs to
  core 1.
- Call `emit()` or `bind_event_register` closures (they touch the slab
  pool and queues), or write `reg.storage` directly.

Supporting changes:

- **Clock seqlock.** `now()` used to re-anchor `(_seconds, _epoch_us)`
  as a side effect, and two cores doing that could tear the pair (a
  ±1 s timestamp jump). Reads are now pure: the anchor is written only
  by `apply_sync`, `set_seconds`, and `maintain()` (called by
  `second_ticker`), all on core 1, under an odd/even sequence counter.
  Readers retry if a write was in progress.
- **Mailbox.** MicroPython runs `micropython.schedule` callbacks only on
  the main thread (core 0, verified on hardware), so the `TaskSequence` / `bind_pin_event(task=)`
  path would have started tasks on core 0 against core 1's loop. In
  dual-core mode `device.mailbox` instead pushes `(fn_id, arg)` onto a
  ring drained by a core 1 task.

Limits to be aware of:

- **Prefer `UartTransport`.** USB (TinyUSB and the `usb.device.cdc`
  driver callbacks) is serviced on core 0, so with `CdcTransport` a busy
  core 0 stalls Harp traffic.
- **Reply latency.** Both cores share the flash XIP cache, the bus and
  the allocator, so core 0's activity slows core 1. In `hw_dual_core.py`
  (RP2350 at 150 MHz, in-memory transport) a READ round trip took
  4.3 ms single-core, and on dual-core: 5.6 ms mean / 6.8 ms worst with
  core 0 napping, 5.5 / 7.7 ms with core 0 churning the GC, and
  7.0 / 23 ms with core 0 spinning in a tight loop. Sleep, don't spin.
  Event timestamps are unaffected because they are captured in the IRQ.
- **Cross-core wake-up.** A `ThreadSafeFlag` set on core 0 wakes a core 1
  task in about 270 µs (median, 340 µs worst).
- **Flash writes pause the other core.** NVM saves (core 1) briefly
  freeze core 0.
- RP2 only: ESP32 and STM32 threads run under a GIL.

On-device checks: [`test/hw_dual_core.py`](../test/hw_dual_core.py) (see [TESTING.md](TESTING.md)).

---

## Performance

The hot paths use the speed-Python toolkit:

- **`_checksum` is `@micropython.viper`** — runs as native machine code
  with C-style integer typing. ~5–10× faster than a Python loop on
  viper-capable ports (RP2 / ESP32 / STM32). Falls back to a plain
  Python loop on builds without viper, and on a CPython test harness.
- **`encode_into`, `parse_header`, `Clock._compute`,
  `_convert_to_harp_ts`, and the IRQ ring `push_irq` are
  `@micropython.native`** — bytecode-free Python overhead between bulk
  operations.
- **All long-lived async loops cache attribute lookups** and bound
  methods as locals before entering their `while True:` —
  `LOAD_FAST` instead of `LOAD_ATTR` per iteration.
- **Module-level integer constants are wrapped in `const(...)`** so
  they're inlined at compile time.
- **`time.ticks_us()` is captured _inside the IRQ_**, not at
  message-encoding time, so timestamp accuracy is bounded by IRQ entry
  latency (~single-digit µs on RP2040), not by asyncio scheduling.
- **TX coalescing**: when multiple slabs are queued, the TX task
  chains memoryviews into back-to-back writes. Most CDC stacks pack
  consecutive small writes into one USB packet.

## Port matrix

| Port            |       Cdc       | Uart | Sync UART | Hard IRQ |
| --------------- | :-------------: | :--: | :-------: | :------: |
| RP2040 / RP2350 |  ✅ (MP ≥1.23)  |  ✅  |    ✅     |    ✅    |
| ESP32-S2 / S3   | ⚠ port-specific |  ✅  |    ✅     |    ⚠     |
| STM32 (Pyboard) |       n/a       |  ✅  |    ✅     |    ✅    |

ESP32 hard IRQs have stricter restrictions; `bind_pin_event` falls back
to soft IRQ semantics if `hard=True` raises. UART IRQ semantics also
differ on ESP32 — `sync_task` falls back to a polling loop automatically
if `uart.irq()` raises.
