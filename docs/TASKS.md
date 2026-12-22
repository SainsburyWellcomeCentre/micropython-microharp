# Tasks and events

Create a [device](TRANSPORTS.md), add registers and tasks, then call
`asyncio.run(device.run())` once. The snippets below are independent
additions to a device named `device`. Register addresses are local to
each snippet.

## Choose an event API

| API | When to use it | Payload and mode |
| --- | --- | --- |
| `await device.emit(address, value)` | A task with an existing register | Packs the declared type or accepts bytes. The caller checks Active mode. |
| `emit = device.bind_event_register(...)` | An occasional event from a task | Creates a readable event register if absent. `await emit(value)` calls `device.emit`. |
| `source = device.add_event_source(...)` | A pin, timer or other single producer | `source.emit(word)` records a timestamp and the low 24 bits. The default packer sends one byte. |
| `post = device.add_posted_event(...)` | Integer samples from an IRQ, task or second core | `post(word)` uses the same ring with an integer-width packer. |
| `device.add_periodic_event(address, PT_U8, period_ms)` | Repeated reports of a stored byte | Reads `storage[0]` on each iteration without calling `on_read`. |

Ring-backed sources and heartbeats check Active mode when the task drains
them. Direct async emission bypasses this check. **Sending an event does
not update register storage.** Update storage separately when a READ
should return the most recent value.

## Background work

Pass a no-argument coroutine factory with `@device.task`, or pass an
already-created coroutine for a task with arguments. Yield regularly so
other work can run. Blocking I/O on the asyncio core delays dispatch.

```python
import asyncio
from microharp import PT_U16
from microharp.registers import OP_OP_MODE_ACTIVE, OP_OP_MODE_MASK, R_OPERATION_CONTROL

emit_count = device.bind_event_register(34, PT_U16, name="Count")

async def count_every(period_ms):
    count = 0
    while True:
        count = (count + 1) & 0xFFFF
        device.write_reg(34, count)
        mode = device.read_reg(R_OPERATION_CONTROL)[0] & OP_OP_MODE_MASK
        if mode == OP_OP_MODE_ACTIVE:
            await emit_count(count)
        await asyncio.sleep_ms(period_ms)

device.task(count_every(500))
```

For the clock's per-second notification, give each subscriber its own
event. The task runs when the scheduler resumes it. Multiple notifications
can coalesce before it clears the event.

```python
from microharp import READ_ONLY

device.add_u16(35, access=READ_ONLY, name="Seconds")

@device.task
async def per_second():
    tick = device.clock.tick.subscribe()
    while True:
        await tick.wait()
        tick.clear()
        device.write_reg(35, device.timestamp_now()[0] & 0xFFFF)
```

See [custom tasks](../example/example_custom_task.py) for both patterns.
The [ADC example](../example/example_periodic_event.py) advances an
absolute deadline for nominal 10 Hz sampling. A 32 µs timestamp unit
describes resolution. Scheduling delays can span many such units.

## Pin events and workers

Wire a button between GP27 and ground. The default read handler refreshes
the pin level on each host READ. The IRQ captures the level and timestamp.
With `task=`, pressing starts a worker and releasing requests cancellation.
The worker can run in Standby, even though the host only sees edge events
in Active mode.

```python
import asyncio
from machine import Pin
from microharp import PT_U8

button = Pin(27, Pin.IN, Pin.PULL_UP)

async def worker():
    while True:
        print("held")
        await asyncio.sleep_ms(200)

device.bind_pin_event(
    button, address=32, payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    task=worker, active_level=0,
)
```

Omit `task` for a plain input. Use `address=None` with a task, sequence
or `on_irq` callback to skip the register and event source. The low-level
`on_irq(level)` hook runs in the interrupt handler. Keep it short and
allocation-free. Use `finally` for worker cleanup or re-raise
`asyncio.CancelledError` after handling it. See the
[button controller](../example/example_button_controller.py).

## Mutually exclusive tasks

A sequence accepts state names. A state maps to a no-argument coroutine
factory, a pair of factory and timeout in seconds, or `None` for a passive
state. Calling the sequence with `None` requests idle. Register writes and
pin transitions can drive the same sequence.

```python
import asyncio
from machine import Pin
from microharp import PT_U8

async def run_a():
    await asyncio.sleep(10)

async def timed_out(name):
    print(name, "timed out")

sequence = device.add_task_sequence({"A": (run_a, 5)}, on_timeout=timed_out)
device.bind_pin_event(
    Pin(27, Pin.IN, Pin.PULL_UP), address=32, payload_type=PT_U8,
    trigger=Pin.IRQ_RISING | Pin.IRQ_FALLING,
    sequence=sequence, level_state={0: "A", 1: None},
)
device.bind_state_register(33, PT_U8, sequence, {1: "A", 0: None}, name="Command")
```

- Pick either `task=` or `sequence=` for a pin. A sequence requires `level_state`.
- A missing mapping key leaves the sequence alone. An explicit `None`
  requests cancellation. The command register still mirrors the written byte.
- Repeating the current state leaves its deadline unchanged. A false
  predicate in `guards={"A": predicate}` rejects entry to A.
- Natural completion returns to idle. A timeout awaits `on_timeout(name)`
  before returning to idle if the state is still current.
- A transition requests cancellation of the previous task. Cleanup can
  overlap the new task, so keep ownership of shared outputs explicit.

See the [three-state example](../example/example_3state_timeout.py) and
[simulated motor](../example/example_motor_chain.py).

## Non-pin interrupt sources

For a U16 sample the posted-event helper supplies the packer. Call the
returned function from one producer. This example exposes a callback you
can connect to a sample-ready interrupt.

```python
from microharp import PT_U16

post_sample = device.add_posted_event(64, PT_U16, name="Sample")

def sample_ready(value):
    post_sample(value)
```

For custom formats pass `pack(word, scratch)` to `add_event_source`.
The packer runs in the drain task and must return the byte count written
to the 16-byte scratch buffer. Match the register's declared width.
A ring size of 16 has 15 usable slots. A full ring drops new entries.
See the [dual-core rules](ARCHITECTURE.md#dual-core-rp2) before posting
from another core.
