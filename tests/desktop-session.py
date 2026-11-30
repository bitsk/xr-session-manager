#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the real desktop child/socket lifecycle and exclusivity."""
import importlib.util
import json
import os
from pathlib import Path
import pwd
import sys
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
                   runtime_directory=str(root),
                   native=dict(environment=dict(XR_RUNTIME_JSON=str(root / 'runtime.json')), units=[],
                               children=[dict(argv=child, ready_socket=str(endpoint))]),
                   steamvr=dict(environment={}, units=[]))
    config = root / 'profile.json'
    config.write_text(json.dumps(profile))
    config.chmod(0o600)
    session = module.DesktopSession(module.read_profile(config), root)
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
