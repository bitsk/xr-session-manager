#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run an installed OpenXR application through the existing session owner."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time

STOP = False


def request_stop(_number, _frame):
    global STOP
    STOP = True


def trusted(path):
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('Expected an installed root-owned file: ' + str(path))
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('application')
    parser.add_argument('--seconds', type=int, default=0)
    parser.add_argument('--supervise', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch('[a-z][a-z0-9-]{0,63}', args.application):
        parser.error('Use an installed application entry with administrator authentication')
    if args.seconds < 0:
        parser.error('--seconds must be nonnegative')
    definition = trusted('/usr/share/xr/applications/' + args.application + '.json')
    app = json.loads(definition.read_text())
    if app.get('schema') != 1 or not app.get('argv') or not Path(app['argv'][0]).is_absolute():
        raise ValueError('Invalid XR application definition')
    trusted(app['argv'][0])
    if not args.supervise:
        # A desktop launcher belongs to the scene it is about to stop. Move
        # supervision into its own transient unit before switching that scene.
        argv = ['systemd-run', '--unit=xr-app-' + args.application, '--collect',
                '--property=KillMode=mixed', '--property=TimeoutStopSec=360']
        if 'PKEXEC_UID' in os.environ:
            argv += ['--setenv=PKEXEC_UID=' + os.environ['PKEXEC_UID']]
        argv += ['/usr/bin/python3', str(Path(__file__).resolve()), args.application,
                 '--supervise', '--seconds', str(args.seconds)]
        return subprocess.run(argv, check=True).returncode
    lock = open('/run/lock/qiyu-xr-session-maintenance.lock', 'a+')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # The active service identifies its actual selected configuration.
    unit = 'qiyu-openkylin-xr.service'
    environment = subprocess.check_output(
        ['systemctl', 'show', unit, '--property=Environment', '--value'], text=True)
    import shlex
    values = dict(item.split('=', 1) for item in shlex.split(environment) if '=' in item)
    base = trusted(values['QIYU_VR_SESSION_PROFILE'])
    original = base.read_bytes()
    config = json.loads(original)
    if config['unit'] != unit:
        raise ValueError('Selected profile does not own the active unit')
    if 'PKEXEC_UID' in os.environ and int(os.environ['PKEXEC_UID']) != config['uid']:
        raise ValueError('Launch from the configured XR account')
    if Path('/etc/a081-rootfs-id').read_text().strip() != config['rootfs_id']:
        raise ValueError('Selected root differs from the active XR profile')
    state = Path(config['runtime_directory']) / 'session.json'
    active = lambda: subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0
    previous_active = active()
    directory = Path('/run/xr-app-session')
    directory.mkdir(mode=0o755, exist_ok=True)
    candidate = directory / 'profile.json'
    # Keep the producer, controller, display and native compatibility choices.
    scene = config['scene']
    scene.update(mode='command', argv=app['argv'], working_directory=config['home'],
                 wait_for_first_tracking_packet=True)
    scene_environment = scene.setdefault('environment', {})
    scene_environment['XR_APPLICATION_ID'] = args.application
    # Native applications use the profile's window-system-capable ICD. The
    # compositor keeps its separate KMS ICD; a shell-only scene may use that
    # headless renderer, which cannot create an application's X11 surface.
    application_icd = trusted(config['system_icd'])
    scene_environment['VK_DRIVER_FILES'] = str(application_icd)
    scene_environment['VK_ICD_FILENAMES'] = str(application_icd)
    candidate.write_text(json.dumps(config, indent=2) + '\n')
    candidate.chmod(0o644)
    result = {'application': args.application, 'base_profile': str(base),
              'previous_xr_active': previous_active, 'restored': False, 'errors': []}

    def action(profile, command):
        env = dict(os.environ, QIYU_VR_SESSION_PROFILE=str(profile))
        argv = ['/usr/bin/xr-session', command]
        if command == 'start':
            argv += ['--seconds', '0']
        return subprocess.run(argv, env=env, check=command != 'stop', timeout=300).returncode

    def clean():
        record = json.loads(state.read_text())
        return record.get('cleanup_complete') and record.get('cleanup_pass')

    attempted = False
    previous_clean = not previous_active
    try:
        if previous_active:
            result['previous_stop_exit'] = action(base, 'stop')
            if not clean():
                raise RuntimeError('Original scene did not finish cleanup')
            previous_clean = True
        attempted = True
        action(candidate, 'start')
        deadline = time.monotonic() + args.seconds if args.seconds else None
        while active() and not STOP and (deadline is None or time.monotonic() < deadline):
            time.sleep(.5)
    except Exception as error:
        result['errors'].append(str(error))
    finally:
        try:
            if attempted:
                result['application_stop_exit'] = action(candidate, 'stop')
                result['application_session'] = json.loads(state.read_text())
                if not clean():
                    raise RuntimeError('Application cleanup failed; maintenance desktop retained')
                scene_exit = result['application_session'].get('scene_stop', {}).get('exit')
                if scene_exit not in (None, 0):
                    result['errors'].append('Application scene exited with ' + str(scene_exit))
            if base.read_bytes() != original:
                raise RuntimeError('Profile changed during play; automatic restart skipped')
            if previous_active and previous_clean and not active() and (not attempted or clean()):
                action(base, 'start')
                result['restored'] = True
        except Exception as error:
            result['errors'].append(str(error))
        (directory / (args.application + '.json')).write_text(json.dumps(result, indent=2) + '\n')
    return 1 if result['errors'] else 0


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    raise SystemExit(main())
