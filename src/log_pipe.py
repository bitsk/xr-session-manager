"""Bound a native process stdout without changing its PID/lifecycle identity."""
from pathlib import Path
import subprocess

_sinks = []
def open_log(path, env=None):
    sink = subprocess.Popen(['python3', str(Path(__file__).resolve().parent / 'bounded_run.py'),
                             '--log', str(path), '--stdin'], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    _sinks.append(sink)
    return sink.stdin
