#!/usr/bin/env python3
"""One continuous real capture; source exit closes all consumers before VR stop."""
import json
import os
from pathlib import Path
import signal
from vendor_logs import drain as drain_vendor_logs
import subprocess
import time
import traceback
from common import PROGRAMS
from common import PREFIX, UNIT, current, PROFILE, GID
from hand_session import HandSession
from xr_controls import Controls
from runtime_passthrough import producer_environment
from controller_session import ControllerSession, fastrpc_snapshot
from imu_session import ImuSession

assert os.geteuid() == 0
data = current()
raw = Path(data['raw'])
(raw / 'supervisor-started.json').write_text(json.dumps({
    'trial': data['trial'], 'pid': os.getpid(), 'started_monotonic_ns': time.monotonic_ns()}) + '\n')
tracking = PREFIX / 'tracking'
stopping = False
processes, logs = {}, []
result = {'trial': data['trial'], 'gate_seconds': data['seconds'], 'gain_v4l2': data['gain_v4l2'],
          'physical_accuracy_verified': False, 'controllers_started': False}
controller = ControllerSession(data, PREFIX)
imu = ImuSession(data, tracking)
hands = HandSession(PROFILE)
controls = Controls(PROFILE, data, hands)
control_started = False
next_runtime_log_discard = 0


def stop(_number, _frame):
    global stopping
    stopping = True


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)


def spawn(name, argv, env=None):
    command = ['python3', str(PROGRAMS / 'bounded_run.py'), '--log', str(raw / (name + '.log')), '--', *argv]
    process = subprocess.Popen(command, env=env)
    processes[name] = process
    return process


def finish(name, seconds):
    process = processes.get(name)
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        result.setdefault('cleanup_errors', []).append(name + '_stop_timeout')
        process.kill()
        process.wait(timeout=3)
    result[name + '_exit'] = process.returncode


try:
    head_plugin = Path(PROFILE.get('head_tracking_plugin', str(tracking / 'liba081-qvr-client-live-stream.so')))
    result['dsp_before'] = fastrpc_snapshot(raw, 'before')
    if result['dsp_before']['rc']:
        raise RuntimeError('DSP buffers or CDSP owners remain before session start')
    imu_env = imu.start()
    controller_env = controller.start()
    result['controllers_started'] = controller.result['started']
    relay = spawn('relay', ['python3', str(PROGRAMS / 'relay.py'), '--source', data['raw_socket'],
                          '--output', data['public_socket'], '--seconds', '0' if data['seconds'] == 0 else '430'])
    raw_diagnostics = os.environ.get('XR_DIAGNOSTIC_RAW') == '1'
    observer_status = Path(data['producer_done'] + '-head-ready.json')
    observer_status.unlink(missing_ok=True)
    observer = spawn('observer', ['/usr/bin/xr-head-observe', data['raw_socket'],
                                  str(observer_status), '0' if data['seconds'] == 0 else '420'],
                     dict(os.environ, XR_DIAGNOSTIC_RAW='0'))
    if raw_diagnostics:
        spawn('raw-recorder', ['/usr/bin/xr-head-observe', data['raw_socket'],
                              str(raw / 'packets.bin'), '0' if data['seconds'] == 0 else '420'])
    producer = spawn('producer', ['python3', str(PROGRAMS / 'run-camera-rig.py'), str(tracking),
            '/usr/lib/aarch64-linux-gnu/xr/head-tracking/a081-qvr-stock-live-stream', '--timing',
            '--gate-seconds', str(data['seconds']), '--gain', str(data['gain_v4l2']),
            '--visual-plugin', str(head_plugin),
            '--cdsp-runner', str(PROGRAMS / 'run-cdsp.sh'),
            '--cdsp-daemon', str(tracking / 'hexagonrpcd-a081')],
            dict(os.environ, A081_QVR_TRACKING_SOCKET=data['raw_socket'],
                 A081_QVR_IMU_HISTORY=data['producer_done'] + '.imu',
                 A081_QVR_IMU_READER_GID=str(GID), **controller_env, **hands.environment(),
                 **producer_environment(PROFILE), **imu_env))
    source_ended = None
    while producer.poll() is None and not stopping:
        if time.monotonic() >= next_runtime_log_discard:
            next_runtime_log_discard = time.monotonic() + 1
            drain_vendor_logs(data)
        controller.check()
        if not control_started and observer_status.exists() and observer_status.stat().st_size:
            if hands.enabled and controls.preferences['hand_tracking_enabled']:
                try: hands.start()
                except Exception as error:
                    hands.result.update({'pass':False,'error':repr(error)})
                    controls.last_error=str(error)
                    controls.preferences['hand_tracking_enabled']=False
            controls.start()
            control_started = True
        # systemd stops the dependent hand unit before the head unit. The
        # session records shutdown intent before submitting that transaction.
        if hands.started and not current().get('shutdown_requested', False): hands.check()
        # A failed relay or evidence consumer is a failed trial, never a
        # reason to leave an apparently healthy UI with an old valid pose.
        for name, process in (('relay', relay), ('observer', observer)):
            if process.poll() is not None:
                if process.returncode != 0:
                    raise RuntimeError(name + ' failed while producer was running')
                # The actual stream closes before the wrapper finishes its
                # DMA/IIO/GPIO cleanup. Allow that bounded normal drain.
                if source_ended is None:
                    source_ended = time.monotonic()
        if imu.check() and source_ended is None:
            source_ended = time.monotonic()
        if source_ended is not None and time.monotonic() - source_ended > 55:
            raise RuntimeError('Producer did not finish after source disconnected')
        time.sleep(0.05)
    if data['seconds'] == 0 and not stopping:
        raise RuntimeError('Continuous producer ended without an explicit stop')
