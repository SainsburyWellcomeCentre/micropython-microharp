# microharp

[![GitHub release](https://img.shields.io/github/v/release/SainsburyWellcomeCentre/micropython-microharp?style=flat-square&cacheSeconds=3600)](https://github.com/SainsburyWellcomeCentre/micropython-microharp/releases)
[![GitHub issues](https://img.shields.io/github/issues/SainsburyWellcomeCentre/micropython-microharp?style=flat-square)](https://github.com/SainsburyWellcomeCentre/micropython-microharp/issues)

An asyncio-based [Harp](https://github.com/harp-tech/protocol) device library for MicroPython.
Expose registers, timestamp GPIO edges and synchronize devices over UART.
On RP2, the library accelerates ordinary streams and offers a dedicated USB CDC transport.

## Quick start on Raspberry Pi Pico 2

The examples target the standard non-wireless Raspberry Pi Pico 2 (RP2350).
Use the [Pico 2 MicroPython firmware](https://micropython.org/download/RPI_PICO2/).

The USB examples use MicroPython with `asyncio`, Viper and `machine.USBDevice`.
The UART examples need no runtime USB interface.
The [reference measurements](docs/TESTING.md) used MicroPython 1.29.0.
The USB examples set `REPL = False` at the top. This gives Harp the only
USB serial port while the application runs. Set `REPL = True` before
starting the app to keep a separate USB REPL for debugging and `mpremote`.

| Application setting | USB REPL | Harp CDC |
| --- | --- | --- |
| `REPL = False` (default) | Off | COM8 |
| `REPL = True` | COM8 | COM9 |

These are example Windows port assignments. Check yours with
`mpremote connect list` after the device reconnects.
Use COM8 for installation while the firmware REPL is available.
Close serial monitors before running `mpremote`. On Windows the board may
disconnect during the first soft reset. Wait for COM8 to reappear, then
repeat the command.

### Install this checkout

From the repository root, use [uv](https://docs.astral.sh/uv/)
to install `mpremote`, then install the local package.
The [manifest](package.json) includes the `usb-device-cdc` dependency.
Installing it with `mip` requires network access on the host.

```bash
uv tool install mpremote
mpremote connect COM8 mip install package.json
```

By default `mip` installs under `/lib`. If your board already loads
`/microharp` from the root, update that copy instead. With the USB
dependency already present, the following PowerShell command updates the
existing directory without nesting another `src` folder inside it.

```powershell
$modules = Get-ChildItem -Path src -Filter *.py | ForEach-Object { "src/$($_.Name)" }
mpremote connect COM8 cp @modules :microharp/
```

To install the published repository instead of the local checkout, use
`mpremote connect COM8 mip install github:SainsburyWellcomeCentre/micropython-microharp`.
Check which copy is loaded with
`mpremote connect COM8 exec "import microharp; print(microharp.__file__)"`.

### Start a device

This minimal app requires no GPIO wiring. Save it as `main.py` on the board
or choose a complete example below. Register 32 accepts unsigned 16-bit
reads and writes.

```python
import asyncio
from microharp import HarpDevice
from microharp.usb_cdc import UsbCdcTransport

REPL = False  # Set True during development to keep USB access to mpremote.
device = HarpDevice(UsbCdcTransport(repl=REPL), who_am_i=1234, device_name=b"my-harp")
device.add_u16(32, name="Setpoint")
asyncio.run(device.run())
```

**For development, set `REPL = True` in the [button example](example/example_secondary_cdc.py)
before copying it to `main.py`.** The commands below assume this setting.
Back up any existing `main.py` first. With the default off, each reboot
starts Harp alone and USB `mpremote` cannot edit the running app. Keep
a recovery path before making that configuration permanent.

```bash
mpremote connect COM8 cp example/example_secondary_cdc.py :main.py
mpremote connect COM8 reset
uv run --no-project --with pyserial test/benchmark.py --port COM9 --listen 5
```

The host client reads registers, requests a dump, times reads and writes,
then listens for events in Active mode. It attempts to restore Standby
on exit. A Harp client can write `0xE5` to OperationControl (address 10)
to enable Active mode with the default flags, or `0xE4` to return to Standby.

## Examples

Run one script at a time. The seven single-core USB examples create their
own Harp CDC. The UART examples use UART0 at 921600 baud, 8N1.
All nine accept optional clock sync on UART1 RX, GP9 at 100000 baud.
Set `sync_uart=None` or omit the assignment when the input is unused.

### Pico 2 wiring

The examples pass GPIO numbers to `Pin`. Use the physical pin column when
wiring the board. See the [Raspberry Pi board guide](https://www.raspberrypi.com/documentation/microcontrollers/pico-series.html)
and [Pico 2 board definitions](https://github.com/raspberrypi/pico-sdk/blob/master/src/boards/include/boards/pico2.h).

| Function | GPIO | Physical pin | Connection |
| --- | --- | --- | --- |
| Onboard LED | GP25 | Onboard | Active high, no wiring needed |
| Button | GP27 | 32 | Switch to GND, internal pull-up |
| Simulated motor cancel | GP28 | 34 | Active high, internal pull-down |
| ADC0 | GP26 | 31 | Analog input |
| UART0 TX / RX | GP0 / GP1 | 1 / 2 | Adapter RX / TX and a shared ground |
| Optional UART1 RX | GP9 | 12 | Sync input and a shared ground |

### Example scripts

| Example | What to try |
| --- | --- |
| [USB CDC button](example/example_secondary_cdc.py) | Read register 32 or watch GP27 edges. GP25 shows device status. |
| [LED control](example/example_led_control.py) | Write 0, 1 or 2 to register 32 for off, on or blink. Controls the onboard GP25 LED directly. |
| [Periodic ADC](example/example_periodic_event.py) | Sample GP26 at a nominal 10 Hz and read U16 register 33. |
| [Custom tasks](example/example_custom_task.py) | Watch registers 34–36 for a counter, clock seconds and a threshold crossing. |
| [Button controller](example/example_button_controller.py) | Hold GP27 low to run a worker, then release to cancel. |
| [Three-state sequence](example/example_3state_timeout.py) | Use GP27 or write register 33. Read the latest timeout code at 34. |
| [Simulated motor](example/example_motor_chain.py) | Start on GP27, change direction on GP28 and clear sticky errors at register 34. |
| [UART](example/example_uart.py) | Use GP0 TX and GP1 RX for Harp and GP27 for the button. |
| [Dual core](example/example_dual_core.py) | Run UART Harp on core 1. Core 0 samples GP26 and posts threshold crossings. |

## Documentation

- [API reference](docs/API.md) covers registers, data types, storage and the clock.
- [Transports](docs/TRANSPORTS.md) covers dedicated and buffered CDC, UART and custom streams.
- [Tasks and events](docs/TASKS.md) covers interrupts, event packing, guards and timeouts.
- [Architecture](docs/ARCHITECTURE.md) explains the three request paths and dual-core rules.
- [Testing](docs/TESTING.md) separates library timing from host round trips.

Run `python -B test/test.py` for the host suite or `python -B test/test.py -k events -v`
for event tests. The [RP2 scripts](test/board/) run separately through COM8.

The package sources live in [src/](src/). On the board the package is named `microharp`.

## Releasing

1. Set the new version in both `package.json` and `pyproject.toml`, and commit.
2. Push a pre-release tag to try the release out:

```bash
git tag v2.4.1-rc1
git push origin master v2.4.1-rc1
```

3. If the workflow passes, tag the same commit with the final version. If it
   fails, fix the problem and go back to step 2 with `-rc2`.

```bash
git tag v2.4.1 v2.4.1-rc1
git push origin v2.4.1
```

The [release workflow](.github/workflows/release.yml) checks that the versions
match the tag and that `package.json` lists every file in `src/`, runs the host
suite, then publishes a GitHub release with generated notes. Tags with a suffix,
such as `v2.4.1-rc1`, are published as pre-releases. The version files can
already hold the final version (`2.4.1`).

## License

**Sainsbury Wellcome Centre code, firmware, and software is released under the [BSD 3-Clause License](https://opensource.org/license/bsd-3-clause).**

## 📚 Credits

This library references the following resources:

- [harp-tech/protocol](https://github.com/harp-tech/protocol) — the official Harp protocol specification.

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Submit a pull request

## ❤ Contributors

 <a href = "https://github.com/SainsburyWellcomeCentre/micropython-microharp/graphs/contributors">
   <img src = "https://contrib.rocks/image?repo=SainsburyWellcomeCentre/micropython-microharp" alt="Contributors"/>
 </a>

## 📧 Contact

- **Author**: [Sainsbury Wellcome Centre FabLabs](https://www.sainsburywellcome.org/content/fablab)
- **Email**: [swc.fablabs@ucl.ac.uk](mailto:swc.fablabs@ucl.ac.uk)
- **Website**: [FabLabs](https://sainsburywellcomecentre.github.io/fablabs-documentation/#micropython-microharp)
