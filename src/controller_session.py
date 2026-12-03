#!/usr/bin/env python3
"""Lifecycle glue for a real SDK worker, packet relay and shared-camera input.

Imported only by the isolated controller candidate's root tracking supervisor.
The caller provides an explicit plan selecting its actual SDK launcher and
optional Nordic feeder. This module never opens cameras or radio itself.
"""
import json
import fcntl
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import subprocess
import time
from common import GID, UID
from trusted_paths import trusted_opt_path

NORDIC_RESET = Path('/sys/bus/spi/devices/spi3.0/reset_asserted')


def trusted_file(path):
    selected = Path(path)
    launcher = Path('/usr/lib/xr/session-manager/run-sdk-worker.sh')
    if selected in (launcher, Path('/usr/bin/xr-controller-radio'), Path('/usr/bin/xr-controller-uart'), Path('/usr/bin/xr-nordic-stream')):
        info = selected.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Untrusted installed SDK launcher')
        return selected
    return trusted_opt_path(path)


def prepare_sdk_mountpoints(plan):
    """Restore empty SDK mount directories omitted by file-only collectors."""
    argv = plan['producer_argv']
    if Path(argv[0]).name != 'run-sdk-worker.sh':
        return []
    if argv.count('--root') != 1 or argv.index('--root') + 1 >= len(argv):
        raise ValueError('SDK launcher needs one explicit trusted root directory')
    root = trusted_opt_path(argv[argv.index('--root') + 1])
    if not root.is_dir():
        raise ValueError('SDK root must be an existing private directory')
    result = []
    for name, mode in (('proc', 0o755), ('dev', 0o755), ('tmp', 0o1777)):
        path = root / name
        created = not os.path.lexists(path)
        if created:
            path.mkdir(mode=0o755)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or
                (info.st_mode & 0o022 and not (name == 'tmp' and stat.S_IMODE(info.st_mode) == 0o1777))):
            raise ValueError('Untrusted SDK mount directory: ' + str(path))
        path.chmod(mode)
        info = path.lstat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != mode or not stat.S_ISDIR(info.st_mode):
            raise RuntimeError('SDK mount directory readback failed: ' + str(path))
        result.append({'path': str(path), 'created': created, 'mode': oct(mode)})
    return result


def fastrpc_snapshot(directory, phase='after', deferred=False):
    """Check process-held FastRPC references without taking global DMA locks.

    Kernel-only buffer reclamation is outside this check. The global debugfs
    exporter walk can deadlock against graphics reservation locks.
    """
    if phase not in ('before', 'after'):
        raise ValueError('Unexpected FastRPC snapshot phase')
    deadline = time.monotonic() + (3 if not deferred else 0)
    attempts = 0
    while True:
        attempts += 1
        buffers, fds = {}, []
        for fd in Path('/proc').glob('[0-9]*/fd/*'):
            try:
                target = str(fd.readlink())
                if target in ('/dev/fastrpc-cdsp', '/dev/fastrpc-cdsp-secure'):
                    fds.append(str(fd))
                info = fd.parent.parent / 'fdinfo' / fd.name
                fields = dict(line.split(':', 1) for line in info.read_text().splitlines() if ':' in line)
                if fields.get('exp_name', '').strip() == 'fastrpc':
                    inode = int(fields['ino'].strip())
                    buffers[inode] = {'inode': inode, 'bytes': int(fields['size'].strip())}
            except (FileNotFoundError, ProcessLookupError):
                continue
        ok = not buffers and not fds
        if ok or deferred or time.monotonic() >= deadline:
            break
        time.sleep(.1)
    result = {'phase': phase, 'rc': 0 if ok or deferred else 1,
              'scope': 'process-held-fds', 'global_kernel_reclamation_verified': False,
              'fastrpc_objects': len(buffers), 'fastrpc_bytes': sum(b['bytes'] for b in buffers.values()),
              'buffers': list(buffers.values()), 'open_cdsp_fds': fds,
              'attempts': attempts, 'deferred': deferred}
    (Path(directory) / ('dma-' + phase + '.json')).write_text(json.dumps(result, indent=2) + '\n')
    return result


