"""Discard vendor logs in RAM; optionally retain bounded diagnostic snapshots."""
import os
from pathlib import Path
import stat

LIMIT = 256 * 1024
MAX_STREAMS = 64


def drain(data):
    directory = Path(data.get('runtime_log_directory', '/nonexistent'))
    if directory.parent != Path('/run/xr-runtime-logs') or directory.name != data['trial']:
        return
    try:
        paths = list(directory.iterdir())
    except OSError:
        return
    output = Path(data['directory']) / 'vendor-logs'
    recording = data.get('diagnostic_recording', {}).get('XR_DIAGNOSTIC_LOGS') == '1'
    if recording:
        try:
            fs = os.statvfs(output.parent)
            recording = fs.f_bavail * fs.f_frsize >= 2 * 1024**3
            if recording: output.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            recording = False
    for index, path in enumerate(sorted(paths)):
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or not info.st_size:
                    continue
                if recording and index < MAX_STREAMS:
                    # A fixed numeric slot bounds file count even if vendor
                    # names change during a long session. Keep the name in data.
                    target = output / ('stream-%02d.log' % index)
                    first = target.with_suffix('.log.first')
                    previous = target.with_suffix('.log.previous')
                    try:
                        chunk = os.pread(fd, LIMIT, max(0, info.st_size - LIMIT))
                        if target.exists():
                            target.replace(first if not first.exists() else previous)
                        target.write_bytes(chunk)
                        target.with_suffix('.name').write_text(path.name[:255] + '\n')
                    except OSError:
                        recording = False
                # Writers keep the same descriptor. Even a non-append writer
                # with a stale offset cannot grow physical storage past tmpfs.
                os.ftruncate(fd, 0)
            finally:
                os.close(fd)
        except OSError:
            continue
