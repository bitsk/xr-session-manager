# SPDX-License-Identifier: GPL-3.0-or-later
"""Activate RAM-backed swap once per boot and retain resident realtime pages."""
from pathlib import Path
import subprocess


def start():
    swaps = Path("/proc/swaps")
    if not swaps.is_file():
        print("Compressed swap unavailable: kernel swap support is disabled")
        return
    active = [line.split()[0] for line in swaps.read_text().splitlines()[1:]]
    if not any(Path(path).name.startswith("zram") for path in active):
        if not Path("/sys/class/zram-control").exists():
            probe = subprocess.run(["modprobe", "zram"], check=False)
            if probe.returncode and not Path("/sys/class/zram-control").exists():
                print("Compressed swap unavailable: kernel has no usable zram driver")
                return
        # Avoid reconfiguring a preinitialized device or another service's swap.
        mem = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                       if line.startswith("MemTotal:"))) * 1024
        size = min(2 * 1024**3, mem // 4)
        dev = subprocess.check_output(["zramctl", "--find", "--algorithm", "lz4",
                                       "--size", str(size)], text=True).strip()
        try:
            subprocess.run(["mkswap", dev], check=True)
            subprocess.run(["swapon", "--priority", "100", dev], check=True)
        except BaseException:
            subprocess.run(["zramctl", "--reset", dev], check=True)
            raise
        print(f"Compressed swap active: {dev}, {size} bytes, lz4")
    else:
        print("Using active zram swap")
    Path("/proc/sys/vm/swappiness").write_text("30")
    Path("/proc/sys/vm/vfs_cache_pressure").write_text("75")


if __name__ == "__main__":
    start()
