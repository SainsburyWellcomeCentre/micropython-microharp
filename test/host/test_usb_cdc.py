"""Check both USB layouts without connecting a physical device."""

import struct
import sys
import unittest
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .shims import ROOT, machine


class Descriptor:
    def __init__(self, buf):
        self.b = buf
        self.o = 0

    def extend(self, data):
        self.b[self.o : self.o + len(data)] = data
        self.o += len(data)


class UsbLayoutTests(unittest.TestCase):
    def setUp(self):
        self.usb = Mock()
        self.header = bytes([9, 2, 75, 0, 2, 1, 0, 128, 125])
        self.usb.BUILTIN_NONE = SimpleNamespace(
            desc_dev=bytes(18), desc_cfg=b"", itf_max=0, ep_max=0, str_max=1
        )
        self.usb.BUILTIN_DEFAULT = SimpleNamespace(
            desc_dev=bytes(18), desc_cfg=self.header + bytes(66), itf_max=2, ep_max=3, str_max=5
        )
        self.cdc = Mock()
        self.cdc.num_itfs.return_value = 2
        self.cdc.desc_cfg.side_effect = lambda desc, *_: desc.extend(b"CDC")
        modules = {
            "usb.device.cdc": SimpleNamespace(CDCInterface=Mock(return_value=self.cdc)),
            "usb.device.core": SimpleNamespace(Descriptor=Descriptor),
            "microharp.fast": SimpleNamespace(FastRequests=Mock()),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(machine, "USBDevice", Mock(return_value=self.usb), create=True),
        ):
            namespace = run_path(str(ROOT / "src" / "usb_cdc.py"), run_name="microharp.usb_cdc")
        self.transport = namespace["UsbCdcTransport"]

    def check_layout(self, driver, prefix, endpoint):
        self.assertIs(self.usb.builtin_driver, driver)
        self.assertEqual(self.cdc.desc_cfg.call_args.args[1:3], (driver.itf_max, endpoint))
        config = self.usb.config.call_args.args[1]
        self.assertEqual(struct.unpack_from("<HB", config, 2), (len(config), driver.itf_max + 2))
        self.assertEqual(config[:2], prefix[:2])
        self.assertEqual(config[5:], prefix[5:] + b"CDC")

    def test_harp_only_by_default(self):
        self.transport()
        self.check_layout(self.usb.BUILTIN_NONE, self.header, 1)

    def test_repl_opt_in(self):
        self.transport(repl=True)
        self.check_layout(self.usb.BUILTIN_DEFAULT, self.usb.BUILTIN_DEFAULT.desc_cfg, 3)
