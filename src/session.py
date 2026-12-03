#!/usr/bin/env python3
"""Continuous native VR UI. Root owns lifecycle; graphics use the configured user."""
from common import diagnostic_recording, apply_controller_pose_environment
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import fcntl
import importlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
import uuid
import re
import shutil
from vendor_logs import drain as drain_vendor_logs
import pwd
from device_profile import require_device
from controller_session import read_plan
from desktop_owner import pause_ukui_manager, stop_desktop, restore_desktop
from sensor_consumers import pause as pause_sensor_consumers, restore as restore_sensor_consumers
from common import PROGRAMS
from common import (CURRENT, DESKTOP, PREFIX, UNIT, VIEWER, TRACKING_UNIT, current, environment, SYSTEM_ICD, selected_driver,
                    selected_gamescope, PROFILE, USER, UID, GID, SESSION_HOME, ROOTFS, STEAMVR,
                    UTILITIES, KMS_ICD, SCENE, RUNTIME_LIBRARY_PATH)

UNIT_PATH = Path('/run/systemd/system') / UNIT
HEADER = '# Managed by isolated mix-vr-shell\n'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def active(unit):
    return bool(unit) and subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0


def save(data):
    CURRENT.parent.mkdir(mode=0o755, exist_ok=True)
    temporary = CURRENT.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n')
    temporary.chmod(0o644)
    temporary.replace(CURRENT)


