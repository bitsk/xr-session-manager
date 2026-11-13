"""Bound a native process stdout without changing its PID/lifecycle identity."""
from pathlib import Path
import subprocess

_sinks = []
def open_log(path):
    sink = subprocess.Popen(['python3', str(Path(__file__).resolve().parent / 'bounded_run.py'),
                             '--log', str(path), '--stdin'], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _sinks.append(sink)
    return sink.stdin
