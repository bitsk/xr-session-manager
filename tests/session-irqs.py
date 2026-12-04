#!/usr/bin/python3
"""Routing preserves shared lines, normalizes masks, and restores owned settings."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import session_irqs as irq


class Routing(unittest.TestCase):
    def test_pci_class_and_chained_display(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, cls in (("radio", "0x028000"), ("video", "0x030000")):
                p = root / name
                (p / "msi_irqs").mkdir(parents=True)
                (p / "class").write_text(cls)
                (p / "msi_irqs" / ("35" if name == "radio" else "55")).touch()
            self.assertEqual(irq.pci_peripheral_irqs(root), {"35"})
            node = root / "video/of_node"
            node.mkdir()
            (node / "compatible").write_bytes(b"qcom,sm8250-mdss\0")
            (node / "interrupts").write_bytes(b"\0"*7+b"\x30"+b"\0\0\0\x04")
            tree = root / "dt"
            hub = tree / "smp2p-slpi"
            hub.mkdir(parents=True)
            (hub / "compatible").write_bytes(b"qcom,smp2p\0")
            (hub / "interrupts-extended").write_bytes(b"\0\0\0\x13" + bytes(12))
            (root / "hub").mkdir()
            (root / "hub/of_node").symlink_to(hub)
            for n in (18, 19):
                box = root / f"mailbox{n}/of_node"
                box.mkdir(parents=True)
                (box / "compatible").write_bytes(b"qcom,ipcc\0")
                (box / "phandle").write_bytes(n.to_bytes(4, "big"))
                (box / "interrupts").write_bytes(bytes(4) + n.to_bytes(4, "big") + bytes(4))
            self.assertEqual(irq.realtime_spis(root), {80, 51})
            self.assertEqual(irq.irq_group("(null)", "GICv3", 80, False, {80}), "realtime")
            self.assertIsNone(irq.irq_group("random", "pmic_arb", 80, False, {80}))

    def test_restore_changing_irq_lifetimes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sysirq = root / "sys"
            proc = root / "proc"
            state = root / "state"
            for n, name in (("31", "gpu-irq"), ("33", "ufshcd"), ("35", "DP_EXT_IRQ"), ("38", "timer")):
                desc = sysirq / n
                desc.mkdir(parents=True)
                for k, val in (("actions",name), ("chip_name","GICv3"), ("hwirq","99")):
                    (desc/k).write_text(val)
                (proc/n).mkdir(parents=True)
                (proc/n/"smp_affinity_list").write_text("0-7")
                (proc/n/"effective_affinity_list").write_text("0")
            irq.apply(state, sysirq, proc, {"apps":"0-2,5", "realtime":"3-4,6-7"}, {"35"}, set())
            self.assertEqual((proc/"31/smp_affinity_list").read_text(), "3-4,6-7")
            self.assertEqual((proc/"35/smp_affinity_list").read_text(), "0-2,5")
            self.assertEqual((proc/"38/smp_affinity_list").read_text(), "0-7")
            (proc/"33/smp_affinity_list").write_text("5")
            (sysirq/"35/actions").write_text("other")
            irq.restore(state, sysirq, proc)
            self.assertEqual((proc/"31/smp_affinity_list").read_text(), "0-7")
            self.assertEqual((proc/"33/smp_affinity_list").read_text(), "5")
            self.assertEqual((proc/"35/smp_affinity_list").read_text(), "0-2,5")
            self.assertFalse(state.exists())
            self.assertEqual(irq.cpulist([0,1,2,5]), "0-2,5")


if __name__ == "__main__":
    unittest.main()
