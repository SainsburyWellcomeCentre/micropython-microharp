# API reference

Use the [quick start](../README.md#start-a-device) for a complete application.
The examples below assume you have chosen a [transport](TRANSPORTS.md).

## Top-level imports

```python
from microharp import (
    HarpDevice,
    CdcTransport, UartTransport, StreamTransport,
    Clock, EventSource,
    RegisterEntry, RegisterBank,
    PT_U8, PT_S8, PT_U16, PT_S16, PT_U32, PT_S32,
    PT_U64, PT_S64, PT_FLOAT, PT_HAS_TIMESTAMP,
    READ_ONLY, WRITE_ONLY, READ_WRITE, EVENT, NONVOLATILE,
    Nvm, SlabPool, Dispatcher, usb_rx_task, usb_tx_task,
    heartbeat_task, led_task, emit_event_from_irq,
    MSG_READ, MSG_WRITE, MSG_EVENT, MSG_FLAG_ERROR,
)
```

## HarpDevice

Import `UsbCdcTransport` separately from `microharp.usb_cdc` on RP2.
`UsbCdcTransport(*, repl=False)` exposes Harp alone by default. Pass
`repl=True` to keep the USB REPL. This setting belongs to the transport.

Pass the transport as the first argument to `HarpDevice`. All other parameters are
keyword-only. These are the defaults.

### Construction

```python
device = HarpDevice(
    transport,
    sync_uart=None,             # machine.UART or None
    led_pin=None,               # machine.Pin or None
    who_am_i=0,
    fw_version=(1, 0),          # (major, minor) or (major, minor, patch)
    hw_version=(1, 0),
    harp_version=(1, 13),
    device_name=b"harp-mpy",
    serial_number=0,
    core_id=b"",                # R_VERSION CORE_ID (<= 3 chars)
    interface_hash=b"",         # R_VERSION INTERFACE_HASH (20-byte SHA-1 of device.yml)
    uid=None,                   # Up to 16 bytes, defaults to machine.unique_id()
    tag=b"",                    # R_TAG (<= 8 bytes), e.g. short git hash
    nvm_path=None,              # File for non-volatile registers, disabled by default
    slab_count=16,
    slab_size=64,
    rx_q_size=8,
    tx_q_size=16,
)
```

With `sync_uart=None` the clock runs freely. With `led_pin=None` the device
skips the status LED task. Versions take two or three integers. Use ASCII
bytes for the name (up to 24 characters).

### Non-volatile storage

Pass `nvm_path="/harp_nvm.bin"` to give the device persistent storage.
The device restores `R_DEVICE_NAME` and registers with the `NONVOLATILE`
flag (for example, `access=READ_WRITE | NONVOLATILE`) when `run()` starts.
A valid image sets `RST_BOOT_EE`. Matching addresses and lengths restore
storage directly without calling `on_write`.

Write `RST_SAVE` to `R_RESET_DEV` to save all flagged registers, or
`RST_DEF` to erase the image. A host write to `R_DEVICE_NAME` saves the
name and reboots. File replacement removes the old image before renaming
the temporary file, so a power interruption can lose the saved settings.

Without NVM, `RST_SAVE` and `RST_EE` return errors, DeviceName writes
keep the default, and `R_RESET_DEV` reads `RST_BOOT_DEF`.

### Register helpers

Start application addresses at 32. `device.add_register(address, payload_type,
n_elements=1, access=READ_WRITE, on_read=None, on_write=None, name="")`
returns a `RegisterEntry`. Only the first two arguments can be positional.
Use `add_u8`, `add_s8`, `add_u16`, `add_s16`, `add_u32` or `add_float` to
supply the type automatically.

```python
device.add_u8(32, name="Mode")

@device.on_write(32, PT_U8)
async def write_mode(reg, payload):
    if payload[0] > 2:
        return 1
    reg.storage[0] = payload[0]

@device.on_read(33, PT_U8, name="IsRunning")
async def read_running(reg):
    reg.storage[0] = int(device.read_reg(32)[0] != 0)
```

- A new `@device.on_read` register is read-only. A new `@device.on_write`
  register is write-only. On an existing register, each decorator adds
  its permission and replaces the corresponding handler.
- A read handler refreshes the little-endian `bytearray` in `reg.storage`.
  A write handler takes responsibility for updating storage. A successful
  reply contains that storage. Return `None` for success or a non-`None`
  error code to request a WRITE error. Validate before changing storage.
- The write payload is a borrowed memoryview. Use `bytes(payload)` to keep
  it after the handler returns. Avoid changing the length of storage.
- `device.set_name("example")` sets the default before NVM restore.
  `device.set_harp_version((1, 13))` updates the legacy protocol bytes
  and the protocol field in `R_VERSION`.

### Event helpers

Direct async emission leaves register storage and mode checks to the caller.
Ring-backed sources check Active mode when drained. See [tasks and events](TASKS.md)
for code, packing and timing.

| Helper | Purpose |
| --- | --- |
| `add_event_source(address, payload_type, *, port=255, ring_size=16, pack=None)` | Returns an `EventSource` with IRQ-safe `.emit(word)` and a drain task. |
| `add_periodic_event(address, payload_type, period_ms, *, pack=None, port=255)` | Pass `storage[0]` to an event source immediately and then every `period_ms`. |
| `bind_pin_event(pin, *, trigger, address=None, payload_type=None, ...)` | Supply an address for U8 edge reports. Use `task=` or `sequence=` to drive a worker. |
| `bind_event_register(address, payload_type, *, n_elements=1, name="")` | Return an async emitter and add a readable event register if missing. |
| `bind_state_register(address, payload_type, sequence, mapping, *, name="")` | Map a U8 command to a sequence. READ returns the last written command. |
| `await emit(address, payload, payload_type=None)` | Push an ad-hoc EVENT. `payload` may be bytes-like, an int/float, or a list/tuple. |

### Task helpers

| Helper | Purpose |
| --- | --- |
| `@task` / `task(coro)` | Register an extra coroutine (no-arg async function or coroutine object) for `run()`. |
| `add_task_sequence(states, *, guards=None, on_timeout=None)` | N-state mutually-exclusive task sequence with per-state `wait_for` timeouts and gates. |
| `await run()` | Launch every core task + your event sources + your tasks. |

### Dual-core (RP2040 / RP2350)

Run the framework on core 1 and your application on core 0. See
[ARCHITECTURE.md § Dual-core](ARCHITECTURE.md#dual-core-rp2) for the rules.

| Helper | Purpose |
| --- | --- |
| `start_on_core1(setup=None, *, stack_size=16384)` | Start the loop on core 1 and return. `setup(device)` runs on core 1 first. Create UARTs there. |
| `add_posted_event(address, payload_type, *, name="", pack=None, ring_size=16)` | R/O EVENT register + synchronous `post(value)` safe from core 0 and hard IRQs (one producer, ≤ 24-bit values). |
| `read_reg(address)` / `write_reg(address, data)` | Copy bytes or replace storage with a scalar or exact-length buffer. Both bypass handlers. |
| `core1_error` | The exception that ended the core 1 loop, or `None`. |

`transport` may be `None` at construction when `setup` assigns `device.transport`.
Call `bind_pin_event` on core 0 before startup. The library rejects pin binding on core 1.

### Clock access

| Helper | Purpose |
| --- | --- |
| `device.clock` | The `Clock` instance. Read `.now()` or subscribe to `.tick`. |
| `timestamp_now()` | `(seconds, ticks)` with 31,250 ticks per second. Safe from either core. |

## Payload types

| Constant | Wire type | Element size |
| --- | --- | ---: |
| `PT_U8` | unsigned 8 | 1 |
| `PT_S8` | signed 8 | 1 |
| `PT_U16` | unsigned 16 | 2 |
| `PT_S16` | signed 16 | 2 |
| `PT_U32` | unsigned 32 | 4 |
| `PT_S32` | signed 32 | 4 |
| `PT_U64` | unsigned 64 | 8 |
| `PT_S64` | signed 64 | 8 |
| `PT_FLOAT` | IEEE 754 | 4 |
| `PT_HAS_TIMESTAMP` | Wire flag for a 6-byte timestamp | — |

## Register access bits

| Constant | Meaning |
| --- | --- |
| `READ_ONLY` | Host may issue READ. |
| `WRITE_ONLY` | Host may issue WRITE. |
| `READ_WRITE` | Both (= `READ_ONLY \| WRITE_ONLY`). |
| `EVENT` | Register can also be the source of EVENT messages. |
| `NONVOLATILE` | Include in NVM save and restore when enabled. |

## RegisterEntry

To construct an entry directly, add it to the device bank.

```python
entry = RegisterEntry(40, PT_U16, n_elements=2, access=READ_WRITE, name="Pair")
device.bank.add(entry)
```

Each entry exposes `address`, `payload_type`, `n_elements`, `access`, `storage`
(bytearray), `on_read`, `on_write` and `name`.

## Standard registers

The constructor installs addresses 0–19. Import the following constants
from `microharp.registers`.

| Addr | Name | Notes |
| ---: | --- | --- |
| 0 | `R_WHO_AM_I` | Identifies device model. |
| 1-7 | Legacy versions | Hardware, assembly, protocol and firmware bytes. |
| 8 | `R_TIMESTAMP_SECOND` | Read the current second or set the clock while unlocked. |
| 9 | `R_TIMESTAMP_MICRO` | 32 µs ticks within the current second. |
| 10 | `R_OPERATION_CONTROL` | Mode, heartbeat, DUMP, mute, visual, operation LED and legacy alive flags. |
| 11 | `R_RESET_DEV` | Reads `RST_BOOT_DEF` or `RST_BOOT_EE`. Write one action bit. |
| 12 | `R_DEVICE_NAME` | 25-byte ASCII name (null-padded), non-volatile. |
| 13 | `R_SERIAL_NUMBER` | Deprecated. U16, read-only. |
| 14 | `R_CLOCK_CONFIG` | `CLK_LOCK` / `CLK_UNLOCK` gate `R_TIMESTAMP_SECOND` writes. Boots unlocked. No clock output (GEN/REP = 0). |
| 15 | reserved | Read-only placeholder (was `R_TIMESTAMP_OFFSET`). |
| 16 | `R_UID` | 16 bytes. Defaults to `machine.unique_id()`. |
| 17 | `R_TAG` | 8 bytes supplied through `tag=`. |
| 18 | `R_HEARTBEAT` | bit 0 `IS_SYNCHRONIZED`, bit 1 `IS_ACTIVE`. Emitted at 1 Hz in Active mode when `HEARTBEAT_EN`. |
| 19 | `R_VERSION` | 32 bytes holding version triples, `CORE_ID` and `INTERFACE_HASH`. |

OperationControl starts at `0xE4` in Standby. `0xE5` selects Active with
the same flags. To preserve custom flags, change only the low two bits.
Setting `OP_MUTE_REPLIES` suppresses replies, including the write that
enables it. Events remain independent. An unmuted `OP_DUMP` write sends
its WRITE reply first, clears DUMP and enumerates readable registers.

Writing zero to ResetDevice does nothing. Choose one of `RST_DEF`, `RST_EE`,
`RST_SAVE`, `RST_NAME_TO_DEFAULT` or `RST_UPDATE_FIRMWARE`. The last
requests the bootloader. The device gives pending replies a bounded
time to drain before rebooting.

## EventSource

With an address, `bind_pin_event` returns the same kind of source as
`add_event_source`. For a custom interrupt source, bind the method once
during setup.

```python
src = device.add_event_source(41, PT_U8)
emit_sample = src.emit

def sample_ready(value):
    emit_sample(value)
```

The ring stores the timestamp and low 24 bits of each word. A drain task
calls `pack(word, scratch)` to produce the payload. Return the number of
bytes written. The default packer writes one byte.

## Clock

```python
device.clock.now()              # (seconds, ticks)
device.clock.tick.subscribe()   # asyncio.Event for per-second tick
```

The clock's per-second pulse fans out to LED, heartbeat, and any
subscriber via `TickBroadcaster`. See [ARCHITECTURE.md](ARCHITECTURE.md)
for sync details.
