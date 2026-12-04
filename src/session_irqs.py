# SPDX-License-Identifier: GPL-3.0-or-later
"""Place identified device interrupts for the lifetime of a native display seat."""
from pathlib import Path
import argparse
import errno
import json
import re

from cpu_capacity import cpu_groups


def pci_peripheral_irqs(devices):
    numbers = set()
    for dev in devices.glob("*"):
        # PCI mass storage, network and USB controllers can use driver-specific
        # MSI vector names (including ce0, mhi and DP_EXT_IRQ for ath11k).
        cls = int((dev / "class").read_text(), 16)
        if cls >> 16 in (1, 2) or cls >> 8 == 0x0c03:
            numbers.update(p.name for p in (dev / "msi_irqs").glob("[0-9]*"))
    return numbers


def realtime_spis(devices):
    """Resolve the physical GIC lines that dispatch MDSS and sensor DSP interrupts."""
    result = set()
    sensor_mailboxes = set()
    candidates = []
    for node in devices.glob("*/of_node"):
        compatible = node / "compatible"
        if not compatible.is_file():
            continue
        kinds = compatible.read_bytes().split(b"\0")
        if b"qcom,smp2p" in kinds and node.resolve().name == "smp2p-slpi":
            interrupts = node / "interrupts-extended"
            if interrupts.is_file():
                sensor_mailboxes.add(interrupts.read_bytes()[:4])
        elif b"qcom,ipcc" in kinds:
            phandle = node / "phandle"
            if phandle.is_file():
                candidates.append((node, phandle.read_bytes()))
        elif any(re.fullmatch(rb"qcom,(?:[a-z0-9-]+-)?mdss", k) for k in kinds):
            candidates.append((node, None))
    for node, phandle in candidates:
        if phandle is not None and phandle not in sensor_mailboxes:
            continue
        spec = node / "interrupts"
        if not spec.is_file():
            continue
        data = spec.read_bytes()
        # Each controller binds a single GIC SPI. Children either inherit
        # affinity or reject userspace writes, so steer their physical parent.
        if len(data) == 12 and int.from_bytes(data[:4], "big") == 0:
            result.add(32 + int.from_bytes(data[4:8], "big"))
    return result


def irq_group(actions, chip, hwirq, pci, realtime_spis):
    a = actions.lower()
    if ((chip.startswith("GIC") and hwirq in realtime_spis) or chip == "msm_mdss"
            or re.search(r"gpu-irq|kgsl|camss_msm|smp2p-slpi|\bimu\b|bmi(?:160|2[0-9]+)|icm[0-9_-]+", a)):
        return "realtime"
    if pci or re.search(r"\b(?:dwc[23]|xhci|ehci|ufshcd|mmc[0-9]+|sdhci|wlan|ath1[012]k)\b", a):
        return "apps"
    return None


def save(state, entries):
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries) + "\n")
    tmp.replace(state)


def identity(irq):
    return [(irq / key).read_text().strip() for key in ("actions", "chip_name", "hwirq")]


def restore(state, sys_irq, proc_irq):
    if not state.exists():
        return
    entries = json.loads(state.read_bytes())
    for number, (ident, old, applied) in list(entries.items()):
        path = proc_irq / number / "smp_affinity_list"
        if not path.exists() or identity(sys_irq / number) != ident:
            print(f"IRQ {number} removed or reassigned")
        elif path.read_text().strip() == applied:
            path.write_text(old)
            print(f"IRQ {number} restored to {old}")
        del entries[number]
        save(state, entries)
    state.unlink()


def apply(state, sys_irq, proc_irq, groups, pci, rt_spis):
    restore(state, sys_irq, proc_irq)
    entries = {}
    for irq in sorted(sys_irq.glob("[0-9]*"), key=lambda p: int(p.name)):
        try:
            actions, chip, hw = identity(irq)
            group = irq_group(actions, chip, int(hw) if hw.isdecimal() else None,
                              irq.name in pci, rt_spis)
            if not group:
                continue
            path = proc_irq / irq.name / "smp_affinity_list"
            if not path.is_file():
                print(f"IRQ {irq.name} {actions} lacks a writable affinity interface")
                continue
            old = path.read_text().strip()
            wanted = groups[group]
            if old == wanted:
                continue
            entries[irq.name] = ([actions, chip, hw], old, wanted)
            save(state, entries)
            path.write_text(wanted)
            effective = (path.parent / "effective_affinity_list").read_text().strip()
            print(f"IRQ {irq.name} {actions} {group} requested={wanted} effective={effective or 'unreported'}")
        except OSError as error:
            # Chained, managed or hot-removed IRQs can reject userspace routing.
            if error.errno not in (errno.EINVAL, errno.EIO, errno.EPERM, errno.ENOENT, errno.ENOSPC):
                raise
            print(f"IRQ {irq.name} affinity unavailable: {error.strerror}")


def cpulist(cpus):
    spans = []
    for cpu in cpus:
        if spans and spans[-1][1] + 1 == cpu:
            spans[-1][1] = cpu
        else:
            spans.append([cpu, cpu])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("apply", "restore"))
    p.add_argument("state", type=Path)
    args = p.parse_args()
    sys_irq, proc_irq = Path("/sys/kernel/irq"), Path("/proc/irq")
    if args.action == "restore":
        restore(args.state, sys_irq, proc_irq)
    else:
        big, little = cpu_groups(Path("/sys/devices/system/cpu"))
        apply(args.state, sys_irq, proc_irq, dict(realtime=cpulist(big), apps=cpulist(little)),
              pci_peripheral_irqs(Path("/sys/bus/pci/devices")),
              realtime_spis(Path("/sys/bus/platform/devices")))
