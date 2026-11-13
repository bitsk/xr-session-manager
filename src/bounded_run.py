#!/usr/bin/env python3
"""Drain a child continuously; keep bounded text logs without risking disk exhaustion."""
import argparse
import json
import os
from pathlib import Path
import signal
import re
import stat
import subprocess
import sys
import time

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--log', type=Path, required=True)
p.add_argument('--limit-bytes', type=int, default=256 * 1024)
p.add_argument('--stdin', action='store_true', help='drain inherited stdin without wrapping a process')
p.add_argument('--detach', action='store_true', help='reparent a stdin sink before the caller execs a native child reaper')
p.add_argument('--pass-fd', type=int, action='append', default=[])
p.add_argument('command', nargs=argparse.REMAINDER)
a = p.parse_args()
if a.command and a.command[0] == '--': a.command.pop(0)
assert (bool(a.command) != a.stdin) and a.log.is_absolute() and 65536 <= a.limit_bytes <= 1048576
assert not a.detach or a.stdin
assert not a.log.exists() and not a.log.is_symlink()
first, previous = Path(str(a.log) + '.first'), Path(str(a.log) + '.previous')
assert not first.exists() and not previous.exists()
pass_fds = set(a.pass_fd)
if 'A081_QVR_CAMERA_STOP_FD' in os.environ:
    stop_fd = int(os.environ['A081_QVR_CAMERA_STOP_FD'])
    assert stop_fd >= 3 and stat.S_ISFIFO(os.fstat(stop_fd).st_mode)
    pass_fds.add(stop_fd)
for fd in pass_fds: assert fd >= 3 and os.fstat(fd)
if a.detach and os.fork():
    os._exit(0)
process = None if a.stdin else subprocess.Popen(a.command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, pass_fds=tuple(pass_fds))
stream = process.stdout if process else sys.stdin.buffer

def forward(number, _frame):
    if process is not None and process.poll() is None:
        try: process.send_signal(number)
        except ProcessLookupError: pass

signal.signal(signal.SIGTERM, forward)
signal.signal(signal.SIGINT, forward)
segments = total = size = discarded = journal_size = 0
output = None
storage_error = None
next_space_check = 0
recording = os.environ.get("XR_DIAGNOSTIC_LOGS") == "1"
operational_events = []
error_events = []
journal = Path(str(a.log) + '.iio-save')
try:
    while True:
        # A child can emit a huge line: bound both memory and each segment.
        line = stream.readline(65536)
        if not line: break
        total += len(line)
        if len(line) <= 8192 and (re.search(rb"(?:^| )rc=-?[1-9][0-9]*(?: |$)", line) or line.startswith((b"ERROR", b"FATAL", b"Traceback"))):
            error_events.append(line.decode("utf-8", errors="replace").strip())
            error_events = error_events[-8:]
        if line.startswith((b"A081_QVR_OPENVR_RESULT", b"stage=imu_input_summary ", b"stage=imu-live exit=")) and len(line) <= 8192:
            operational_events.append(line.decode("utf-8", errors="replace").strip())
            operational_events = operational_events[-8:]
        # IIO rollback is operational state, independent of optional log rotation.
        if line.startswith(b'stage=iio_save rc=0 ') and journal_size + len(line) <= 65536:
            try:
                with journal.open('ab', buffering=0) as saved: saved.write(line)
                journal_size += len(line)
            except OSError as error: storage_error = str(error)
        if recording:
            try:
                if time.monotonic() >= next_space_check:
                    fs = os.statvfs(a.log.parent)
                    next_space_check = time.monotonic() + 1
                    if fs.f_bavail * fs.f_frsize < 2 * 1024**3:
                        recording = False
                        storage_error = 'free space below 2 GiB; optional log recording stopped'
                if recording:
                    if output is None: output = a.log.open('xb', buffering=0)
                    if size and size + len(line) > a.limit_bytes:
                        output.close(); output = None
                        a.log.replace(first if segments == 0 else previous)
                        segments += 1
                        output = a.log.open('xb', buffering=0); size = 0
                    output.write(line); size += len(line)
            except OSError as error:
                recording = False; storage_error = str(error)
        if not recording:
            discarded += len(line)
            if output is not None:
                try: output.close()
                except OSError: pass
                output = None
finally:
    if output is not None: output.close()
    stream.close()
    code = process.wait() if process else 0
    retention = Path(str(a.log) + '.retention.json')
    temporary = Path(str(retention) + '.tmp')
    try:
        temporary.write_text(json.dumps({
            'exit': code, 'total_original_bytes': total, 'segment_limit_bytes': a.limit_bytes,
            'completed_segments': segments, 'current_segment_bytes': size,
            'discarded_bytes': discarded, 'storage_error': storage_error,
            'diagnostic_logs_enabled': os.environ.get('XR_DIAGNOSTIC_LOGS') == '1',
            'operational_events': operational_events, 'error_events': error_events,
            'retention': 'first + previous + current; optional writes stop below 2 GiB free',
            'ended_monotonic_ns': time.monotonic_ns()}, indent=2) + '\n')
        temporary.replace(retention)
    except OSError: pass
raise SystemExit(code if code >= 0 else 128 - code)
