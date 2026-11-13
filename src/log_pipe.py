"""Bound native stdout without becoming a child its exit reaper waits for."""
import os
from pathlib import Path
import subprocess


def open_log(path, env=None):
    read_fd, write_fd = os.pipe()
    try:
        # The short launcher forks the reader and exits. A native main process
        # such as Gamescope can then wait for its children without waiting for
        # a reader which cannot see EOF until that same main process exits.
        subprocess.run(['python3', str(Path(__file__).resolve().parent / 'bounded_run.py'),
                        '--log', str(path), '--stdin', '--detach'], stdin=read_fd,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=env, check=True)
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)
    return os.fdopen(write_fd, 'wb')