def cleanup(trial):
    data = current()
    if data['trial'] != trial or data.get('cleanup_complete'):
        return
    errors = []
    runtime_errors = []
    validation_errors = []
    skipped = []
    # Normal shutdown stopped the viewer before requesting native VR exit.
    # ExecStop is skipped when startup itself failed; preserve that distinction.
    if not data.get('shutdown_requested'):
        data['viewer_restore'] = active(VIEWER) or data.get('viewer_restore', False) or data['viewer_before']
        save(data)
        result = subprocess.run(['systemctl', 'stop', VIEWER]) if VIEWER else subprocess.CompletedProcess([], 0)
        data['startup_failure_viewer_stop_ns'] = time.monotonic_ns()
        if result.returncode:
            errors.append('viewer_stop_after_startup_failure')
    tracking_result = Path(data['tracking_result'])
    tracking_marker = Path(data['raw']) / 'supervisor-started.json'
    tracking_started = (tracking_marker.exists() or tracking_result.exists() or
        ('tracking_start_requested' not in data and (Path(data['raw']) / 'supervisor.log').exists()))
    tracking_requested = data.get('tracking_start_requested', tracking_started)
    if tracking_requested or tracking_started or active(TRACKING_UNIT):
        if subprocess.run(['systemctl', 'stop', TRACKING_UNIT]).returncode:
            errors.append('tracking_stop')
    else:
        skipped.append('tracking_not_started')
    # Stopping a requested Type=simple unit waits for its real supervisor to
    # finish. Read its marker/result afterward, including partial startup.
    tracking_started = tracking_started or tracking_marker.exists() or tracking_result.exists()
    if tracking_result.exists():
        data['tracking_result_data'] = json.loads(tracking_result.read_text())
        if not data['tracking_result_data'].get('pass'):
            runtime_errors.append('tracking_capture')
        errors.extend('tracking_' + str(error) for error in data['tracking_result_data'].get('cleanup_errors', []))
        data['tracking_status'] = 'completed' if data['tracking_result_data'].get('pass') else 'failed'
    elif tracking_started:
        errors.append('tracking_result_missing')
        data['tracking_status'] = 'result_missing'
    else:
        data['tracking_status'] = 'not_started'
        if 'tracking_not_started' not in skipped:
            skipped.append('tracking_not_started')
    scene_result = Path(data['directory']) / 'scene-stop.json'
    if SCENE['mode'] == 'command' and scene_result.exists():
        data['scene_stop'] = json.loads(scene_result.read_text())
        if data['scene_stop'].get('status') == 'not_started':
            data['native_scene_status'] = 'not_started'
            skipped.append('native_scene_not_started')
        elif data['scene_stop'].get('exit') != 0:
            runtime_errors.append('native_scene_exit')
    elif SCENE['mode'] == 'command' and (Path(data['directory']) / 'scene-started.json').exists():
        runtime_errors.append('native_scene_result_missing')
    try:
        snapshot = runpy.run_path(str(UTILITIES / 'cleanup'))['snapshot']
        data['first_exit'] = str(snapshot(trial, 'first-exit'))
    except Exception as error:
        errors.append('first_exit: ' + str(error))
    probe_log = Path(data['directory']) / 'logs/pose-watch-stdout.log'
    retention = Path(str(probe_log) + '.retention.json')
    pose_watch_started = ((Path(data['directory']) / 'pose-watch-started.json').exists() or
                          probe_log.exists() or retention.exists())
    probe_events = json.loads(retention.read_text()).get('operational_events', []) if retention.exists() else []
    if probe_log.exists(): probe_events += probe_log.read_text().splitlines()
    data['pose_watch_result'] = [line for line in probe_events if line.startswith('A081_QVR_OPENVR_RESULT')]
    if pose_watch_started and (not data['pose_watch_result'] or not data['pose_watch_result'][-1].endswith('pass=1')):
        validation_errors.append('pose_watch')
    data['pose_watch_retention'] = json.loads(retention.read_text()) if retention.exists() else None
    # Native observer exit8 is its explicit acceptance-gate failure. A
    # completed pass=0 report with drained logs is not a cleanup failure.
    observer_exit = (data['pose_watch_retention'] or {}).get('exit')
    observer_validation_only = (observer_exit == 8 and bool(data['pose_watch_result']) and
                                data['pose_watch_result'][-1].endswith('pass=0'))
    if pose_watch_started and observer_exit != 0 and not observer_validation_only:
        errors.append('pose_watch_log_drain')
    data['pose_watch_status'] = ('failed' if 'pose_watch' in validation_errors else 'passed') if pose_watch_started else 'not_started'
    if not pose_watch_started:
        skipped.append('pose_watch_not_started')
    errors.extend(restore_sensor_consumers(data, save))
    # This candidate always returns to the proven maintenance desktop. Keep
    # shutdown/reboot free of a new display startup.
    shutting_down = subprocess.run(['systemctl', 'is-system-running'], capture_output=True,
                                    text=True).stdout.strip() == 'stopping'
    if not shutting_down:
        try:
            data.update(restore_desktop(data.get('restore_ukui_manager', False)))
        except Exception as error:
            errors.append('desktop_restore: ' + repr(error))
        if VIEWER and (data.get('viewer_restore', False) or data['viewer_before']) and subprocess.run(
                ['systemctl', 'start', VIEWER]).returncode:
            errors.append('viewer_restore')
    runtime_logs = Path(data.get('runtime_log_directory', '/nonexistent'))
    if runtime_logs.parent == Path('/run/xr-runtime-logs') and runtime_logs.name == trial:
        try:
            drain_vendor_logs(data)
            shutil.rmtree(runtime_logs)
        except FileNotFoundError:
            pass
        except OSError as error:
            errors.append('runtime_log_cleanup: ' + str(error))
    data.update(cleanup_complete=True, cleanup_errors=errors, cleanup_pass=not errors,
                cleanup_skipped=skipped,
                runtime_errors=runtime_errors, runtime_pass=(not runtime_errors if tracking_started else None),
                validation_errors=validation_errors,
                validation_pass=(not validation_errors and not runtime_errors if pose_watch_started else None))
    save(data)
    print(json.dumps(data), flush=True)
    if errors:
        raise RuntimeError('Cleanup needs inspection; preserve first-exit evidence')
    if runtime_errors:
        raise RuntimeError('Tracking runtime failed; cleanup result recorded separately')