except BaseException as error:
    result['error'] = repr(error)
    result['traceback'] = traceback.format_exc()
finally:
    # SIGTERM goes to the Python gate owner first. It lowers FSIN, writes S to
    # the existing stop pipe and waits for the original QVR/DSP clean close.
    controls.close()
    result['hand_tracking'] = hands.stop()
    finish('producer', 55)
    try:
        result['imu'] = imu.stop()
        if not result['imu']['pass']:
            result.setdefault('cleanup_errors', []).append('imu_session')
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        result.setdefault('cleanup_errors', []).append('imu_session: ' + str(error))
    result['controller'] = controller.stop()
    if not result['controller']['cleanup_pass']:
        result.setdefault('cleanup_errors', []).append('controller_session')
    # Head, direct IMU and controller consumers have all exited. A CDSP-only
    # wrapper cannot require global DMA zero while the SDSP producer is live.
    try:
        result['dsp_after'] = fastrpc_snapshot(raw)
        if result['dsp_after']['rc']:
            result.setdefault('cleanup_errors', []).append('dsp_not_reclaimed')
    except (OSError, ValueError, RuntimeError) as error:
        result.setdefault('cleanup_errors', []).append('dsp_after: ' + str(error))
    # Closing the output socket immediately clears the driver's full pose;
    # stale samples also expire independently after the unchanged 100 ms gate.
    finish('relay', 3)
    Path(data['producer_done']).write_text(str(time.monotonic_ns()) + '\n')
    if 'raw-recorder' in processes:
        finish('raw-recorder', 3)
    observer = processes.get('observer')
    if observer is not None and observer.poll() is None:
        try:
            observer.wait(timeout=3)
        except subprocess.TimeoutExpired:
            finish('observer', 3)
    if observer is not None:
        result['observer_exit'] = observer.returncode
    result['stop_requested'] = stopping
    result['completed_monotonic_ns'] = time.monotonic_ns()
    result['pass'] = not result.get('error') and not result.get('cleanup_errors') and result['controller']['pass'] and all(
        result.get(name + '_exit') == 0 for name in ('producer', 'relay', 'observer'))
    path = Path(data['tracking_result'])
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, indent=2) + '\n')
    temporary.replace(path)
    for log in logs:
        log.close()
    print(json.dumps(result), flush=True)
    if not stopping:
        # A background OpenVR observer remains connected during this interval
        # to establish real invalidation after the producer stopped.
        time.sleep(2)
        subprocess.run(['systemctl', '--no-block', 'stop', UNIT])

raise SystemExit(0 if result['pass'] else 1)
