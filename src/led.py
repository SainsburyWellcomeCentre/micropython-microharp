"""Status LED controlled by VISUAL_EN and OPLED_EN.

With both bits set, the LED toggles every two seconds in Active mode
and every four seconds in Standby. Sync selects the phase from the
seconds counter. Otherwise the task sleeps between toggles.
Use a value() adapter for an active-low output.
"""

import asyncio


from machine import Pin


from .clock import Clock
from .registers import (
    RegisterBank,
    R_OPERATION_CONTROL,
    OP_OP_MODE_MASK,
    OP_OP_MODE_ACTIVE,
    OP_VISUAL_EN,
    OP_OPLED_EN,
)

_LED_EN = OP_VISUAL_EN | OP_OPLED_EN


async def led_task(pin: Pin, clock: Clock, bank: RegisterBank):
    """Drive `pin` (a `machine.Pin`) according to clock + OperationControl.

    `pin.value(0)` turns the LED off and `pin.value(1)` turns it on.
    """
    tick_ev = clock.tick.subscribe()
    op_reg = bank.get(R_OPERATION_CONTROL)

    def visual_en() -> bool:
        # The status LED shows the operation mode, so it needs both
        # VISUAL_EN (visual indicators on) and OPLED_EN (op-mode LED on).
        return op_reg is None or (op_reg.storage[0] & _LED_EN) == _LED_EN

    def is_active() -> bool:
        return op_reg is not None and (op_reg.storage[0] & OP_OP_MODE_MASK) == OP_OP_MODE_ACTIVE

    state = 0
    while True:
        if not visual_en():
            pin.value(0)
            # Re-check periodically; this is a slow path.
            await asyncio.sleep_ms(100)
            continue

        if clock.synced:
            # Wait for the next second-rollover.
            await tick_ev.wait()
            tick_ev.clear()
            if not visual_en():
                pin.value(0)
                continue

            if is_active():
                # Bit 1 changes every two seconds.
                pin.value(not (clock._seconds & 0x2))
            else:
                pin.value(not (clock._seconds & 0x4))
        else:
            # Free-running blink — explicitly NOT clock-aligned, so the
            # visual cue for "unsynced" is unmistakable.
            state ^= 1
            pin.value(state)
            if is_active():
                await asyncio.sleep_ms(2000)
            else:
                await asyncio.sleep_ms(4000)
            # If sync gets acquired during the sleep, fall through to the
            # synced branch on next iteration.
