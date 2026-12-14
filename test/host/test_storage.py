import os
import tempfile
import unittest

from microharp.framing import (
    MSG_FLAG_ERROR,
    MSG_READ,
    MSG_WRITE,
    PT_U8,
    PT_U16,
)
from microharp.nvm import Nvm, apply_boot_state
from microharp.registers import (
    NONVOLATILE,
    R_DEVICE_NAME,
    R_RESET_DEV,
    READ_WRITE,
    RST_BOOT_DEF,
    RST_BOOT_EE,
    RST_DEF,
    RST_EE,
    RST_NAME_TO_DEFAULT,
    RST_SAVE,
    RegisterEntry,
)

from .support import make_core, request

W_ERR = MSG_WRITE | MSG_FLAG_ERROR


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_reset_without_storage(self):
        core = make_core()
        r = await request(core, MSG_READ, R_RESET_DEV, PT_U8)
        self.assertEqual(
            r[0], (MSG_READ, R_RESET_DEV, bytes([RST_BOOT_DEF])), "ResetDev READ → BOOT_DEF (no NVM)"
        )
        for bad in (RST_BOOT_DEF, RST_BOOT_EE, 0x10, RST_DEF | RST_SAVE, RST_SAVE, RST_EE):
            r = await request(core, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([bad]))
            self.assertEqual(r[0][0], W_ERR, f"ResetDev write 0x{bad:02X} without NVM → error")
        self.assertEqual(core.reboots, [], "no reboot after rejected ResetDev writes")
        r = await request(core, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([RST_DEF]))
        self.assertEqual(r[0][0], MSG_WRITE, "RST_DEF → WRITE reply")
        self.assertEqual(core.reboots, [1], "RST_DEF → reboot after reply")

    async def test_name_without_storage(self):
        core = make_core(device_name=b"default")
        dn_payload = b"renamed".ljust(25, b"\x00")
        r = await request(core, MSG_WRITE, R_DEVICE_NAME, PT_U8, dn_payload)
        self.assertTrue(
            r[0][0] == MSG_WRITE and r[0][2].rstrip(b"\x00") == b"default",
            "DeviceName write w/o NVM → reply with default",
        )
        self.assertEqual(core.reboots, [], "DeviceName write w/o NVM → no reboot")

    async def test_save_restore_and_reset(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = tmp.name
        nvm = Nvm(os.path.join(tmpdir, "nvm.bin"))
        core = make_core(nvm=nvm, device_name=b"default")
        bk = core.bank
        bk.add(RegisterEntry(40, PT_U16, access=READ_WRITE | NONVOLATILE, name="Gain"))
        bk.add(RegisterEntry(41, PT_U8, access=READ_WRITE, name="Volatile"))
        self.assertIs(apply_boot_state(bk, nvm), False, "no NVM image → defaults")
        self.assertEqual(bk.get(R_RESET_DEV).storage[0], RST_BOOT_DEF, "no NVM image → BOOT_DEF")  # type: ignore[union-attr]

        r = await request(core, MSG_WRITE, R_DEVICE_NAME, PT_U8, b"bench-3".ljust(25, b"\x00"))
        self.assertEqual(r[0][2].rstrip(b"\x00"), b"bench-3", "DeviceName write w/ NVM → reply with new name")
        self.assertEqual(
            nvm.read(), {R_DEVICE_NAME: b"bench-3".ljust(25, b"\x00")}, "DeviceName write w/ NVM → persisted"
        )
        self.assertEqual(core.reboots, [1], "DeviceName write w/ NVM → reboot after reply")

        bk.get(40).storage[:] = b"\x34\x12"  # type: ignore[union-attr]
        bk.get(41).storage[0] = 9  # type: ignore[union-attr]
        r = await request(core, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([RST_SAVE]))
        self.assertTrue(r[0][0] == MSG_WRITE and core.reboots == [1, 1], "SAVE w/ NVM → reply + reboot")
        self.assertEqual(set(nvm.read()), {R_DEVICE_NAME, 40}, "SAVE stores only NONVOLATILE registers")  # type: ignore[arg-type]

        # "Reboot": fresh bank restores the saved values.
        core2 = make_core(nvm=nvm, device_name=b"default")
        bk2 = core2.bank
        bk2.add(RegisterEntry(40, PT_U16, access=READ_WRITE | NONVOLATILE, name="Gain"))
        bk2.add(RegisterEntry(41, PT_U8, access=READ_WRITE, name="Volatile"))
        self.assertIs(apply_boot_state(bk2, nvm), True, "NVM image → booted from NVM")
        self.assertEqual(bk2.get(R_RESET_DEV).storage[0], RST_BOOT_EE, "NVM image → BOOT_EE")  # type: ignore[union-attr]
        self.assertEqual(
            bytes(bk2.get(R_DEVICE_NAME).storage).rstrip(b"\x00"), b"bench-3", "NVM restores DeviceName"
        )  # type: ignore[union-attr]
        self.assertEqual(bytes(bk2.get(40).storage), b"4\x12", "NVM restores NONVOLATILE app register")  # type: ignore[union-attr]
        self.assertEqual(bk2.get(41).storage[0], 0, "volatile app register keeps default")  # type: ignore[union-attr]

        r = await request(core2, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([RST_EE]))
        self.assertTrue(r[0][0] == MSG_WRITE and core2.reboots == [1], "RST_EE w/ NVM → reply + reboot")
        r = await request(core2, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([RST_NAME_TO_DEFAULT]))
        self.assertTrue(
            r[0][0] == MSG_WRITE and set(nvm.read()) == {40}, "NAME_TO_DEFAULT drops stored name only"
        )  # type: ignore[arg-type]
        r = await request(core2, MSG_WRITE, R_RESET_DEV, PT_U8, bytes([RST_DEF]))
        self.assertTrue(r[0][0] == MSG_WRITE and nvm.read() is None, "RST_DEF erases NVM")
        self.assertEqual(core2.reboots, [1, 1, 1], "every reset action rebooted once")
