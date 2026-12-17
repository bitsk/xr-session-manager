# SPDX-License-Identifier: GPL-3.0-or-later
"""Local task owner. The requesting view can go away without killing a turn."""
from collections import deque
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time


def dsh(task, prompt, channel):
    # DSH-specific frames and credentials stop at this adapter.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(180)
        peer.connect(str(Path(os.environ['XDG_RUNTIME_DIR']) / 'xr-cognitive/xr-agent-dsh.sock'))
        task.interrupt = lambda: peer.shutdown(socket.SHUT_RDWR)
        if task.cancelled.is_set():
            return
        peer.sendall(json.dumps(dict(prompt=prompt, **channel), ensure_ascii=False).encode() + b'\n')
        peer.shutdown(socket.SHUT_WR)
        with peer.makefile('rb') as source:
            while line := source.readline(131073):
                if len(line) > 131072 or not line.endswith(b'\n'):
                    raise ValueError('oversize event')
                event = json.loads(line)
                if not isinstance(event, dict) or event.get('ok') is False:
                    raise ValueError('DSH unavailable')
                kind = event.get('type')
                if event.get('phase') == 'step_start':
                    task.event('step_start')
                if kind in ('tool_call', 'tool_result'):
                    tool = str(event.get('tool', ''))
                    if not re.fullmatch(r'[a-z_]{1,80}', tool):
                        tool = ''
                    outcome = str(event.get('status', ''))
                    if not re.fullmatch(r'[a-z_]{1,32}', outcome):
                        outcome = ''
                    call = re.sub(r'[^a-zA-Z0-9_-]', '', str(event.get('callId', ''))[:64])
                    task.event(kind, tool=tool, call=call, status=outcome)
                if kind == 'final':
                    if event.get('reason') in ('error', 'cancelled', 'aborted'):
                        raise ValueError('turn failed')
                    return event.get('text') or ('指令已完成。' if event.get('reason') == 'stop' else None)


def isolated_cli(engine, args, unit):
    # A separate account home per engine. No DSH credential, session bus,
    # user home, clipboard, shell socket or XR hardware paths are inherited.
    binary = shutil.which({'codex': 'codex', 'antigravity': 'agy'}[engine], path='/usr/local/bin:/usr/bin')
    if not binary:
        raise ValueError('engine is not installed')
    state = 'xr-zhiwei/' + engine
    home = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / state
    return [
        'systemd-run',
        '--quiet',
        '--user',
        '--pipe',
        '--wait',
        '--collect',
        '--unit=' + unit,
        '--slice=xr-cognitive.slice',
        '-p',
        'RuntimeMaxSec=180',
        '-p',
        'ProtectHome=tmpfs',
        '-p',
        'ProtectSystem=strict',
        '-p',
        'PrivateTmp=yes',
        '-p',
        'PrivateDevices=yes',
        '-p',
        'NoNewPrivileges=yes',
        '-p',
        'StateDirectory=' + state,
        '-p',
        'StateDirectoryMode=0700',
        '-p',
        'UMask=0077',
        '-p',
        'WorkingDirectory=/tmp',
        '-p',
        'ProtectProc=invisible',
        '-p',
        'InaccessiblePaths=-/run/xr-device-io -/var/lib/xr/calibration -/mnt/vendor/persist',
        '/usr/bin/env',
        '-i',
        'PATH=/usr/local/bin:/usr/bin:/bin',
        'HOME=' + str(home),
        'LANG=C.UTF-8',
        binary,
        *args,
    ]


