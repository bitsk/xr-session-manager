# SPDX-License-Identifier: GPL-3.0-or-later
"""Activate bounded RAM-backed swap once per boot."""
import errno
import fcntl
import os
from pathlib import Path
import subprocess
import time

PRIORITY = 100
LABEL = "xr-zram-swap"


def active_zram(swaps):
    rows = [line.split() for line in swaps.read_text().splitlines()[1:]]
    return {Path(path).name: int(priority) for path, _, _, _, priority in rows
            if Path(path).name.startswith("zram")}


def geometry(block, size):
    return (int((block / "disksize").read_text()) == size
            and "[lz4]" in (block / "comp_algorithm").read_text().split())


def retry_busy(command):
    result = subprocess.run(command, capture_output=True, text=True,
                            env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        if "Device or resource busy" in result.stderr or "Resource temporarily unavailable" in result.stderr:
            raise BlockingIOError(errno.EBUSY, result.stderr.strip())
        raise RuntimeError(f"{command[0]} failed: {result.stderr.strip()}")


def owned_swap(dev):
    # Recover an interruption between mkswap and swapon without formatting an
    # initialized block device. Only our labelled swap signature is eligible.
    result = subprocess.run(["blkid", "-p", "-o", "export", str(dev)],
                            capture_output=True, text=True)
    tags = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return result.returncode == 0 and tags.get("TYPE") == "swap" and tags.get("LABEL") == LABEL


def provision(root, swaps, size):
    blocks = root / "sys/class/block"
    control = root / "sys/class/zram-control"
    deadline = time.monotonic() + 8
    selected = None
    fresh = False
    while True:
        active = active_zram(swaps)
        if active:
            name, priority = next(iter(active.items()))
            if len(active) != 1 or priority != PRIORITY or not geometry(blocks / name, size):
                raise RuntimeError("Existing zram swap does not match the XR size, LZ4 or priority")
            return name
        if selected is None:
            devices = sorted(p for p in blocks.glob("zram*") if p.name[4:].isdigit())
            if not devices:
                index = int((control / "hot_add").read_text())
                selected = blocks / f"zram{index}"
            else:
                # An initialized device may be awaiting swapon by another unit.
                # Never allocate another disk alongside it or overwrite its data.
                selected = next((p for p in devices if int((p / "disksize").read_text())), devices[0])
        dev = root / "dev" / selected.name
        reason = "waiting for the zram device"
        if dev.exists() and (selected / "disksize").exists():
            try:
                if any((selected / "holders").iterdir()):
                    raise BlockingIOError(errno.EBUSY, "zram is held by another device")
                if int((selected / "disksize").read_text()) == 0:
                    if "[lz4]" not in (selected / "comp_algorithm").read_text().split():
                        (selected / "comp_algorithm").write_text("lz4")
                    # sysfs initializes an empty disk atomically. Unlike zramctl
                    # --find --size, this never resets a device with open readers.
                    (selected / "disksize").write_text(str(size))
                    fresh = True
                if not geometry(selected, size):
                    raise BlockingIOError(errno.EBUSY, "zram already has different geometry")
                if fresh:
                    retry_busy(["mkswap", "--label", LABEL, str(dev)])
                    fresh = False
                if owned_swap(dev):
                    retry_busy(["swapon", "--priority", str(PRIORITY), str(dev)])
                    if not active_zram(swaps):
                        raise RuntimeError("swapon succeeded without an active zram swap")
                    continue
                reason = "initialized zram belongs to another user"
            except OSError as exc:
                if exc.errno not in (errno.EBUSY, errno.EAGAIN, errno.ENOENT):
                    raise
                reason = str(exc)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{selected.name}: {reason}")
        time.sleep(0.1)


def start(root=Path("/")):
    swaps = root / "proc/swaps"
    if not swaps.is_file():
        print("Compressed swap unavailable: kernel swap support is disabled")
        return
    with (root / "run/xr-compressed-swap.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        control = root / "sys/class/zram-control"
        if not control.exists():
            subprocess.run(["modprobe", "zram"], check=False)
            if not control.exists():
                print("Compressed swap unavailable: kernel has no usable zram driver")
                return
        meminfo = (root / "proc/meminfo").read_text().splitlines()
        mem = int(next(line.split()[1] for line in meminfo if line.startswith("MemTotal:"))) * 1024
        page = os.sysconf("SC_PAGE_SIZE")
        size = (min(2 * 1024**3, mem // 4) + page - 1) // page * page
        name = provision(root, swaps, size)
        (root / "proc/sys/vm/swappiness").write_text("30")
        (root / "proc/sys/vm/vfs_cache_pressure").write_text("75")
        print(f"Compressed swap active: /dev/{name}, {size} bytes, lz4, priority {PRIORITY}")


if __name__ == "__main__":
    start()
