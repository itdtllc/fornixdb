"""What the installed package must carry. Against a wheel install (the Windows
gate) this checks the wheel itself; against a checkout, the source tree."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import unittest
from pathlib import Path

import fornixdb


class TestVendoredLicenses(unittest.TestCase):
    def test_every_vendored_package_ships_its_license(self):
        vendor = Path(fornixdb.__file__).parent / "adapters" / "_vendor"
        packages = [p.parent for p in vendor.glob("*/__init__.py")]
        self.assertTrue(packages)
        for p in packages:
            self.assertIn("Permission is hereby granted",
                          (p / "LICENSE").read_text(encoding="utf-8"), p.name)


if __name__ == "__main__":
    unittest.main()
