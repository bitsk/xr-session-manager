# SPDX-License-Identifier: GPL-3.0-or-later
def cpu_groups(sys_cpu):
    cpus = {}
    for span in (sys_cpu / "online").read_text().strip().split(","):
        endpoints = [int(v) for v in span.split("-")]
        lo, hi = endpoints[0], endpoints[-1]
        if len(endpoints) > 2 or lo < 0 or hi < lo:
            raise ValueError("invalid online CPU range")
        for i in range(lo, hi + 1):
            cpus[i] = int((sys_cpu / f"cpu{i}/cpu_capacity").read_text())
    floor = min(cpus.values())
    if floor <= 0 or floor == max(cpus.values()):
        raise ValueError("distinct performance and efficiency cores required")
    return ([i for i in sorted(cpus) if cpus[i] > floor],
            [i for i in sorted(cpus) if cpus[i] == floor])
