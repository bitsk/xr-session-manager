#!/usr/bin/python3
"""Check provisioning with a missing swap driver and an already active device."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import compressed_swap


class MemoryProfile(unittest.TestCase):
    def test_missing_swap_and_repeat_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def mounted(name):
                return root / name.lstrip("/")
            with patch.object(compressed_swap, "Path", side_effect=mounted), \
                    patch.object(compressed_swap, "subprocess") as command:
                compressed_swap.start()
                self.assertEqual(command.mock_calls, [])
                (root / "proc/sys/vm").mkdir(parents=True)
                swaps = root / "proc/swaps"
                swaps.write_text("Filename Type Size Used Priority\n")
                (root / "proc/meminfo").write_text("MemTotal: 8388608 kB\n")
                (root / "sys/class/zram-control").mkdir(parents=True)
                command.check_output.return_value = "/dev/zram0\n"
                compressed_swap.start()
                command.check_output.assert_called_once_with([
                    "zramctl", "--find", "--algorithm", "lz4", "--size", str(2 * 1024**3)
                ], text=True)
                self.assertEqual(command.run.call_args_list, [
                    call(["mkswap", "/dev/zram0"], check=True),
                    call(["swapon", "--priority", "100", "/dev/zram0"], check=True),
                ])
                swaps.write_text("Filename Type Size Used Priority\n/dev/zram0 partition 123 0 100\n")
                command.reset_mock()
                compressed_swap.start()
                self.assertEqual(command.mock_calls, [])
                self.assertEqual((root / "proc/sys/vm/swappiness").read_text(), "30")
                self.assertEqual((root / "proc/sys/vm/vfs_cache_pressure").read_text(), "75")


if __name__ == "__main__":
    unittest.main()