def shutdown():
    data = current()
    # Boot can start the viewer after viewer_before was sampled. Preserve its
    # actual running state before stopping capture for the first-exit snapshot.
    data['viewer_restore'] = active(VIEWER) or data.get('viewer_restore', False) or data['viewer_before']
    save(data)
    if VIEWER:
        run('systemctl', 'stop', VIEWER)
    data['viewer_stopped_before_vr_shutdown_ns'] = time.monotonic_ns()
    data['shutdown_requested'] = True
    state = Path(data['directory'])
    scene_result = state / 'scene-stop.json'
    # New sessions serialize the scene's Popen+marker with this stop request.
    # Older sessions retain their children.json evidence without a new lock.
    scene_context = Path(data['scene_lock']).open('rb') if data.get('scene_lock') else nullcontext()
    tracking_stopped = False
    with scene_context as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        children = json.loads((state / 'children.json').read_text()) if (state / 'children.json').exists() else {}
        data['scene_started'] = (state / 'scene-started.json').exists() or 'scene' in children
        if SCENE['mode'] == 'command' and data['scene_started']:
            # Keep graphics resources alive while the capture owner lowers the
            # gate, drains workers and releases DSP buffers. Destroying the
            # scene first overlapped GPU teardown with live camera dequeue.
            # The scene lock also excludes a late scene launch during this stop.
            data['tracking_stop_requested_ns'] = time.monotonic_ns()
            save(data)
            result = subprocess.run(['systemctl', 'stop', TRACKING_UNIT], timeout=105)
            data['tracking_stop_exit'] = result.returncode
            data['tracking_stop_completed_ns'] = time.monotonic_ns()
            save(data)
            if active(TRACKING_UNIT):
                raise RuntimeError('Tracking still active; preserve scene resources')
            # A failed capture still has to finish graphics cleanup. cleanup()
            # reads the producer result and retains its runtime failure.
            tracking_stopped = True
        data['native_stop_requested_ns'] = time.monotonic_ns()
        (state / 'native-stop-requested').write_text(str(data['native_stop_requested_ns']) + '\n')
        if SCENE['mode'] == 'command' and not data['scene_started']:
            data['scene_stop'] = {'status': 'not_started', 'terminated_before_runtime': True,
                                 'completed_monotonic_ns': time.monotonic_ns()}
            scene_result.write_text(json.dumps(data['scene_stop']) + '\n')
    save(data)
    if SCENE['mode'] == 'command' and data['scene_started']:
        deadline = time.monotonic() + 55
        while not scene_result.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        if not scene_result.exists():
            raise RuntimeError('Native scene did not finish before runtime stop')
        data['scene_stop'] = json.loads(scene_result.read_text())
        save(data)
    # End the real producer, close the relay, then observe SteamVR invalidation
    # before native graphics shutdown. No IIO orientation/position fallback.
    if not tracking_stopped:
        run('systemctl', 'stop', TRACKING_UNIT, timeout=105)
    probe_log = Path(data['directory']) / 'logs/pose-watch-stdout.log'
    retention = Path(str(probe_log) + '.retention.json')
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        status = json.loads(retention.read_text()) if retention.exists() else {}
        if status.get('exit') in (0, 8) and any(line.startswith('A081_QVR_OPENVR_RESULT') for line in status.get('operational_events', [])):
            break
        time.sleep(0.1)
    run('runuser', '-u', USER, '--', 'python3', str(PROGRAMS / 'launch.py'), 'shutdown')


def write_tracking_unit(seconds):
    tracking_unit_path = Path('/run/systemd/system') / TRACKING_UNIT
    if tracking_unit_path.exists() and not tracking_unit_path.read_text().startswith(HEADER):
        raise RuntimeError('Unrelated tracking unit already exists')
    tracking_unit_path.write_text(HEADER + f'''[Unit]
Description=Real MIX QVR camera IMU producer and restricted relay

[Service]
Type=simple
Slice=xr-realtime.slice
LimitRTPRIO=95
LimitMEMLOCK=infinity
AmbientCapabilities=CAP_SYS_NICE
WorkingDirectory={PREFIX}
Environment=QIYU_VR_SESSION_PROFILE={PROFILE.get('_path', '')}
EnvironmentFile=-/etc/xr/recording.env
ExecStart=/usr/bin/python3 {PROGRAMS}/tracking-supervisor.py
KillMode=mixed
TimeoutStopSec=95
RuntimeMaxSec={seconds + 130 if seconds else 'infinity'}
Restart=no
StandardOutput=journal
StandardError=journal
LogRateLimitIntervalSec=30s
LogRateLimitBurst=200
''')


