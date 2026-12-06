#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the real desktop child/socket lifecycle and exclusivity."""
import importlib.util
import json
import os
from pathlib import Path
import pwd
import sys
import socket
import subprocess
import time
import tempfile

spec = importlib.util.spec_from_file_location('desktop_session', Path(__file__).resolve().parents[1] / 'src/desktop_session.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

with tempfile.TemporaryDirectory(prefix='xr-session-test-') as tmp:
    root = Path(tmp)
    endpoint = root / 'native.sock'
    child = [sys.executable, '-c',
             'import socket,sys,signal,time; from pathlib import Path; '
             'p=Path(sys.argv[1]); s=socket.socket(socket.AF_UNIX); s.bind(str(p)); '
             'signal.signal(signal.SIGTERM,lambda *_: (s.close(),p.unlink(),sys.exit(0))); '
             'time.sleep(120)', str(endpoint)]
    profile = dict(format='xr-native-desktop.v1', user=pwd.getpwuid(os.geteuid()).pw_name,
                   runtime_directory=str(root), shared_units=[],
                   native=dict(environment=dict(XR_RUNTIME_JSON=str(root / 'runtime.json')), units=[],
                               children=[dict(argv=child, ready_socket=str(endpoint))]),
                   steamvr=dict(environment={}, units=[]))
    config = root / 'profile.json'
    config.write_text(json.dumps(profile))
    config.chmod(0o600)
    session = module.DesktopSession(module.read_profile(config), root)
    scan = root / 'scan.log'
    header = b'caps\n' + b'frame\n' * 10
    with scan.open('ab') as writer:
        writer.write(header + b'x' * (8 * 1024 * 1024))
        writer.flush()
        with scan.open('r+b') as active:
            session.scan_log = active
            session.bound_scan_log()
        writer.write(b'next frame\n')
    assert scan.read_bytes() == header + b'next frame\n'
    assert scan.with_suffix('.log.previous').read_bytes() == b'x' * 262144
    session.scan_log = None
    session.start_native()
    for cycle in range(5):
        previous = session.children[0]
        session.launch(['/usr/bin/true'])
        assert previous.poll() == 0 and not endpoint.exists()
        session.app.wait(timeout=5)
        session.poll()
        assert session.mode == 'native' and endpoint.is_socket()
        assert session.children[0].pid != previous.pid
    session.close()
    assert not endpoint.exists() and session.mode == 'stopped'
    # A component failing before publishing its socket must not be accepted.
    session.profile['native']['children'] = [dict(argv=['/usr/bin/false'], ready_socket=str(endpoint))]
    try:
        session.start_native()
    except RuntimeError as error:
        assert 'exited 1' in str(error)
    else:
        raise AssertionError('Failed native component was accepted')
    try:
        session.close()
    except RuntimeError as error:
        assert 'failed during exit: 1' in str(error)
    assert not session.children and not endpoint.exists()
print('desktop_session real child cycles=5 failed_start_rejected=yes')

with tempfile.TemporaryDirectory(prefix='xr-session-ipc-') as tmp:
    root = Path(tmp)
    config = root / 'profile.json'
    endpoint = root / 'native.sock'
    profile['runtime_directory'] = str(root)
    profile['native']['children'][0]['argv'][-1] = str(endpoint)
    profile['native']['children'][0]['ready_socket'] = str(endpoint)
    direct = root / 'direct.json'
    profile['workbench_modes'] = {'desktop': str(config), 'direct': str(direct), 'isolated': str(root/'forbidden')}
    direct_profile = {**profile, 'format':'xr-direct-desktop.v1'}
    direct.write_text(json.dumps(direct_profile))
    direct.chmod(0o600)
    config.write_text(json.dumps(profile))
    config.chmod(0o600)
    with (root / 'controller.log').open('w') as log:
        process = subprocess.Popen([sys.executable, str(Path(module.__file__)), '--profile', str(config)], stdout=log, stderr=log)
        try:
            control = root / 'control.sock'
            deadline = time.monotonic() + 10
            while not endpoint.is_socket():
                assert process.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.01)
            def request(value):
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
                    client.settimeout(5)
                    client.connect(str(control))
                    client.send(json.dumps(value).encode())
                    return json.loads(client.recv(65536))
            assert not request(dict(op='launch', argv=['relative-command']))['ok']
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
                client.connect(str(control))
            time.sleep(0.15)
            assert request(dict(op='status'))['mode'] == 'native'
            failure = request(dict(op='launch', argv=['/nonexistent-xr-application']))
            assert not failure['ok'] and 'desktop restored' in failure['error']
            assert request(dict(op='status'))['mode'] == 'native'
            # An OpenVR launcher can exit while a real child still owns graphics.
            launcher = [sys.executable, '-c',
                        'import os,time; child=os.fork(); '
                        'time.sleep(0 if child else 0.6)']
            response = request(dict(op='launch', argv=launcher))
            assert response['ok']
            time.sleep(0.2)
            assert request(dict(op='status'))['mode'] == 'steamvr'
            deadline = time.monotonic() + 10
            while request(dict(op='status'))['mode'] != 'native':
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            state = request(dict(op='status'))
            assert state['display_modes'] == ['desktop', 'direct']
            assert not request(dict(op='switch_display',mode='isolated'))['ok']
            for mode in ('direct','desktop'):
                changed = request(dict(op='switch_display',mode=mode))
                assert changed['ok'] and changed['display_mode'] == mode and endpoint.is_socket()
            direct_profile['native'] = {**direct_profile['native'], 'children':[dict(argv=['/usr/bin/false'],ready_socket=str(endpoint))]}
            direct.write_text(json.dumps(direct_profile))
            assert not request(dict(op='switch_display',mode='direct'))['ok']
            assert request(dict(op='status'))['display_mode'] == 'desktop' and endpoint.is_socket()
            for cycle in range(5):
                response = request(dict(op='launch', argv=['/usr/bin/true']))
                assert response['ok'] and response['mode'] == 'steamvr'
                deadline = time.monotonic() + 10
                while request(dict(op='status'))['mode'] != 'native':
                    assert process.poll() is None and time.monotonic() < deadline
                    time.sleep(0.01)
            process.terminate()
            assert process.wait(timeout=10) == 0
            assert not control.exists() and not endpoint.exists()
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
print('desktop_session real command IPC cycles=5 invalid_launch_rejected=yes')
