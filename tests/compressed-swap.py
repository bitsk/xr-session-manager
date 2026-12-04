#!/usr/bin/python3
"""Exercise the read-open cold boot race and ownership of existing disks."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import compressed_swap as profile


class MemoryProfile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("run", "dev", "proc/sys/vm", "sys/class/zram-control",
                     "sys/class/block/zram7/holders"):
            (self.root / name).mkdir(parents=True)
        self.block = self.root / "sys/class/block/zram7"
        (self.block / "disksize").write_text("0")
        (self.block / "comp_algorithm").write_text("[lz4] zstd")
        (self.root / "dev/zram7").touch()
        (self.root / "proc/meminfo").write_text("MemTotal: 8388608 kB\n")
        self.swaps = self.root / "proc/swaps"
        self.swaps.write_text("Filename Type Size Used Priority\n")
        self.formatted = False
        self.busy = False
        self.calls = []
        self.command = patch.object(profile.subprocess, "run", side_effect=self.run_command)
        self.command.start()
        self.addCleanup(self.command.stop)

    def run_command(self, cmd, **kwargs):
        self.calls.append(cmd[0])
        if cmd[0] == "mkswap":
            self.assertEqual(cmd[1:3], ["--label", profile.LABEL])
            self.assertFalse(self.formatted)
            self.formatted = True
        elif cmd[0] == "blkid":
            out = f"TYPE=swap\nLABEL={profile.LABEL}\n" if self.formatted else "TYPE=ext4\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        elif cmd[0] == "swapon":
            if self.busy:
                self.busy = False
                return subprocess.CompletedProcess(cmd, 1, "", "Device or resource busy")
            self.swaps.write_text(self.swaps.read_text() + "/dev/zram7 partition 2097148 0 100\n")
        else:
            self.fail(f"Unexpected command {cmd}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_read_open_and_busy_swapon(self):
        self.busy = True
        # zramctl resets the device even on --find --size, failing when udev
        # has it open. An ordinary reader can coexist with the sysfs size write.
        with (self.root / "dev/zram7").open("rb"), patch.object(profile.time, "sleep"):
            profile.start(self.root)
        self.assertEqual(self.calls.count("mkswap"), 1)
        self.assertEqual(self.calls.count("swapon"), 2)
        self.calls.clear()
        profile.start(self.root)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.root / "proc/sys/vm/swappiness").read_text(), "30")

    def test_retry_own_formatted_disk(self):
        (self.block / "disksize").write_text(str(2 * 1024**3))
        self.formatted = True
        profile.start(self.root)
        self.assertEqual(self.calls, ["blkid", "swapon"])

    def test_never_format_foreign_initialized_disk(self):
        (self.block / "disksize").write_text(str(2 * 1024**3))
        (self.root / "sys/class/block/zram8").mkdir()
        (self.root / "sys/class/block/zram8/disksize").write_text("0")
        with patch.object(profile.time, "monotonic", side_effect=[0, 10]):
            with self.assertRaisesRegex(RuntimeError, "belongs to another"):
                profile.start(self.root)
        self.assertEqual(self.calls, ["blkid"])

    def test_wrong_active_priority_is_not_adopted(self):
        self.swaps.write_text(self.swaps.read_text() + "/dev/zram7 partition 2097148 0 -1\n")
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            profile.start(self.root)
        self.assertEqual(self.calls, [])

    def test_busy_holder_is_preserved(self):
        (self.block / "holders/dm-0").touch()
        with patch.object(profile.time, "monotonic", side_effect=[0, 10]):
            with self.assertRaisesRegex(RuntimeError, "held by another device"):
                profile.start(self.root)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.block / "disksize").read_text(), "0")

    def test_kernel_without_swap_is_optional(self):
        self.swaps.unlink()
        profile.start(self.root)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