def prepare_steamvr_state(data, driver, directory, runtime_logs):
    settings = json.loads(Path(PROFILE.get('steamvr_settings', '/opt/mix-steamvr/settings.json')).read_text())
    settings['steamvr'].update(startMonitorFromAppLaunch=False, startCompositorFromAppLaunch=True,
                               startDashboardFromAppLaunch=SCENE['mode'] == 'steam',
                               startOverlayAppsFromDashboard=SCENE['mode'] == 'steam')
    if SCENE['mode'] != 'steam':
        settings['steamvr']['enableHomeApp'] = False
    settings['dashboard'] = {key: SCENE['mode'] == 'steam' for key in
        ('enableDashboard', 'allowSteamOverlays', 'allowVRGamepadUI', 'allowVRGamepadUIViaGamescope', 'expectSteam')}
    if PROFILE.get('tracking_recovery_display_guard'):
        # Keep truthful RotationOnly tracking flags; the supervised observer
        # explicitly protects with black when orientation is unavailable.
        settings['steamvr']['forceFadeOnBadTracking'] = False
        settings['steamvr']['doNotFadeToGrid'] = False
    settings.setdefault('power', {}).update(turnOffScreensTimeout=1800.0, pauseCompositorOnStandby=False)
    (directory / 'config/steamvr.vrsettings').write_text(json.dumps(settings, indent=2) + '\n')
    if ROOTFS == 'a081-openkylin-3.0-arm64' and settings['steamvr'].get('forcedDriver', 'monado') == 'monado':
        # The MIX driver publishes universe 2 in gravity-aligned raw space.
        # Seed both origins so SteamVR can publish the seated transform used by
        # OpenXR LOCAL and LOCAL_FLOOR. Identity keeps the existing standing
        # origin. The room's floor height and play area require calibration.
        origin = {'translation': [0, 0, 0], 'yaw': 0}
        chaperone = {
            'jsonid': 'chaperone_info',
            'version': 5,
            'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'universes': [{'universeID': '2', 'seated': origin, 'standing': origin}],
        }
        (directory / 'config/chaperone_info.vrchap').write_text(json.dumps(chaperone, indent=2) + '\n')
    paths = {'version': 1, 'jsonid': 'vrpathreg', 'runtime': [str(STEAMVR)],
             'config': [str(directory / 'config')], 'log': [str(runtime_logs)],
             'external_drivers': [driver['directory']]}
    (directory / 'openvrpaths.vrpath').write_text(json.dumps(paths, indent=2) + '\n')


def prepare_steamvr_graphics(data, unit):
    cards = {p.name.split('-')[0] for p in Path('/sys/class/drm').glob('card[0-9]*-*')
             if (p / 'status').exists() and (p / 'status').read_text().strip() == 'connected'}
    if len(cards) != 1:
        raise RuntimeError('Expected exactly one connected panel KMS card')
    data['kms_device'] = '/dev/dri/' + cards.pop()
    directory = CURRENT.parent / (data['trial'] + '-steam-' + uuid.uuid4().hex[:8])
    directory.mkdir(mode=0o700)
    os.chown(directory, UID, GID)
    data['directory'] = str(directory)
    data['graphics_runs'].append(str(directory))
    logs = directory / 'logs'
    data['runtime_log_directory'] = str(logs)
    for name in ('config', 'logs'):
        (directory / name).mkdir(mode=0o700)
    prepare_steamvr_state(data, selected_driver(), directory, logs)
    for path in directory.rglob('*'):
        os.chown(path, UID, GID)
    save(data)
    target = Path('/run/systemd/system') / unit
    if target.exists() and not target.read_text().startswith(HEADER):
        raise RuntimeError('Unrelated graphics unit already exists')
    target.write_text(HEADER + f"""[Unit]
Description=SteamVR graphics owned by the native desktop arbiter
After=systemd-logind.service
Requires=systemd-logind.service
Conflicts=getty@tty7.service
[Service]
Type=simple
User={USER}
Group={GID}
PAMName=login
WorkingDirectory={SESSION_HOME}
Environment=QIYU_VR_SESSION_PROFILE={PROFILE['_path']}
Environment=XDG_SESSION_TYPE=wayland
Environment=XDG_SESSION_CLASS=user
Environment=XDG_SEAT=seat0
Environment=XDG_VTNR=7
ExecStartPre=+/usr/bin/chvt 7
ExecStart=/usr/bin/python3 {PROGRAMS}/launch.py start
ExecStop=+/usr/bin/python3 {PROGRAMS}/session.py graphics-stop
StandardInput=tty
TTYPath=/dev/tty7
TTYReset=no
TTYVHangup=no
TTYVTDisallocate=no
AmbientCapabilities=CAP_SYS_NICE
LimitRTPRIO=95
KillMode=mixed
TimeoutStopSec=150
Restart=no
InaccessiblePaths={STEAMVR}/drivers/cv/bin/linuxarm64/libArcturusPerception.so
""")
    run('systemctl', 'daemon-reload')


