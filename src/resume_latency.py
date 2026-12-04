# SPDX-License-Identifier: GPL-3.0-or-later
"""Manage per-CPU userspace resume-latency requests for the active KMS seat."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cpu_capacity import cpu_groups

LIMIT_US = 25
CPU_ROOT = Path('/sys/devices/system/cpu')


@contextmanager
def serialized(state):
    # The seat owner and ExecStopPost use the same root-owned runtime directory.
    fd = os.open(state.parent, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def request_path(root, cpu):
    return root / f'cpu{int(cpu)}' / 'power/pm_qos_resume_latency_us'


def previous_requests(root):
    try:
        realtime, _ = cpu_groups(root)
    except (FileNotFoundError, ValueError):
        return {}
    prior = {}
    for cpu in realtime:
        try:
            states = (root / f'cpu{cpu}' / 'cpuidle').glob('state[0-9]*')
            latencies = [int((p / 'latency').read_text()) for p in states
                         if (p / 'disable').read_text().strip() == '0']
            if not latencies or not min(latencies) <= LIMIT_US < max(latencies):
                continue
            value = request_path(root, cpu).read_text().strip()
        except FileNotFoundError:
            continue  # Offline CPU or a driver without per-CPU idle controls.
        # Per the kernel ABI, "n/a" requests zero delay and "0" releases the vote.
        if value != 'n/a' and (int(value) == 0 or int(value) > LIMIT_US):
            prior[str(cpu)] = value
    return prior


def release(state, root):
    if not state.exists():
        return
    failures = []
    for cpu, previous in json.loads(state.read_text()).items():
        node = request_path(root, cpu)
        try:
            if node.read_text().strip() == str(LIMIT_US):
                node.write_text(previous)
                print(f'CPU resume latency on CPU {cpu} restored to {previous}', flush=True)
        except FileNotFoundError:
            pass  # Unregistered devices no longer hold their original request.
        except OSError as error:
            failures.append(error)
    if failures:
        raise failures[0]  # Keep the receipt for a later ExecStopPost retry.
    state.unlink()


def restore(state, root=CPU_ROOT):
    if state.parent.exists():
        with serialized(state):
            release(state, root)


def apply(state, root=CPU_ROOT):
    with serialized(state):
        if state.exists():
            return  # The active seat already owns its request.
        prior = previous_requests(root)
        if not prior:
            return
        owned = {}
        try:
            for cpu, previous in prior.items():
                node = request_path(root, cpu)
                if node.read_text().strip() != previous:
                    continue
                # Journal only requests we are about to change. An interrupted
                # manager can then undo each sysfs write through ExecStopPost.
                owned[cpu] = previous
                with NamedTemporaryFile(mode='w', dir=state.parent, prefix='.resume-', delete=False) as tmp:
                    json.dump(owned, tmp)
                os.replace(tmp.name, state)
                node.write_text(str(LIMIT_US))
                if node.read_text().strip() != str(LIMIT_US):
                    raise OSError(f'CPU {cpu} did not accept the resume latency request')
                print(f'CPU resume latency on CPU {cpu} bounded to {LIMIT_US} us', flush=True)
        except BaseException:
            release(state, root)
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply', 'restore'))
    parser.add_argument('state', type=Path)
    args = parser.parse_args()
    (apply if args.action == 'apply' else restore)(args.state)
