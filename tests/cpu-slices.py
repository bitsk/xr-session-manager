#!/usr/bin/python3
"""Check the same capacity partition and unit generation used for deployment."""
from pathlib import Path
import runpy
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILE = runpy.run_path(ROOT / "bin/xr-slice-profile")


class SliceProfile(unittest.TestCase):
    def test_sparse_online_set_and_three_capacity_clusters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "online").write_text("0-2,4,7")
            for cpu, capacity in [(0, 284), (1, 284), (2, 284), (4, 871), (7, 1024)]:
                d = root / f"cpu{cpu}"
                d.mkdir()
                (d / "cpu_capacity").write_text(str(capacity))
            groups = PROFILE["cpu_groups"](root)
            self.assertEqual(groups, ([4, 7], [0, 1, 2]))
            out = root / "units"
            PROFILE["generate"](out, ["xr-tracking.service", "xr-display.service"],
                                ["/run/xr/private"], groups, ROOT / "integration/xr-slices")
            self.assertIn("AllowedCPUs=4 7", (out / "xr-realtime.slice.d/20-affinity.conf").read_text())
            self.assertIn("AllowedCPUs=0 1 2", (out / "xr-cognitive.slice.d/20-affinity.conf").read_text())
            self.assertIn("Slice=xr-realtime.slice", (out / "xr-display.service.d/20-xr-plane.conf").read_text())
            self.assertIn("InaccessiblePaths=/run/xr/private",
                          (out / "xr-cognitive@.service.d/20-private.conf").read_text())
            for worker in ("xr-agent-dsh@.service", "xr-agxrui-bridge@.service"):
                self.assertIn("InaccessiblePaths=/run/xr/private",
                              (out / (worker + ".d") / "20-private.conf").read_text())
            (root / "online").write_text("0-2")
            with self.assertRaisesRegex(ValueError, "distinct"):
                PROFILE["cpu_groups"](root)


if __name__ == "__main__":
    unittest.main()