def controller_tracking_fields(profile, plan_path, seconds, pose_socket=None):
    transport = profile.get('controller_transport', {'type': 'nordic-spi'})
    fields = {'controller_transport': transport,
              'controller_reset': (profile.get('device', {}).get('camera_rig', {}).get(
                  'nordic_device', '/sys/bus/spi/devices/spi3.0') + '/reset_asserted'
                  if transport['type'] == 'nordic-spi' else None)}
    if not plan_path:
        if pose_socket:
            raise ValueError('Controller socket requires the owned SDK lifecycle plan')
        return fields
    plan = read_plan(plan_path, seconds)
    if plan.get('transport', {'type': 'nordic-spi'}) != transport:
        raise ValueError('Controller plan transport disagrees with the device profile')
    prefix = 'xr-vr700' if profile.get('device', {}).get('id') == 'vr700' else 'a081'
    if pose_socket is None:
        pose_socket = f'/run/{prefix}-controller-pose-{uuid.uuid4().hex[:8]}/tracking.sock'
    elif not re.fullmatch(r'/run/(?:a081|xr-vr700)-controller-pose-[A-Za-z0-9_-]+/tracking.sock', pose_socket):
        raise ValueError('Unexpected controller pose socket')
    if os.path.lexists(Path(pose_socket).parent):
        raise ValueError('Controller pose endpoint already has an owner: ' + pose_socket)
    fields.update(controller_plan=str(plan_path), controller_plan_data=plan, controller_pose_socket=pose_socket)
    return fields


def prepare_native_tracking(gain):
    """Prepare one shared tracker using the selected hardware profile."""
    if active(TRACKING_UNIT):
        raise RuntimeError('A tracking owner already exists')
    controllers = controller_tracking_fields(PROFILE, PROFILE.get('controller_plan'), 0)
    trial = 'vr-shell-' + uuid.uuid4().hex
    CURRENT.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    raw = CURRENT.parent / (trial + '-tracking')
    raw.mkdir(mode=0o700)
    directory = CURRENT.parent / (trial + '-graphics')
    directory.mkdir(mode=0o700)
    os.chown(directory, UID, GID)
    endpoint = CURRENT.parent / 'head-pose' / 'tracking.sock'
    data = {
        'trial': trial, 'directory': str(directory), 'unit': UNIT,
        'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        'seconds': 0, 'gain_v4l2': gain, 'tracking': 'qvr-pose', 'graphics_runs':[],
        'raw': str(raw), 'raw_socket': str(raw / 'tracking.sock'),
        'public_socket': str(endpoint),
        'producer_done': str(CURRENT.parent / (trial + '-producer-done')),
        'tracking_result': str(raw / 'tracking-result.json'),
        **controllers,
        'sdsp_listener': PROFILE['sdsp_listener'],
        'diagnostic_recording': diagnostic_recording(),
    }
    save(data)
    write_tracking_unit(0)
    run('systemctl', 'daemon-reload')
    return data


