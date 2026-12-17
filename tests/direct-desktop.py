#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the direct profile boundary and graphics process-group handoff."""
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import sys
import tempfile
import time

src = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(src))
from desktop_session import direct_input_environment, read_profile


hand = dict(enabled=True, state_socket='/run/xr-hand-tracking/state.sock')
for child in ('xr-shell-direct', 'xr-system-ui', 'xr-window-server'):
    for tracking in ({}, dict(hand_tracking=dict(hand, runtime_input=False)), dict(hand_tracking=hand)):
        env = dict(XR_HAND_STATE_SOCKET='/run/inherited.sock')
        direct_input_environment(env, tracking, child)
        live = tracking == dict(hand_tracking=hand)
        assert env.get('XR_HAND_STATE_SOCKET') == (hand['state_socket'] if live and child == 'xr-shell-direct' else None)
        assert ('XR_SYSTEM_CONTROLS_COMMAND' in env) == (live and child == 'xr-system-ui')
        assert ('XR_INPUT_STATUS_FILE' in env) == (live and child != 'xr-window-server')


def request(path, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.send(json.dumps(message).encode())
        return json.loads(client.recv(65536))


def wait_ready(process, status_file, previous=None):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        assert process.poll() is None
        if status_file.exists():
            event = json.loads(status_file.read_text())
            if event['event'] == 'native_ready' and event['child_pids'] != previous:
                return event['child_pids']
        time.sleep(0.01)
    raise TimeoutError('Desktop did not start its graphics child')


with tempfile.TemporaryDirectory(prefix='xr-direct-profile-') as tmp:
    root = Path(tmp)
    profile_path = root / 'profile.json'
    endpoint = root / 'display.sock'
    child = [sys.executable, '-c',
             'import os,signal,socket,sys,time; from pathlib import Path; '
             'assert "XR_RUNTIME_JSON" not in os.environ; '
             'p=Path(sys.argv[1]); s=socket.socket(socket.AF_UNIX); s.bind(str(p)); '
             'signal.signal(signal.SIGTERM,lambda *_: (s.close(),p.unlink(),sys.exit(0))); '
             'time.sleep(60)', str(endpoint)]
    profile = dict(format='xr-direct-desktop.v1', user=pwd.getpwuid(os.geteuid()).pw_name,
                   runtime_directory=tmp, shared_units=[], native=dict(
                       environment={}, units=[], children=[dict(argv=child, ready_socket=str(endpoint))]),
                   steamvr=dict(environment={}, units=[]))
    for invalid, expected in [
        (dict(profile, format='xr-native-desktop.v1'), 'XR_RUNTIME_JSON'),
        (dict(profile, native=dict(profile['native'], children=[])), 'graphics children'),
        (dict(profile, format='xr-unknown-desktop.v1'), 'Unsupported desktop profile'),
        (dict(profile, native=dict(profile['native'], children=[dict(argv=[
            *child, '--qsp1-config', str(root / 'camera.json')])])), 'QSP1 config'),
    ]:
        profile_path.write_text(json.dumps(invalid))
        profile_path.chmod(0o600)
        try:
            read_profile(profile_path)
        except ValueError as error:
            assert expected in str(error), error
        else:
            raise AssertionError(f'Accepted profile with missing constraint: {expected}')

    profile_path.write_text(json.dumps(profile))
    env = dict(os.environ)
    env.pop('XR_RUNTIME_JSON', None)
    with subprocess.Popen([sys.executable, str(src / 'desktop_session.py'), '--profile', str(profile_path)],
                          env=env) as controller:
        try:
            control, status = root / 'control.sock', root / 'status.json'
            pids = wait_ready(controller, status)
            result = request(control, dict(op='launch', argv=['/usr/bin/true']))
            assert result['ok'] and result['mode'] == 'steamvr'
            restored = wait_ready(controller, status, previous=pids)
            assert all(not Path(f'/proc/{pid}').exists() for pid in pids)
            assert endpoint.is_socket()
        finally:
            controller.send_signal(signal.SIGTERM)
            controller.wait(timeout=10)
        assert controller.returncode == 0
    assert not endpoint.exists() and not control.exists()
    assert all(not Path(f'/proc/{pid}').exists() for pid in restored)
print('direct_desktop real_process_handoff=passed no_runtime_manifest=passed negative_profiles=4')