def ready(engine):
    codex = engine == 'codex'
    help_args = ['exec', '--help'] if codex else ['--help']
    flags = (
        ['--json', '--ephemeral', '--ignore-user-config', '--sandbox']
        if codex
        else ['--input-format', '--output-format']
    )
    try:
        report = subprocess.run(
            isolated_cli(engine, help_args, 'xr-cap-' + secrets.token_hex(8)),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        if not all(flag in report.stdout for flag in flags):
            return 'unsupported'
        probe = ['login', 'status'] if codex else ['login', '--status']
        login = subprocess.run(
            isolated_cli(engine, probe, 'xr-auth-' + secrets.token_hex(8)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=12,
        )
        return 'ready' if login.returncode == 0 else 'login_required'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'unavailable'


def auxiliary(task, prompt, _channel):
    codex = task.engine == 'codex'
    if ready(task.engine) != 'ready':
        raise ValueError('adviser unavailable')
    if task.cancelled.is_set():
        return
    if codex:
        args = [
            'exec',
            '--sandbox',
            'read-only',
            '--skip-git-repo-check',
            '--ephemeral',
            '--ignore-user-config',
            '--json',
            '-',
        ]
        data = prompt.encode()
    else:
        args = ['--input-format', 'stream-json', '--output-format', 'stream-json']
        data = (json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n').encode()
    unit = 'xr-adviser-' + task.id
    with subprocess.Popen(
        isolated_cli(task.engine, args, unit),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:

        def interrupt():
            subprocess.run(
                ['systemctl', '--user', '--no-block', 'stop', unit],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=True,
            )

        task.interrupt = interrupt
        if task.cancelled.is_set():
            interrupt()
            return
        proc.stdin.write(data)
        proc.stdin.close()
        text = None
        while line := proc.stdout.readline(131073):
            if len(line) > 131072:
                interrupt()
                raise ValueError('oversize response')
            event = json.loads(line)
            if codex and event.get('type') == 'item.completed' and event['item']['type'] == 'agent_message':
                text = event['item']['text']
            if not codex and event.get('event') == 'result':
                result = event['result']
                if result.get('status') == 'SUCCESS':
                    text = result.get('response')
        if proc.wait() == 0:
            return text


ENGINES = {'dsh': dsh, 'codex': auxiliary, 'antigravity': auxiliary}


def inventory(states):
    return [
        dict(
            id=engine,
            installed=bool(shutil.which(command, path='/usr/local/bin:/usr/bin')),
            spatial=engine == 'dsh',
            state=states.get(engine, 'unverified'),
        )
        for engine, command in [('dsh', 'dsh'), ('codex', 'codex'), ('antigravity', 'agy')]
    ]


class Task:
    def __init__(self, engine):
        self.id, self.engine = secrets.token_hex(12), engine
        self.status = 'running'
        self.events = deque(maxlen=32)
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.interrupt = None
        self.finished = None
        self.text = None

    def event(self, kind, **values):
        with self.lock:
            self.events.append(dict(type=kind, **values))

    def run(self, prompt, channel):
        status, answer = 'failed', None
        try:
            text = ENGINES[self.engine](self, prompt, channel)
            if isinstance(text, str) and text.strip():
                answer = text[:6000].encode('utf-8', errors='replace').decode()
                status = 'completed'
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            status = 'failed'
        finally:
            with self.lock:
                self.interrupt = None
                self.finished = time.monotonic()
                if self.cancelled.is_set():
                    self.status = 'cancelled'
                else:
                    self.status, self.text = status, answer

    def snapshot(self, detail):
        with self.lock:
            result = dict(id=self.id, host='local', engine=self.engine, status=self.status)
            if detail:
                result.update(events=list(self.events), text=self.text)
            return result


class LocalHost:
    def __init__(self):
        self.tasks = {}
        self.engines = {}

    def probe(self):
        def check(name):
            self.engines[name] = ready(name)

        for item in inventory(self.engines):
            if item['spatial'] or not item['installed'] or item['state'] == 'checking':
                continue
            self.engines[item['id']] = 'checking'
            threading.Thread(target=check, args=(item['id'],), daemon=True).start()

    def dispatch(self, value, channel):
        if not isinstance(value, dict):
            raise ValueError('expected task request')
        now = time.monotonic()
        for key, item in list(self.tasks.items()):
            if item.finished and now - item.finished > 600:
                del self.tasks[key]
        if value == {'op': 'list'}:
            return [task.snapshot(False) for task in self.tasks.values()]
        if value.get('op') == 'start' and set(value) <= {'op', 'prompt', 'engine', 'host'}:
            engine, prompt = value.get('engine', 'dsh'), value['prompt']
            if value.get('host', 'local') != 'local' or engine not in ENGINES:
                raise ValueError('unsupported execution target')
            if engine != 'dsh' and self.engines.get(engine) != 'ready':
                raise ValueError('check the auxiliary account first')
            if (
                not isinstance(prompt, str)
                or not prompt.strip()
                or len(prompt.encode()) > 6000
                or '\0' in prompt
            ):
                raise ValueError('invalid prompt')
            if sum(t.finished is None for t in self.tasks.values()) >= 4:
                raise ValueError('busy')
            if len(self.tasks) >= 8:
                del self.tasks[next(key for key, t in self.tasks.items() if t.finished)]
            if len(json.dumps(dict(prompt=prompt, **channel), ensure_ascii=False).encode()) > 8191:
                raise ValueError('encoded request too large')
            task = Task(engine)
            self.tasks[task.id] = task
            threading.Thread(
                target=task.run, args=(prompt, channel if engine == 'dsh' else {}), daemon=True
            ).start()
            return task.snapshot(True)
        if set(value) != {'op', 'id'} or value['op'] not in ('read', 'cancel'):
            raise ValueError('unsupported task operation')
        task = self.tasks[value['id']]
        if value['op'] == 'cancel' and task.finished is None:
            task.cancelled.set()
            interrupt = task.interrupt
            if interrupt:
                try:
                    interrupt()
                except OSError:
                    if task.finished is None:
                        raise
        return task.snapshot(True)