def start(seconds, gain, driver_directory=None, controller_plan=None, controller_pose_socket=None, head_public_socket=None):
    if SCENE['mode'] == 'command':
        executable = Path(SCENE['argv'][0])
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise RuntimeError('Missing executable native scene: ' + str(executable))
    if active(UNIT):
        raise RuntimeError('VR shell already running')
    if UNIT_PATH.exists() and not UNIT_PATH.read_text().startswith(HEADER):
        raise RuntimeError('Unrelated unit already exists')
    if (active('a081-mix-vr-shell.service') or active(TRACKING_UNIT) or
        active('a081-mix-vr-shell-qvr-live.service') or active('a081-mix-vr-shell-qvr-live-tracking.service')):
        raise RuntimeError('Stop the current IIO VR or QVR tracking session first')
    for process in ('vrserver', 'vrcompositor', 'gamescope'):
        if subprocess.run(['pgrep', '-x', process], stdout=subprocess.DEVNULL).returncode == 0:
            raise RuntimeError('Another VR session exists: ' + process)
    gamescope = selected_gamescope()['binary']
    reaper = Path(gamescope).parent / 'gamescopereaper'
    for path in (str(STEAMVR / 'bin/linuxarm64/vrserver'), str(STEAMVR / 'bin/linuxarm64/vrstartup'),
                 KMS_ICD, str(UTILITIES / 'cleanup'), '/usr/bin/xr-hexagonrpcd',
                 '/usr/lib/aarch64-linux-gnu/xr/device-io/libxr-see-low-latency.so',
                 gamescope, str(reaper), '/usr/bin/Xwayland', '/usr/bin/xset', '/usr/bin/chvt'):
        if not Path(path).is_file():
            raise RuntimeError('Missing dependency: ' + path)
    if not os.access(reaper, os.X_OK):
        raise RuntimeError('Selected Gamescope reaper is not executable: ' + str(reaper))
    required_camera_tools = ('/usr/bin/media-ctl', '/usr/bin/v4l2-ctl', '/usr/bin/stdbuf',
                             '/usr/bin/dmesg', '/usr/bin/bash')
    for tool in required_camera_tools:
        if not Path(tool).is_file() or not os.access(tool, os.X_OK):
            raise RuntimeError('Missing camera tool: ' + tool)
    try:
        gpio = importlib.import_module('gpiod')
    except ImportError as error:
        raise RuntimeError('Missing camera dependency: Python gpiod v2') from error
    if not callable(getattr(gpio, 'request_lines', None)):
        raise RuntimeError('Camera dependency requires gpiod.request_lines (Python API v2)')
    probe = subprocess.run(['runuser', '-u', USER, '--', gamescope, '--allow-deferred-backend',
        '--vr-session-manager', '--help'],
        env=dict(os.environ, LD_LIBRARY_PATH=RUNTIME_LIBRARY_PATH),
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if probe.returncode:
        raise RuntimeError('Selected Gamescope dependency probe failed: ' +
                           probe.stderr.decode(errors='replace').strip())
    cards = {p.name.split('-')[0] for p in Path('/sys/class/drm').glob('card[0-9]*-*')
             if (p / 'status').exists() and (p / 'status').read_text().strip() == 'connected'}
    if len(cards) != 1:
        raise RuntimeError('Expected exactly one connected panel KMS card')
    trial = 'vr-shell-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6]
    controllers = controller_tracking_fields(PROFILE, controller_plan, seconds, controller_pose_socket)
    if head_public_socket and not re.fullmatch(r'/run/(?:a081|xr-vr700)-qvr-pose-[A-Za-z0-9_-]+/tracking.sock', head_public_socket):
        raise ValueError('Unexpected HMD public socket')
    driver = selected_driver(driver_directory)
    directory = SESSION_HOME / '.local/state/mix-vr-shell-controller' / trial
    data = {'trial': trial, 'directory': str(directory), 'unit': UNIT,
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'seconds': seconds, 'gain_v4l2': gain, 'tracking': 'qvr-pose', 'kms_device': '/dev/dri/' + cards.pop(),
            'driver': driver,
            'desktop_before': active(DESKTOP), 'viewer_before': active(VIEWER),
            'scene_mode': SCENE['mode'],
            'profile': ({'path': PROFILE['_path'], 'id': PROFILE['id']} if PROFILE else None),
            'sdsp_listener': PROFILE['sdsp_listener'],
            **controllers,
            'cleanup_complete': False, 'tracking_start_requested': False}
    endpoint_prefix = 'xr-vr700' if PROFILE.get('device', {}).get('id') == 'vr700' else 'a081'
    raw = PREFIX / 'tracking/runs' / trial
    raw.mkdir(mode=0o700, parents=True)
    done = CURRENT.parent / (trial + '-producer-done')
    data.update(raw=str(raw), raw_socket=str(raw / 'tracking.sock'),
                public_socket='/run/' + endpoint_prefix + '-qvr-pose-' + uuid.uuid4().hex[:8] + '/tracking.sock',
                producer_done=str(done), tracking_result=str(raw / 'tracking-result.json'))
    if head_public_socket:
        data['public_socket'] = head_public_socket
    if Path(data['public_socket']).parent.exists():
        raise ValueError('Choose a new private socket directory: ' + data['public_socket'])
    # Build only this new private trial; the existing SteamVR registry and
    # tested IIO settings remain untouched.
    directory.mkdir(parents=True, mode=0o700)
    for parent in (directory.parent, directory):
        os.chown(parent, UID, GID)
    for name in ('config', 'logs'):
        (directory / name).mkdir(mode=0o700)
    data['diagnostic_recording'] = diagnostic_recording()
    runtime_logs = Path('/run/xr-runtime-logs') / trial
    data['runtime_log_directory'] = str(runtime_logs)
    prepare_steamvr_state(data, driver, directory, runtime_logs)
    for path in directory.rglob('*'):
        os.chown(path, UID, GID)
    # Vendor APIs require writable log paths even when diagnostics are off.
    # Bound their private writes in RAM; only opt-in snapshots reach disk.
    sink_root = Path('/run/xr-runtime-logs')
    sink_root.mkdir(mode=0o755, exist_ok=True)
    if sink_root.is_symlink(): raise RuntimeError('Unexpected runtime log root')
    if not sink_root.is_mount():
        run('mount', '-t', 'tmpfs', '-o', 'size=32M,mode=0755,nosuid,nodev,noexec', 'tmpfs', str(sink_root))
    runtime_logs.mkdir(mode=0o700)
    os.chown(runtime_logs, UID, GID)
    if data['diagnostic_recording']['XR_DIAGNOSTIC_LOGS'] != '1':
        for name in ('vrserver.txt', 'vrcompositor.txt', 'vrmonitor.txt', 'vrsharedresourcemanager.txt',
                     'vrclient_vrcmd.txt', 'vrclient_pose-watch.txt', 'vrclient_vrwebhelper_main.txt',
                     'vrwebhelper_main.txt', 'vrclient_gamescope.txt', 'xrclient_xr-shell.txt',
                     'vrclient_vrcompositor.txt', 'vrclient_vr-timing.txt', 'vrstartup.txt', 'vrclient_vrstartup.txt'):
            (runtime_logs / name).symlink_to('/dev/null')
    CURRENT.parent.mkdir(mode=0o755, exist_ok=True)
    scene_lock = CURRENT.parent / (trial + '-scene.lock')
    scene_lock.touch(mode=0o644, exist_ok=False)
    scene_lock.chmod(0o644)
    data['scene_lock'] = str(scene_lock)
    save(data)
    owned_unit_started = False
    try:
        data.update(stop_desktop())
        save(data)
        pause_ukui_manager(data, save)
        pause_sensor_consumers(data, save, PROFILE.get('sensor_consumers', []), data['sdsp_listener'])
        runpy.run_path(str(UTILITIES / 'cleanup'))['snapshot'](trial, 'desktop-first-exit')
        deadline = time.monotonic() + 5
        while True:
            # systemd can finish a desktop stop before the exiting Steam PID
            # is reaped. Wait for live processes; zombies cannot own graphics.
            selection = subprocess.run(['ps', '-u', str(UID), '-o', 'stat=,comm='],
                                       text=True, capture_output=True)
            if selection.returncode != 0 and not (selection.returncode == 1 and
                                                  selection.stdout == '' and selection.stderr == ''):
                selection.check_returncode()
            rows = selection.stdout
            live_steam = any(row.split()[1:] == ['steam'] and not row.split()[0].startswith('Z')
                             for row in rows.splitlines() if row.split())
            if not live_steam:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Steam remains outside the stopped desktop; leave it untouched')
            time.sleep(0.1)
        UNIT_PATH.write_text(HEADER + f'''[Unit]
Description=Native SteamVR and Steam VR UI on MIX (isolated candidate)
After=systemd-user-sessions.service systemd-logind.service
Requires=systemd-logind.service
Conflicts=getty@tty7.service

[Service]
Type=simple
User={USER}
Group={GID}
PAMName=login
WorkingDirectory={SESSION_HOME}
Environment=HOME={SESSION_HOME}
Environment=QIYU_VR_SESSION_PROFILE={PROFILE.get('_path', '')}
EnvironmentFile=-/etc/xr/recording.env
Environment=XDG_SESSION_TYPE=wayland
Environment=XDG_SESSION_CLASS=user
Environment=XDG_SEAT=seat0
Environment=XDG_VTNR=7
ExecStartPre=+/usr/bin/chvt 7
ExecStart=/usr/bin/python3 {PROGRAMS}/launch.py start
ExecStop=+/usr/bin/python3 {PROGRAMS}/session.py shutdown
ExecStopPost=+/usr/bin/python3 {PROGRAMS}/session.py cleanup --trial {trial}
StandardInput=tty
TTYPath=/dev/tty7
# Stop commands must not hang up the still-running VR session before native
# vrstartup -shutdown. These settings apply around every Exec invocation.
TTYReset=no
TTYVHangup=no
TTYVTDisallocate=no
StandardOutput=journal
StandardError=journal
AmbientCapabilities=CAP_SYS_NICE
LimitRTPRIO=95
LimitCORE=0
KillMode=mixed
TimeoutStopSec={210 if SCENE['mode'] == 'command' else 150}
RuntimeMaxSec={seconds + 145 if seconds else 'infinity'}
Restart=no
InaccessiblePaths={STEAMVR}/drivers/cv/bin/linuxarm64/libArcturusPerception.so
''')
        write_tracking_unit(seconds)
        run('systemctl', 'daemon-reload')
        data['tracking_start_requested'] = True
        save(data)
        run('systemctl', 'start', TRACKING_UNIT)
        if not active(TRACKING_UNIT) or done.exists():
            raise RuntimeError('Real producer did not stay running')
        if VIEWER:
            run('systemctl', 'start', VIEWER)
        owned_unit_started = True
        run('systemctl', 'start', UNIT)
        if done.exists():
            raise RuntimeError('Real producer ended during UI startup')
    except BaseException:
        if owned_unit_started:
            subprocess.run(['systemctl', 'stop', UNIT])
        if not current().get('cleanup_complete'):
            cleanup(trial)
        raise
    print(json.dumps(data, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'status', 'shutdown', 'cleanup', 'graphics-stop'))
    parser.add_argument('--seconds', type=int, default=60, help='0 continues until explicit stop; 60..300 is bounded')
    parser.add_argument('--trial')
    parser.add_argument('--gain', type=int, choices=(16, 64), default=16)
    parser.add_argument('--driver-directory', type=Path)
    parser.add_argument('--controller-plan', type=Path)
    parser.add_argument('--controller-pose-socket')
    parser.add_argument('--head-public-socket')
    args = parser.parse_args()
    if args.seconds != 0 and not 60 <= args.seconds <= 300:
        parser.error('--seconds must be 0 or 60..300')
    require_device(PROFILE)
    account = pwd.getpwnam(USER)
    if (account.pw_uid, account.pw_gid, account.pw_dir) != (UID, GID, str(SESSION_HOME)):
        raise RuntimeError('Configured graphics account does not match the installed user')
    if args.action == 'start':
        CURRENT.parent.mkdir(mode=0o755, exist_ok=True)
        descriptor = os.open(CURRENT.parent / 'start.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            start(args.seconds, args.gain,
                  args.driver_directory or PROFILE.get('driver_directory'),
                  args.controller_plan or PROFILE.get('controller_plan'),
                  args.controller_pose_socket, args.head_public_socket)
    elif args.action == 'cleanup':
        cleanup(args.trial)
    elif args.action == 'shutdown':
        shutdown()
    elif args.action == 'graphics-stop':
        run('runuser', '-u', USER, '--', 'python3', str(PROGRAMS / 'launch.py'), 'shutdown')
    elif args.action == 'stop':
        if UNIT_PATH.exists():
            if not UNIT_PATH.read_text().startswith(HEADER):
                raise RuntimeError('Refusing unrelated unit')
            run('systemctl', 'stop', UNIT)
    else:
        print(json.dumps({'active': active(UNIT), **(current() if CURRENT.exists() else {})}, indent=2))


if __name__ == '__main__':
    main()