def read_plan(path, session_seconds=None):
    path = Path(path)
    if path.is_absolute() and path.is_relative_to('/etc/xr') and '..' not in path.parts:
        # Installed-profile configuration is distinct from private /opt assets
        # and executable allowlisting. Check every parent before reading it.
        for part in reversed((path, *path.parents)):
            info = part.lstat()
            expected_type = stat.S_ISREG if part == path else stat.S_ISDIR
            if not expected_type(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError('Untrusted installed controller plan: ' + str(part))
    else:
        path = trusted_file(path)
    data = path.read_bytes()
    plan = json.loads(data)
    required = {'format', 'producer_argv', 'input_socket', 'camera_env'}
    if not required <= set(plan) or set(plan) - required - {'radio_argv', 'transport'}:
        raise ValueError('Unexpected controller plan fields')
    if plan['format'] not in ('a081-controller-session-plan-v1', 'xr-controller-session-plan-v1'):
        raise ValueError('Unexpected controller plan version')
    input_socket = plan['input_socket']
    if not re.fullmatch(r'/run/(?:a081|xr-vr700)-controller-input-[a-zA-Z0-9_-]+/input.sock', input_socket):
        raise ValueError('Input socket must be a private per-trial /run endpoint')
    env = plan['camera_env']
    startup_ae_environment = {'A081_QVR_STARTUP_AE', 'A081_STOCK_ISO100_REAL_GAIN'}
    if not isinstance(env, dict) or any((not re.fullmatch(r'A081_CONTROLLER_[A-Z0-9_]+', k) and k not in startup_ae_environment) or
                                       not isinstance(v, str) or '\0' in v for k, v in env.items()):
        raise ValueError('Unexpected camera input environment')
    if env.get('A081_CONTROLLER_INPUT_SOCKET') != input_socket:
        raise ValueError('Camera and SDK must use the same input socket')
    for role in ('producer', 'radio'):
        argv = plan.get(role + '_argv')
        if role == 'radio' and argv is None:
            continue
        if not isinstance(argv, list) or not argv or any(not isinstance(v, str) or '\0' in v for v in argv):
            raise ValueError('Expected explicit controller argv')
        program = trusted_file(argv[0])
        if role == 'producer' and argv.count('{packet_fd}') != 1:
            raise ValueError('SDK launcher must take exactly one {packet_fd} argument')
        if role == 'radio' and any('{' in value or '}' in value for value in argv):
            raise ValueError('No substitutions in radio argv')
        if session_seconds is not None:
            # These workers begin before SteamVR startup and remain alive
            # until shared-camera cleanup. Cover the owned unit's complete
            # RuntimeMaxSec window, not just the visible observation period.
            if argv.count('--seconds') != 1:
                raise ValueError('Controller worker requires an explicit lifetime')
            index = argv.index('--seconds') + 1
            if index == len(argv) or not argv[index].isdigit():
                raise ValueError('Controller worker lifetime must be numeric')
            lifetime = int(argv[index])
            if session_seconds == 0 and lifetime != 0:
                raise ValueError('Continuous controller session requires continuous workers')
            if lifetime and lifetime < session_seconds + 145:
                raise ValueError('Controller worker lifetime must cover session seconds + 145')
    transport = plan.get('transport', {'type': 'nordic-spi'})
    if transport.get('type') == 'uart':
        radio = plan.get('radio_argv', [])
        if not radio or Path(radio[0]).name != 'xr-controller-uart':
            raise ValueError('UART plan requires its dedicated transport helper')
        for flag, field in (('--device', 'device'), ('--baud', 'baud')):
            if (radio.count(flag) != 1 or radio.index(flag) + 1 >= len(radio) or
                    radio[radio.index(flag) + 1] != str(transport.get(field))):
                raise ValueError('UART argv disagrees with explicit transport: ' + field)
    return plan


class ControllerSession:
    def __init__(self, data, prefix):
        self.data, self.prefix = data, Path(prefix)
        self.processes, self.logs = {}, []
        self.plan = None
        self.input_directory = None
        self.haptic_path = None
        self.management_path = None
        self.cdsp_lock = None
        self.transport = data.get('controller_transport', {'type': 'nordic-spi'})
        self.reset_path = (Path(data.get('controller_reset') or NORDIC_RESET)
                           if self.transport['type'] == 'nordic-spi' else None)
        self.result = {'started': False, 'physical_position_accepted': False}

    def spawn(self, name, argv, pass_fds=()):
        command = ['python3', str(Path(__file__).resolve().parent / 'bounded_run.py'),
                   '--log', str(Path(self.data['raw']) / ('controller-' + name + '.log'))]
        if name == 'sdk':
            command += ['--controller-status', str(Path(self.data['controller_pose_socket']).with_name('sdk-status.json'))]
        for fd in pass_fds: command += ['--pass-fd', str(fd)]
        process = subprocess.Popen(command + ['--', *argv], pass_fds=pass_fds, start_new_session=True)
        self.processes[name] = process
        self.result.setdefault('owned_process_groups', {})[name] = process.pid
        return process

    def signal_group(self, name, sig):
        process = self.processes[name]
        # A live, unreaped Popen child pins its PID. Each child called setsid
        # before exec, so this group contains only the owned launcher and its
        # descendants, including unshare's actual ARM32 namespace worker.
        if process.poll() is not None:
            return
        try:
            if os.getpgid(process.pid) != process.pid:
                raise RuntimeError('Owned controller process left its private group: ' + name)
            os.killpg(process.pid, sig)
            self.result.setdefault('group_signals', []).append({'name': name, 'signal': int(sig),
                                                               'monotonic_ns': time.monotonic_ns()})
        except ProcessLookupError:
            pass

    def start(self):
        if not self.data.get('controller_plan'):
            return {}
        self.plan = read_plan(self.data['controller_plan'])
        if self.plan != self.data['controller_plan_data']:
            raise ValueError('Controller plan changed after session creation')
        if self.plan.get('transport', {'type': 'nordic-spi'}) != self.transport:
            raise ValueError('Controller plan transport disagrees with the session profile')
        self.result['sdk_mountpoints'] = prepare_sdk_mountpoints(self.plan)
        shared_cdsp = self.plan['camera_env'].get('A081_CONTROLLER_SHARED_CDSP') == '1'
        if shared_cdsp:
            # The SDK factory loads SNPE before the camera/head client starts.
            # Its root-PD file service must already answer firmware lookups.
            argv = self.plan['producer_argv']
            if argv.count('--cdsp-runtime') != 1:
                raise ValueError('Shared CDSP requires one explicit runtime')
            runtime = trusted_file(argv[argv.index('--cdsp-runtime') + 1])
            if runtime != Path(self.prefix / 'tracking/stock-runtime/qcom'):
                raise ValueError('Head and controller must share the same CDSP assets')
            self.cdsp_lock = open('/run/mix-xr-stock-cdsp.lock', 'w')
            fcntl.flock(self.cdsp_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ready_read, ready_write = os.pipe2(os.O_CLOEXEC)
            try:
                root = self.spawn('cdsp-root', ['/usr/bin/xr-hexagonrpcd',
                    '-f', '/dev/fastrpc-cdsp', '-d', 'cdsp', '-R', str(runtime),
                    '-n', str(ready_write)], (ready_write,))
                os.close(ready_write)
                ready_write = -1
                deadline = time.monotonic() + 10
                while root.poll() is None and time.monotonic() < deadline:
                    if select.select([ready_read], [], [], .1)[0]:
                        if os.read(ready_read, 1) == b'R':
                            break
                        raise RuntimeError('CDSP root listener closed before readiness')
                else:
                    raise RuntimeError('CDSP root listener did not become ready')
                self.result['cdsp_root_ready'] = True
            finally:
                os.close(ready_read)
                if ready_write >= 0:
                    os.close(ready_write)
        # The camera owner releases reset only after camera-active/HWGP1 are
        # high. Radio may open its transport now and wait for the real DRDY.
        if self.reset_path is not None:
            if self.reset_path.read_text().strip() != '1':
                raise RuntimeError('Nordic reset must be held before controller startup')
            self.result['nordic_reset_held_before_start'] = True
        else:
            info = Path(self.transport['device']).stat()
            if not stat.S_ISCHR(info.st_mode):
                raise RuntimeError('UART controller transport must be a character device')
            self.result['controller_transport'] = self.transport
        directory = Path(self.data['controller_pose_socket']).parent
        input_directory = Path(self.plan['input_socket']).parent
        input_directory.mkdir(mode=0o700)
        self.input_directory = input_directory
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
        try:
            relay = ['python3', str(Path(__file__).resolve().parent / 'controller-relay.py'),
                '--directory', str(directory), '--input-fd', str(read_fd), '--seconds', '0']
            # Continuous operation publishes live packets without an unbounded
            # raw recording. Bounded validation retains its full packet log.
            if os.environ.get('XR_DIAGNOSTIC_RAW') == '1':
                relay += ['--record', str(Path(self.data['raw']) / 'controller-packets.bin')]
            self.spawn('relay', relay, (read_fd,))
            substitutions = {'{packet_fd}': str(write_fd),
                             '{snapshot_directory}': str(Path(self.data['raw']) / 'controller-sdk-frames')}
            argv = [substitutions.get(value, value) for value in self.plan['producer_argv']]
            if os.environ.get('XR_DIAGNOSTIC_RAW') != '1' and '--snapshot-dir' in argv:
                index = argv.index('--snapshot-dir')
                del argv[index:index + 2]
            self.spawn('sdk', argv, (write_fd,))
        finally:
            os.close(read_fd); os.close(write_fd)
        # Require both real endpoints within the bounded SDK startup window.
        deadline = time.monotonic() + 45
        input_path = Path(self.plan['input_socket'])
        output_path = Path(self.data['controller_pose_socket'])
        while time.monotonic() < deadline:
            for name, process in self.processes.items():
                if process.poll() is not None:
                    raise RuntimeError('Controller ' + name + ' exited during startup')
            if input_path.exists() and output_path.exists():
                for path in (input_path, output_path):
                    info = path.lstat()
                    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
                        raise ValueError('Unexpected controller endpoint owner/type')
                break
            time.sleep(.05)
        else:
            raise TimeoutError('Controller SDK/relay socket readiness')
        if self.plan.get('radio_argv'):
            radio = self.plan['radio_argv']
            if (self.transport['type'], radio[0]) in (('uart', '/usr/bin/xr-controller-uart'),
                                                       ('nordic-spi', '/usr/bin/xr-controller-radio')):
                # Only the existing radio owner receives commands. Pose clients remain read-only.
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as haptic:
                    haptic.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
                    haptic_path = directory / 'haptic.sock'
                    haptic.bind(str(haptic_path))
                    self.haptic_path = haptic_path
                    os.chown(haptic_path, 0, GID)
                    os.chmod(haptic_path, 0o660)
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as management:
                        management.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
                        self.management_path = directory / 'management.sock'
                        management.bind(str(self.management_path))
                        os.chown(self.management_path, 0, GID)
                        os.chmod(self.management_path, 0o660)
                        self.spawn('radio', [*radio, '--haptic-fd', str(haptic.fileno()), '--haptic-uid', str(UID),
                                             '--management-fd', str(management.fileno())],
                                   (haptic.fileno(), management.fileno()))
            else:
                self.spawn('radio', radio)
        # The root tracker publishes readiness after its SDK socket, listening relay and radio exist.
        (Path(self.data['raw']) / 'controller-ready').touch(mode=0o600, exist_ok=False)
        self.result.update(started=True, input_socket=str(input_path),
                           output_socket=str(output_path), radio_started='radio' in self.processes)
        environment = dict(self.plan['camera_env'])
        if shared_cdsp:
            environment['XR_CDSP_ROOT_PID'] = str(self.processes['cdsp-root'].pid)
        return environment

    def check(self):
        if not self.plan:
            return
        for name, process in self.processes.items():
            if process.poll() is not None:
                raise RuntimeError('Controller ' + name + ' exited while QVR camera owner was running')

    def stop(self):
        # The caller first stops the shared camera/QVR producer. Only then
        # stop Nordic, close SDK input, and drain its packet output to EOF.
        if self.plan:
            (Path(self.data['raw']) / 'controller-ready').unlink(missing_ok=True)
        if self.plan and self.reset_path is not None:
            try:
                held = self.reset_path.read_text().strip() == '1'
                self.result['nordic_reset_held_after_camera_stop'] = held
                if not held:
                    self.result.setdefault('cleanup_errors', []).append('nordic_reset_not_held_after_camera_stop')
            except OSError as error:
                self.result.setdefault('cleanup_errors', []).append('nordic_reset_readback: ' + str(error))
        if self.management_path is not None:
            self.management_path.unlink(missing_ok=True)
        if self.haptic_path is not None:
            try:
                self.haptic_path.unlink(missing_ok=True)
            except OSError as error:
                self.result.setdefault('cleanup_errors', []).append('haptic_socket_cleanup: ' + str(error))
        for name in ('radio', 'sdk', 'relay', 'cdsp-root'):
            process = self.processes.get(name)
            if process is None:
                continue
            if process.poll() is None:
                if name == 'relay':
                    try: process.wait(timeout=2)
                    except subprocess.TimeoutExpired: self.signal_group(name, signal.SIGTERM)
                else:
                    self.signal_group(name, signal.SIGTERM)
            try:
                process.wait(timeout=8 if name == 'sdk' else 3)
            except subprocess.TimeoutExpired:
                self.result.setdefault('cleanup_errors', []).append(name + '_stop_timeout')
                self.signal_group(name, signal.SIGKILL)
                process.wait(timeout=3)
            self.result[name + '_exit'] = process.returncode
        if self.cdsp_lock is not None:
            self.cdsp_lock.close()
            self.cdsp_lock = None
        if self.plan and self.plan['camera_env'].get('A081_CONTROLLER_SHARED_CDSP') == '1':
            try:
                final_cdsp = fastrpc_snapshot(self.data['raw'])
                self.result['shared_cdsp_after'] = final_cdsp
                if final_cdsp['rc']:
                    self.result.setdefault('cleanup_errors', []).append('shared_cdsp_not_reclaimed')
            except (OSError, ValueError, RuntimeError) as error:
                self.result.setdefault('cleanup_errors', []).append('shared_cdsp_after: ' + str(error))
        if self.input_directory is not None:
            input_path = self.input_directory / 'input.sock'
            try:
                if input_path.exists():
                    info = input_path.lstat()
                    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
                        raise ValueError('Input socket ownership changed')
                    input_path.unlink()
                self.input_directory.rmdir()
            except (OSError, ValueError) as error:
                self.result.setdefault('cleanup_errors', []).append('input_socket_cleanup: ' + str(error))
        for log in self.logs:
            log.close()
        # A failed startup can still release every owned resource. Keep that
        # cleanup outcome independent of initialization and runtime success.
        self.result['cleanup_pass'] = (not self.result.get('cleanup_errors') and
            all(process.poll() is not None for process in self.processes.values()))
        self.result['pass'] = (not self.plan or (self.result['started'] and not self.result.get('cleanup_errors') and
            all(self.result.get(name + '_exit') in ((0, 143, -15) if name == 'cdsp-root' else (0,))
                for name in self.processes)))
        self.result['completed_monotonic_ns'] = time.monotonic_ns()
        (Path(self.data['raw']) / 'controller-session-result.json').write_text(json.dumps(self.result, indent=2) + '\n')
        return self.result
