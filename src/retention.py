#!/usr/bin/env python3
"""Bound historical XR run storage; never remove a live or mounted run."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import time

DEFAULT = {
    'roots': ['/var/opt/mix-vr-shell-controller/tracking/runs',
              '/var/opt/xr-hands-system-assets/tracking/runs',
              '/home/mix/.local/state/mix-vr-shell-controller',
              '/home/mix/.local/state/xr-shell-session'],
    'max_bytes': 512 * 1024**2, 'max_completed_runs': 8,
    'max_age_days': 7, 'min_free_bytes': 2 * 1024**3,
}

def protected_paths():
    paths = set()
    def keep(value):
        if value.startswith('/'):
            paths.add(str(Path(value.removesuffix(' (deleted)')).resolve()))
    try:
        state = json.loads(Path('/run/mix-vr-shell-controller/session.json').read_text())
        if not state.get('cleanup_complete'):
            for key in ('raw', 'directory', 'scene_lock'):
                keep(str(state.get(key, '')))
    except (OSError, ValueError): pass
    for proc in Path('/proc').glob('[0-9]*'):
        for p in [proc/'cwd', proc/'root', proc/'exe', *list((proc/'fd').glob('*'))]:
            try: keep(os.readlink(p))
            except OSError: pass
        try:
            for item in (proc/'environ').read_bytes().split(b'\0'):
                if item.startswith(b'A081_QVR_OUTPUT_DIR='):
                    keep(os.fsdecode(item.split(b'=', 1)[1]))
            args = (proc/'cmdline').read_bytes().split(b'\0')
            for index, arg in enumerate(args[:-1]):
                if arg in (b'--capture-dir', b'--log'): keep(os.fsdecode(args[index+1]))
        except OSError: pass
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        keep(line.split()[4].replace('\\040', ' '))
    return paths


def run(config, apply=False):
    roots = []
    for value in config['roots']:
        p = Path(value)
        if p.is_dir():
            p = p.resolve()
            if p not in roots: roots.append(p)
    protected = protected_paths()
    entries = []
    now = time.time()
    for root in roots:
        for p in root.iterdir():
            # Restrict cleanup to generated run names, not assets or calibration.
            if p.is_symlink() or not p.is_dir() or not p.name.startswith(
                    ('imu-live-', 'vr-shell-', 'run-', 'camera-rig-', 'version-', 'init-', 'health-')):
                continue
            prefix = str(p) + '/'
            active = any(x == str(p) or x.startswith(prefix) for x in protected)
            total = 0
            newest = p.stat().st_mtime
            for directory, dirs, files in os.walk(p, followlinks=False):
                for name in files:
                    try:
                        info = (Path(directory)/name).lstat()
                        total += info.st_blocks * 512
                        newest = max(newest, info.st_mtime)
                    except FileNotFoundError: pass
            # Protect the creation/startup interval before the producer opens its files.
            active = active or now - newest < 120
            entries.append(dict(path=str(p), bytes=total, mtime=newest, active=active))
    total = sum(e['bytes'] for e in entries)
    completed = sorted((e for e in entries if not e['active']), key=lambda e:e['mtime'])
    count = len(completed)
    selected = []
    for entry in completed:
        old = now-entry['mtime'] > config['max_age_days']*86400
        low = shutil.disk_usage(entry['path']).free < config['min_free_bytes']
        if not (old or low or count > config['max_completed_runs'] or total > config['max_bytes']): continue
        # Re-check ownership immediately before removal, including new sessions.
        if apply:
            prefix = entry['path']+'/'
            if any(x == entry['path'] or x.startswith(prefix) for x in protected_paths()): continue
            shutil.rmtree(entry['path'])
        total -= entry['bytes']; count -= 1; selected.append(entry)
    return {'applied': apply, 'removed_runs': selected, 'remaining_bytes': total,
            'active_runs': [e['path'] for e in entries if e['active']],
            'max_bytes': config['max_bytes'], 'budget_exceeded_by_protected_runs': total > config['max_bytes']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('/etc/xr/retention.json'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    config = dict(DEFAULT)
    if args.config.exists():
        info = args.config.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Retention configuration must be a root-owned regular file')
        config.update(json.loads(args.config.read_text()))
    if not (0 <= config['max_completed_runs'] <= 100 and 0 <= config['max_age_days'] <= 30
            and 0 < config['max_bytes'] <= 1024**3 and config['min_free_bytes'] >= 2*1024**3):
        raise ValueError('Retention limits exceed the supported storage budget')
    with open('/run/xr-retention.lock', 'w') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        result = run(config, args.apply)
        print(json.dumps(result))
        Path('/run/xr-retention-status.json').write_text(json.dumps(result, indent=2)+'\n')

if __name__ == '__main__': main()
