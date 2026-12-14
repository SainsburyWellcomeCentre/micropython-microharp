"""Run the host suite from the checkout. Pass -v or -k PATTERN to unittest."""

import sys
import unittest
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    unittest.main(
        module=None,
        argv=[sys.argv[0], "discover", "-s", str(root / "host"), "-t", str(root), *sys.argv[1:]],
    )
