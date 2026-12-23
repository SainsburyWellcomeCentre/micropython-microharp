# Testing

Run commands from the repository root. The host suite needs only CPython
3.10 or later. The live benchmark needs pyserial and a running Harp device.
Board scripts run under MicroPython via the REPL. For USB access with
`mpremote`, set `REPL = True` in your application before installing it.

| Location | Purpose |
| --- | --- |
| [test/test.py](../test/test.py) | Run the host suite or select cases by name. |
| [test/host/](../test/host/) | Test library features and examples with simulated hardware. |
| [test/board/](../test/board/) | Check RP2 behavior and measure processing time on the board. |
| [test/benchmark.py](../test/benchmark.py) | Measure host round trips over USB CDC or UART. |

## Running the tests

```bash
python -B test/test.py
python -B test/test.py -v
python -B test/test.py -k dispatch -v
python -B -m unittest discover -s test/host -t test
```

The first and last commands run the same suite. Use `-v` to list individual
cases or `-k` to select a substring of the module, class or method name.
Failures set a nonzero exit status. Discovery only loads the host suite.

## Coverage

| Module | Checks |
| --- | --- |
| [Framing](../test/host/test_framing.py) | Round trips, timestamps, fragmented data, checksums and resynchronization |
| [Clock](../test/host/test_clock.py) | Anchors, compensation and concurrent updates |
| [Registers](../test/host/test_registers.py) | Identity, control defaults, clock locking and heartbeat |
| [Dispatch](../test/host/test_dispatch.py) | Mode validation, DUMP order, muted replies and pending writes |
| [Events](../test/host/test_events.py) | Active and Standby behavior, posted payload widths |
| [Storage](../test/host/test_storage.py) | Reset actions, device name, saving and restoring register values |
| [Dual core](../test/host/test_dual_core.py) | Mailbox ordering, task cancellation, locking and startup errors |
| [USB CDC](../test/host/test_usb_cdc.py) | Harp-only defaults and the optional USB REPL layout |
| [Examples](../test/host/test_examples.py) | Startup of each example, ADC samples, LED modes and motor error handling |

## Adding a test

Add a `test_*` method to the relevant class or create a `test_*.py` module
under `test/host/`. Use `unittest.TestCase` for synchronous cases and
`unittest.IsolatedAsyncioTestCase` for coroutines. Each async case gets its
own loop. The [shims](../test/host/shims.py) load the checkout as
`microharp` and provide the MicroPython APIs used by the tests.

Use [make_core and request](../test/host/support.py) for dispatcher tests.
Create a fresh fixture per test. Use a standalone script in `test/board/`
when a check requires Viper, hardware interrupts or physical cores.
Keep each script self-contained so `mpremote run` only needs the installed
library and the selected file.

## Benchmarking the library without USB traffic

[Install this checkout](../README.md#install-this-checkout) on RP2 first.
The `mpremote` commands interrupt the running application. If USB disconnects
on a soft reset, wait for the REPL to reappear and retry. Use the final
reset command to restart `main.py`.

The benchmark uses
`HarpDevice.run()` with an in-memory transport and no GPIO. Timing starts
when the transport supplies a request and ends when the last reply reaches
the transport. For each case it checks 256 replies after warm-up and
reports mean microseconds per request. A batch of eight shares one read.

```bash
mpremote connect COM8 run test/board/benchmark_core.py
mpremote connect COM8 run test/board/stream.py
mpremote connect COM8 reset
```

The stream checks cover split frames, error recovery, handler replacement,
async writes, muted replies and events during a suspended transport write.

### In-memory measurements

The measurements here and in the USB section below predate the switch
to Pico 2 examples. They were collected on a different RP2350 board.

Both versions ran from flash on the same RP2350 at 150 MHz with
MicroPython 1.29.0. The baseline used the separate RX, dispatch and TX
tasks. The single-core stream measurements include validation, register
access and reply encoding. Each column gives mean µs per request.

| U16 operation | Queued, single | Stream, single | Queued, batch of 8 | Stream, batch of 8 |
| --- | ---: | ---: | ---: | ---: |
| Read | 2,201 | 194 | 1,730 | 65 |
| Write | 2,324 | 217 | 1,811 | 80 |
| Read with async handler | 2,246 | 284 | 1,727 | 265 |
| Write with async handler | 2,346 | 321 | 1,824 | 293 |

The async handlers in this test only update register storage. Real
application handlers can add delays from I/O or other awaited work.

## Benchmarking on a live device

[`test/benchmark.py`](../test/benchmark.py) measures host round trips
over USB CDC or UART. The commands below assume `REPL = True` with Harp
on COM9. For the default Harp-only mode use the single CDC port (COM8
on the tested host). Both the PC time and the gap between device timestamps
include USB and host scheduling. The script reads TimestampSecond and
writes the current OperationControl value back, checking each reply.

```bash
uv run --no-project --with pyserial test/benchmark.py --port COM9 --read-bench 500 --write-bench 500
uv run --no-project --with pyserial test/benchmark.py --port COM9 --read-bench 16 --write-bench 16 --batch-size 64
uv run --no-project --with pyserial test/benchmark.py --port /dev/ttyACM1
```

`--skip-active` skips the listening phase. The client still writes
OperationControl for DUMP, the write benchmark and Standby cleanup.

The first Windows command measures one request at a time. The second
measures 64 requests per round trip. Compare the same batch size on both versions.
The throughput calculation excludes host-side validation between batches.

### RP2350 USB reference measurements

Measured on Windows over the secondary CDC with the REPL enabled on MicroPython 1.29.0 at
150 MHz, using the same host benchmark for both versions. The baseline
was the dual-port CDC example at `4089e75`. The updated example ran
from flash after reset. Each single-request mean covers 500 round trips.
Each throughput test covers 16 batches of 64 requests.

| Metric | Buffered CDC baseline | Dedicated RP2 CDC | Speedup |
| --- | ---: | ---: | ---: |
| TimestampSecond read | 6,316 µs | 570 µs | 11.1× |
| OperationControl write | 6,277 µs | 563 µs | 11.1× |
| Batched reads/s | 258 | 7,133 | 27.6× |
| Batched writes/s | 260 | 6,879 | 26.4× |

These results cover inline requests. Custom handlers, DUMP, UART and
dual-core operation follow different paths. The old host benchmark counted
errors from writes to the read-only SerialNumber register, so use the
updated client for both sides of a comparison.

### RP2 request checks

[`fast_requests.py`](../test/board/fast_requests.py) checks Viper decoding, timestamp and
payload encoding, mute, errors, and handoff to asyncio. Run it on an RP2
board with the library installed. This interrupts the running application.

```bash
mpremote connect COM8 run test/board/fast_requests.py
mpremote connect COM8 reset
```

## Dual-core checks on an RP2 board

[`test/board/dual_core.py`](../test/board/dual_core.py) runs on the board itself (no
Harp host needed). Core 1 runs a real `HarpDevice` over an in-memory
transport, and core 0 drives it. The script checks request/reply, posted
events, `read_reg`/`write_reg`, pin IRQ → `TaskSequence` via the mailbox,
and the clock seqlock under a racing writer, then prints the reply latency.
The test switches the internal pulls on GP14 (`TEST_PIN`) and GP15
(`PROBE_PIN`). Choose two distinct unused pins before running it.
Use the same [installation](../README.md#install-this-checkout) as above.

```bash
mpremote connect COM8 run test/board/dual_core.py
mpremote connect COM8 reset
```
