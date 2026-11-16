"""Own the stock 800 Hz SEE direct channel for one head-tracking session."""
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time
from sensor_consumers import require_sdsp_released


DAEMON = Path('/usr/bin/xr-hexagonrpcd')
PLUGIN = Path('/usr/lib/aarch64-linux-gnu/xr/device-io/libxr-see-low-latency.so')


def sensor_ids(directory=Path('/sys/bus/iio/devices')):
    """Read SEE identities only; never open an IIO buffer or configure a rate."""
    channels = {'qcom-see-accel': ('accel', 'XR_SEE_ACCEL_SUID'),
                'qcom-see-gyro': ('anglvel', 'XR_SEE_GYRO_SUID')}
    found = {}
    for node in directory.glob('iio:device[0-9]*'):
        name = (node / 'name').read_text().strip()
        if name not in channels:
            continue
        channel, key = channels[name]
        if key in found:
            raise RuntimeError('More than one SEE sensor has the required identity: ' + name)
        if (node / 'buffer/enable').read_text().strip() != '0':
            raise RuntimeError('Ordinary IIO buffer is still enabled: ' + name)
        value = (node / ('in_' + channel + '_sensor_id')).read_text().strip()
        if not re.fullmatch('[0-9a-fA-F]{32}', value) or int(value, 16) == 0:
            raise ValueError('Invalid SEE sensor identity: ' + name)
        # qcom-see sysfs prints high then low; the direct RPC contract takes
        # low:high. These are discovered identities, not public board constants.
        found[key] = value[16:].lower() + ':' + value[:16].lower()
    if set(found) != {v[1] for v in channels.values()} or len(set(found.values())) != 2:
        raise RuntimeError('Both distinct SEE accel and gyro identities are required')
    return found


class ImuSession:
    def __init__(self, data, tracking):
        self.data, self.tracking = data, Path(tracking)
        self.socket = Path(data['producer_done'] + '.sock')
        self.process = None
        self.socket_identity = None
        self.runtime_root = None
        self.result = {'started': False, 'sample_period_us': 1250,
                       'sampling_verified': False, 'source': 'stock-see-direct'}

    def start(self):
        for path in (DAEMON, PLUGIN):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise RuntimeError('Untrusted installed IMU component: ' + str(path))
        if not self.socket.is_relative_to('/run') or len(os.fsencode(self.socket)) >= 108:
            raise ValueError('SEE endpoint must be a short session-owned /run path')
        parent = self.socket.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022:
            raise ValueError('SEE endpoint directory must be root-owned')
        if os.path.lexists(self.socket):
            raise RuntimeError('SEE endpoint already exists; refusing another owner')
        require_sdsp_released()
        # The listener also serves persistent sensor registry and board files.
        # Keep the resident mappings at their original locations, combining
        # them with the direct-channel DSP libraries in a private runtime root.
        resident = Path(self.data['sdsp_listener']['root'])
        libraries = self.tracking / 'stock-runtime/qcom/dsp/slpi'
        for path in (resident, resident / 'sensors', resident / 'sensors/registry', libraries):
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise RuntimeError('Missing or untrusted SEE runtime directory: ' + str(path))
        runtime = Path(self.data['producer_done'] + '.see-root')
        runtime.mkdir(mode=0o700)
        self.runtime_root = runtime
        for name in ('sensors', 'socinfo', 'acdb'):
            # Preserve absent optional mappings as absent rather than supply
            # unrelated defaults. No registry or calibration file is copied.
            (runtime / name).symlink_to(resident / name, target_is_directory=True)
        (runtime / 'dsp').mkdir(mode=0o700)
        (runtime / 'dsp/slpi').symlink_to(libraries, target_is_directory=True)
        self.result.update(registry_root=str(resident), dsp_library_root=str(libraries))
        env = dict(os.environ, **sensor_ids(), XR_SEE_LOW_LATENCY='1',
                   XR_SEE_IMU_SOCKET=str(self.socket))
        for key in ('A081_QVR_IMU_HZ', 'A081_QVR_IIO_TO_ANDROID', 'XR_HEAD_IMU_SOURCE'):
            env.pop(key, None)
        command = ['python3', str(Path(__file__).resolve().parent / 'bounded_run.py'),
                   '--log', str(Path(self.data['raw']) / 'imu-source.log'), '--',
                   str(DAEMON), '-s', '-d', 'slpi', '-f', '/dev/fastrpc-sdsp',
                   '-R', str(runtime), '-P', str(PLUGIN)]
        self.process = subprocess.Popen(command, env=env, start_new_session=True)
        self.result['owned_process_group'] = self.process.pid
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError('SEE producer exited before endpoint readiness')
            if os.path.lexists(self.socket):
                info = self.socket.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
                    raise ValueError('Unexpected SEE endpoint owner, type or permissions')
                self.socket_identity = (info.st_dev, info.st_ino)
                self.result.update(started=True, endpoint_ready=True,
                                   started_monotonic_ns=time.monotonic_ns())
                # Listening is only endpoint readiness. The head consumer's
                # connection starts both sensor channels and validates samples.
                return {'XR_SEE_IMU_SOCKET': str(self.socket)}
            time.sleep(.02)
        raise TimeoutError('SEE direct endpoint readiness')

    def check(self):
        code = self.process.poll() if self.process is not None else None
        if code is None:
            return False
        if code != 0:
            raise RuntimeError('SEE producer failed while head tracking was running')
        # The head closes its input before QVR/CDSP teardown. The supervisor
        # applies the same bounded drain used when its output relay closes.
        return True

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()  # bounded_run forwards to the owned daemon.
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.result.setdefault('cleanup_errors', []).append('source_stop_timeout')
                if os.getpgid(self.process.pid) != self.process.pid:
                    raise RuntimeError('SEE producer left its owned process group')
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=3)
            self.result['exit'] = self.process.returncode
        if self.socket_identity is not None and os.path.lexists(self.socket):
            info = self.socket.lstat()
            if (info.st_dev, info.st_ino) == self.socket_identity:
                self.socket.unlink()
                self.result.setdefault('cleanup_errors', []).append('source_left_endpoint')
            else:
                self.result.setdefault('cleanup_errors', []).append('endpoint_identity_changed')
        if self.runtime_root is not None:
            require_sdsp_released()
            # Remove only our links and empty directories, never their targets.
            for name in ('sensors', 'socinfo', 'acdb', 'dsp/slpi'):
                path = self.runtime_root / name
                if path.is_symlink():
                    path.unlink()
            if (self.runtime_root / 'dsp').exists():
                (self.runtime_root / 'dsp').rmdir()
            self.runtime_root.rmdir()
        self.result['pass'] = self.result['started'] and self.result.get('exit') == 0 and not self.result.get('cleanup_errors')
        self.result['completed_monotonic_ns'] = time.monotonic_ns()
        (Path(self.data['raw']) / 'imu-session-result.json').write_text(json.dumps(self.result, indent=2) + '\n')
        return self.result
