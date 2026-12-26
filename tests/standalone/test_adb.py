"""Tests for H01 ADB discovery, listing, and strict device binding."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.adb import (
    AdbDevice,
    AdbPathError,
    AmbiguousDeviceError,
    DeviceNotFoundError,
    DeviceStateError,
    list_devices,
    parse_devices_output,
    resolve_device,
)

SAMPLE_OUTPUT = """* daemon not running; starting now at tcp:5037
* daemon started successfully
List of devices attached
127.0.0.1:16384\tdevice product:MuMu model:SM_S9180 device:b0q transport_id:1
emulator-5556\toffline transport_id:2
phone-001\tunauthorized transport_id:3
"""


class AdbTests(unittest.TestCase):
    def test_parse_devices_output_handles_states_and_metadata(self) -> None:
        devs = parse_devices_output(SAMPLE_OUTPUT)
        self.assertEqual(len(devs), 3)
        self.assertEqual(devs[0].serial, "127.0.0.1:16384")
        self.assertTrue(devs[0].online)
        self.assertEqual(devs[0].model, "SM_S9180")
        self.assertEqual(devs[1].state, "offline")
        self.assertFalse(devs[1].online)
        self.assertEqual(devs[2].state, "unauthorized")

    def test_list_devices_never_calls_connect(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout_s: float):
            calls.append(cmd)
            return 0, SAMPLE_OUTPUT, ""

        devs = list_devices(Path("fake_adb.exe"), runner=fake_runner, check_exists=False)
        self.assertEqual(len(devs), 3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:], ["devices", "-l"])

    def test_zero_multi_same_model_offline_unauthorized_and_missing_path(self) -> None:
        adb = Path("fake_adb.exe")

        with self.assertRaises(DeviceNotFoundError):
            resolve_device([], adb_path=adb, check_exists=False)

        with self.assertRaises(AdbPathError):
            resolve_device([AdbDevice("A", "device")], adb_path=Path(r"Z:\no_such_dir\adb.exe"), check_exists=True)

        # Request A when only B is online -> MUST reject without falling back to B
        with self.assertRaises(DeviceNotFoundError):
            resolve_device([AdbDevice("B", "device", model="M1")], adb_path=adb, serial="A", check_exists=False)

        # Multi-device without explicit selector -> ambiguous
        with self.assertRaises(AmbiguousDeviceError):
            resolve_device(
                [AdbDevice("A", "device"), AdbDevice("B", "device")],
                adb_path=adb,
                check_exists=False,
            )

        # Duplicate model name -> ambiguous
        with self.assertRaises(AmbiguousDeviceError):
            resolve_device(
                [AdbDevice("A", "device", model="MuMu"), AdbDevice("B", "device", model="MuMu")],
                adb_path=adb,
                name="MuMu",
                check_exists=False,
            )

        # Offline / unauthorized matched by serial -> state error
        for state in ("offline", "unauthorized"):
            with self.assertRaises(DeviceStateError):
                resolve_device([AdbDevice("A", state)], adb_path=adb, serial="A", check_exists=False)

        # Single online device binds cleanly
        with tempfile.NamedTemporaryFile(suffix=".exe") as tf:
            bound = resolve_device([AdbDevice("ONLY", "device", model="Test")], adb_path=Path(tf.name), check_exists=True)
            self.assertEqual(bound.serial, "ONLY")
            self.assertTrue(bound.session_id)


    def test_discover_adb_paths_strips_quotes_strictly(self) -> None:
        from standalone.adapters.adb import discover_adb_paths

        with tempfile.TemporaryDirectory() as td:
            adb_file = Path(td) / "adb.exe"
            adb_file.write_bytes(b"stub")
            self.assertEqual(discover_adb_paths(f'"{adb_file}"'), [adb_file])
            self.assertEqual(discover_adb_paths(f"'{adb_file}'"), [adb_file])
            # Explicit non-existent path must return [] instead of silently falling back
            self.assertEqual(discover_adb_paths(f'"{adb_file}.missing"'), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
