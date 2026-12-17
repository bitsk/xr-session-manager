# SPDX-License-Identifier: GPL-3.0-or-later
"""Own native desktop children and transfer their hardware lifetime to SteamVR."""
import argparse
import array
import ctypes
import fcntl
import importlib
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import stat
import subprocess
import time



def direct_input_environment(env, profile, child):
    # The root tracking supervisor owns service startup and the camera tap.
    # Only the display owner receives the authenticated live hand endpoint.
    env.pop('XR_HAND_STATE_SOCKET', None)
    hand = profile.get('hand_tracking', {})
    if not hand.get('enabled') or not hand.get('runtime_input', True):
        return
    if child not in ('xr-shell-direct', 'xr-system-ui'):
        return
    env['XR_INPUT_STATUS_FILE'] = f"/run/user/{profile.get('uid', 1000)}/xr-input-status.json"
    if child == 'xr-shell-direct':
        env['XR_HAND_STATE_SOCKET'] = hand['state_socket']
        env['XR_SESSION_CONTROLS_FILE'] = '/run/xr-session/controls.json'
    else:
        env['XR_SYSTEM_CONTROLS_COMMAND'] = json.dumps(['/usr/bin/xr-session', 'controls'])


def read_profile(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError('Desktop profile must be an owner-controlled regular file')
    p = json.loads(path.read_text())
    if p['format'] not in ('xr-native-desktop.v1', 'xr-direct-desktop.v1'):
        raise ValueError('Unsupported desktop profile')
    if p.get('tracking_profile') and p['tracking_gain'] not in (16, 64):
        raise ValueError('Tracking gain must use the existing camera presets 16 or 64')
    account = pwd.getpwnam(p['user'])
    if os.geteuid() not in (0, account.pw_uid):
        raise ValueError('Desktop manager must run as root or its configured user')
    p['identity'] = (dict(user=account.pw_uid, group=account.pw_gid,
                          extra_groups=os.getgrouplist(account.pw_name, account.pw_gid))
                     if os.geteuid() == 0 else {})
    p['control_gid'] = account.pw_gid
    if not Path(p['runtime_directory']).is_absolute():
        raise ValueError('Desktop runtime directory must be absolute')
    for unit in p['shared_units']:
        if not isinstance(unit, str) or '/' in unit or not unit.endswith('.service'):
            raise ValueError('Shared hardware owners must be explicit systemd services')
    for mode in ('native', 'steamvr'):
        environment = p[mode]['environment']
        if not isinstance(environment, dict) or any(not isinstance(v, str) or '\0' in v for v in environment.values()):
            raise ValueError('Runtime environments require string values')
        if not isinstance(p[mode]['units'], list) or any('/' in unit or not unit.endswith('.service') for unit in p[mode]['units']):
            raise ValueError('Hardware owners must be explicit systemd services')
    for binding in p['native'].get('synapse_units', []):
        if (not isinstance(binding, list) or len(binding) != 3 or
                not all(isinstance(field, str) and field and '\0' not in field for field in binding)):
            raise ValueError('Synapse units require fixed realm, service and peer values')
    for child in p['native']['children']:
        argv = child['argv']
        if not argv or not Path(argv[0]).is_absolute() or any(not isinstance(a, str) or '\0' in a for a in argv):
            raise ValueError('Native children require an absolute executable and argv')
        camera_reader = child.get('qsp1_reader', False)
        if type(camera_reader) is not bool or camera_reader != ('--qsp1-config' in argv):
            raise ValueError('A native child with a QSP1 config must declare its reader role')
        if child.get('ready_socket') and not Path(child['ready_socket']).is_absolute():
            raise ValueError('Readiness socket must be absolute')
    if sum(Path(c['argv'][0]).name in ('xr-shell', 'xr-shell-direct') for c in p['native']['children']) > 1:
        raise ValueError('One native compositor owns the physical approval channel')
    if not p['native']['children']:
        raise ValueError('Desktop requires ordered graphics children')
    if p['format'] == 'xr-native-desktop.v1' and not p['native']['environment'].get('XR_RUNTIME_JSON'):
        raise ValueError('OpenXR desktop requires an explicit XR_RUNTIME_JSON')
    modes = p.get('workbench_modes', {})
    if not isinstance(modes, dict) or set(modes) - {'desktop', 'direct', 'isolated'}:
        raise ValueError('Invalid session mode catalog')
    if any(not isinstance(value, str) or not Path(value).is_absolute() for value in modes.values()):
        raise ValueError('Session mode profiles require installed absolute paths')
    return p


class DesktopSession:
    def __init__(self, profile, directory):
        libc = ctypes.CDLL(None, use_errno=True)
        # Adopt orphaned application children so their process groups can drain.
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), 'enable session child reaping')
        self.hardware = None
        self.hardware_data = None
        if profile.get('tracking_profile'):
            os.environ['QIYU_VR_SESSION_PROFILE'] = profile['tracking_profile']
            self.hardware = importlib.import_module('session')
            if profile['shared_units'] != [self.hardware.TRACKING_UNIT]:
                raise ValueError('Shared units must match the selected tracking profile')
            if self.hardware.SCENE['mode'] != 'application' or len(profile['steamvr']['units']) != 1:
                raise ValueError('Shared tracking requires application scene mode and one SteamVR graphics service')
        self.profile = profile
        self.mode_catalog = profile.get('workbench_modes', {})
        self.virtual_session = profile.get('isolated_virtual_session') is True
        self.display_mode = self.profile_mode(profile)
        self.qsp1_reader = self.reader_identity(profile)
        self.directory = directory
        self.scan_log = None
        self.next_log_check = 0.0
        self.realtime_desktop = profile.get('realtime_desktop', False)
        self.clock = None
        if self.realtime_desktop:
            from display_clock import DisplayClock
            self.clock = DisplayClock(profile['native']['environment']['TU_A081_KMS_DEVICE'],
                                      directory / 'gpu-min.json', manage_cpu_resume=True)
            self.owner_unit = Path(Path('/proc/self/cgroup').read_text().strip()).name
            if not self.owner_unit.endswith('.service'):
                raise ValueError('Realtime desktop requires a system service owner')
        self.children = []
        self.synapse_supervisor = None
        self.shared_units = []
        self.native_units = []
        self.steam_units = []
        self.app = None
        self.mode = 'stopped'
        self.sequence = 0

    def record(self, event, **fields):
        self.sequence += 1
        data = dict(sequence=self.sequence, mono_ns=time.monotonic_ns(), event=event, mode=self.mode, **fields)
        print(json.dumps(data), flush=True)
        state = self.directory / 'status.json'
        temporary = self.directory / 'status.tmp'
        temporary.write_text(json.dumps(data) + '\n')
        temporary.replace(state)

    def prepare_tracking(self):
        if self.hardware is not None:
            self.hardware_data = self.hardware.prepare_native_tracking(self.profile['tracking_gain'])
            self.profile['native']['environment']['A081_QVR_TRACKING_SOCKET'] = self.hardware_data['public_socket']
            self.hardware.pause_sensor_consumers(
                self.hardware_data, self.hardware.save,
                self.hardware.PROFILE.get('sensor_consumers', []),
                self.hardware_data['sdsp_listener'])
            self.record('tracking_prepared', public_socket=self.hardware_data['public_socket'])

    def units_start(self, units, owned):
        for unit in units:
            result = subprocess.run(['systemctl', 'is-active', '--quiet', unit])
            if result.returncode not in (0, 3):
                raise RuntimeError('Cannot determine unit state: ' + unit)
            if result.returncode == 0:
                raise RuntimeError('Hardware service already has an owner: ' + unit)
            owned.append(unit)
            subprocess.run(['systemctl', 'start', unit], check=True)

    @staticmethod
    def units_stop(owned):
        while owned:
            unit = owned[-1]
            subprocess.run(['systemctl', 'stop', unit], check=True)
            state = subprocess.check_output(['systemctl', 'show', unit, '-p', 'ActiveState', '--value'], text=True).strip()
            if state not in ('inactive', 'failed'):
                raise RuntimeError('Hardware service has not released ownership: ' + unit)
            owned.pop()

    def child_command(self, argv, identity, scan=False):
        if not self.realtime_desktop:
            return argv, identity
        # Keep the process group, fd handoff and exact child PID across exec.
        # Only the compositor retains SYS_NICE after changing uid.
        prefix = [] if scan else [
            '/usr/bin/systemd-run', '--scope', '--quiet', '--collect', '--slice=xr-apps.slice',
            '--property=BindsTo=' + self.owner_unit, '--property=After=' + self.owner_unit,
            '/usr/bin/prlimit', '--rtprio=0:0', '--memlock=8388608:8388608', '--']
        caps = '-all,+sys_nice' if scan else '-all'
        return [*prefix, '/usr/bin/setpriv', '--reuid', str(identity['user']),
                '--regid', str(identity['group']), '--groups', ','.join(map(str, identity['extra_groups'])),
                '--inh-caps=' + caps, '--ambient-caps=' + caps, '--', *argv], {}

    def spawn(self, argv, environment, name, identity, pass_fds=(), scan=False):
        env = dict(os.environ, **environment)
        if self.profile['format'] == 'xr-direct-desktop.v1' and name.startswith('native-'):
            tracking = self.hardware.PROFILE if self.hardware_data is not None else {}
            direct_input_environment(env, tracking, Path(argv[0]).name)
        if self.hardware_data is not None:
            self.hardware.apply_controller_pose_environment(env, self.hardware_data)
        argv, identity = self.child_command(argv, identity, scan)
        path = self.directory / (name + '.log')
        with path.open('ab') as log:
            if scan and self.realtime_desktop and not self.virtual_session:
                self.scan_log = path.open('r+b', buffering=0)
            return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    pass_fds=pass_fds, **identity)

    @staticmethod
    def profile_mode(profile):
        if profile.get('isolated_virtual_session') is True:
            if profile.get('tracking_profile') or profile['shared_units'] or profile['native']['units']:
                raise ValueError('A virtual debug profile cannot take production hardware services')
            return 'isolated'
        return 'direct' if profile['format'] == 'xr-direct-desktop.v1' else 'desktop'

    def reader_identity(self, profile):
        readers = [i for i, child in enumerate(profile['native']['children']) if child.get('qsp1_reader')]
        if readers:
            if (len(readers) != 1 or profile['format'] != 'xr-direct-desktop.v1'
                    or self.hardware is None or os.geteuid() != 0):
                raise ValueError('QSP1 requires one direct compositor child of the system manager')
            gid = self.hardware.PROFILE.get('passthrough', {}).get('reader_gid')
            identity = profile['identity']
            if gid is None or gid in identity['extra_groups']:
                raise ValueError('QSP1 reader group must differ from every application group')
            return readers[0], dict(identity, group=gid)
        return None

    def available_display_modes(self):
        return sorted({self.display_mode} | {name for name in self.mode_catalog
                       if name != 'isolated' or self.virtual_session})

    def switch_display(self, requested):
        if requested == self.display_mode:
            return
        if self.mode != 'native' or requested not in self.available_display_modes():
            raise ValueError('Mode unavailable in this session')
        target = read_profile(Path(self.mode_catalog[requested]))
        if self.profile_mode(target) != requested or any(
                target.get(k) != self.profile.get(k) for k in
                ('user', 'runtime_directory', 'tracking_profile', 'tracking_gain', 'shared_units', 'steamvr')):
            raise ValueError('Mode profile ownership or graphics format differs')
        reader = self.reader_identity(target)
        old_profile, old_reader = self.profile, self.qsp1_reader
        self.stop_native()
        self.profile, self.qsp1_reader = target, reader
        try:
            self.start_native()
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
            try:
                self.stop_native()
            except RuntimeError:
                # A failed candidate can exit nonzero before its readiness socket.
                # Restoration is safe only after every owner has actually drained.
                if self.children or self.native_units or self.synapse_supervisor or self.mode != 'stopped':
                    raise
            self.profile, self.qsp1_reader = old_profile, old_reader
            self.start_native()
            raise ValueError('Display transition failed; original mode recovered') from error
        self.display_mode = requested

    def start_synapse(self, compositor, environment):
        # The QSP1 display child can use a different primary group. Start the
        # broker as the ordinary session identity and let it create the pair,
        # so both SO_PEERCRED observations name that unprivileged user.
        identity = self.profile['identity']
        account = pwd.getpwnam(self.profile['user'])
        runtime = environment.get('XDG_RUNTIME_DIR', '/run/user/' + str(account.pw_uid))
        bindir = Path(compositor).parent
        env = dict(XDG_RUNTIME_DIR=runtime, XROS_SYNAPSE_EXECUTABLE=str(bindir/'xr-synapse'))
        for key in ('XROS_SYNAPSE_SOCKET', 'DBUS_SESSION_BUS_ADDRESS', 'HOME', 'XDG_DATA_HOME', 'XROS_RVAB_CONFIG'):
            if key in environment:
                env[key] = environment[key]
        manager, broker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            with broker, (self.directory/'synapse.log').open('ab') as log:
                argv = [bindir/'xr-synapse-session', '--handoff-fd', str(broker.fileno())]
                for binding in self.profile['native'].get('synapse_units', []):
                    argv.extend(['--unit', *binding])
                argv, identity = self.child_command(argv, identity)
                process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                           stderr=subprocess.STDOUT, pass_fds=(broker.fileno(),),
                                           start_new_session=True, **identity)
                self.children.append(process)
            manager.settimeout(5)
            message, descriptors, flags, _ = manager.recvmsg(
                16, socket.CMSG_SPACE(array.array('i').itemsize), socket.MSG_CMSG_CLOEXEC)
            fds = []
            for level, kind, data in descriptors:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    values = array.array('i')
                    values.frombytes(data)
                    fds.extend(values)
            if message != b'gate' or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 1:
                for fd in fds:
                    os.close(fd)
                raise RuntimeError('Synapse did not supply one private approval channel')
            self.synapse_supervisor = manager
            return fds[0]
        except BaseException:
            manager.close()
            raise

    def wait_controller_owner(self):
        if self.hardware_data is None or 'controller_pose_socket' not in self.hardware_data:
            return
        ready = Path(self.hardware_data['raw']) / 'controller-ready'
        deadline = time.monotonic() + 90
        while not ready.exists():
            if not self.hardware.active(self.hardware.TRACKING_UNIT):
                raise RuntimeError('Shared tracking owner exited before controller readiness')
            if time.monotonic() >= deadline:
                raise TimeoutError('Shared tracking owner did not publish controller readiness')
            time.sleep(0.1)
        self.record('controller_ready', pose_socket=self.hardware_data['controller_pose_socket'])

    def start_native(self):
        self.units_start(self.profile['native']['units'], self.native_units)
        for i, child in enumerate(self.profile['native']['children']):
            ready = Path(child['ready_socket']) if child.get('ready_socket') else None
            if ready is not None and ready.exists():
                raise RuntimeError('Native readiness socket already exists: ' + str(ready))
            identity = self.profile['identity']
            if self.qsp1_reader is not None and i == self.qsp1_reader[0]:
                identity = self.qsp1_reader[1]
            environment = self.profile['native']['environment']
            if Path(child['argv'][0]).name in ('xr-shell-direct', 'xr-shell'):
                gate_fd = self.start_synapse(child['argv'][0], environment)
                try:
                    process = self.spawn(child['argv'], dict(environment, XR_SYNAPSE_GATE_FD=str(gate_fd)),
                                         'native-' + str(i), identity, (gate_fd,), scan=True)
                finally:
                    os.close(gate_fd)
            else:
                process = self.spawn(child['argv'], environment, 'native-' + str(i), identity)
            self.children.append(process)
            if ready is not None:
                deadline = time.monotonic() + 30
                while not ready.is_socket():
                    self.check_native()
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Native component readiness: ' + child['argv'][0])
                    time.sleep(0.05)
        self.check_native()
        self.mode = 'native'
        self.record('native_ready', child_pids=[p.pid for p in self.children])

    def check_native(self):
        for process in self.children:
            if process.poll() is not None:
                raise RuntimeError(f'Native child {process.pid} exited {process.returncode}')

    @staticmethod
    def group_alive(process):
        # The leader has already been reaped through Popen. Reap its adopted
        # descendants in this group before checking the kernel group lifetime.
        while True:
            try:
                pid, _ = os.waitpid(-process.pid, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return False
        return True

    def retire(self, process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        result = process.wait(timeout=30)
        deadline = time.monotonic() + 30
        while self.group_alive(process):
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Child group {process.pid} has not released ownership')
            time.sleep(0.01)
        return result

    def stop_native(self):
        if self.clock:
            self.clock.poll(False)
        if self.scan_log is not None:
            self.scan_log.close()
            self.scan_log = None
        # Clients drain before the window service and Monado compositor.
        errors = []
        while self.children:
            process = self.children[-1]
            result = self.retire(process)
            self.children.pop()
            if result not in (0, -signal.SIGTERM):
                errors.append(f'Native child {process.pid} failed during exit: {result}')
        if self.synapse_supervisor is not None:
            self.synapse_supervisor.close()
            self.synapse_supervisor = None
        self.units_stop(self.native_units)
        self.mode = 'stopped'
        self.record('native_released')
        if errors:
            raise RuntimeError('; '.join(errors))

    def launch(self, argv):
        if self.mode != 'native':
            raise ValueError('A SteamVR application already owns the session')
        self.stop_native()
        try:
            if self.hardware is not None:
                self.hardware.prepare_steamvr_graphics(self.hardware_data, self.profile['steamvr']['units'][0])
            self.units_start(self.profile['steamvr']['units'], self.steam_units)
            environment = self.profile['steamvr']['environment']
            if self.hardware is not None:
                state = Path(self.hardware_data['directory'])
                deadline = time.monotonic() + 35
                while not (state / 'children.json').is_file():
                    if time.monotonic() >= deadline:
                        raise TimeoutError('SteamVR graphics readiness')
                    time.sleep(0.05)
                environment = self.hardware.environment(self.hardware_data)
                environment.update(json.loads((state / 'display.json').read_text()))
                environment['VK_DRIVER_FILES'] = self.hardware.SYSTEM_ICD
                environment.pop('TU_A081_KMS_DEVICE', None)
                environment.update(self.profile['steamvr']['environment'])
            self.app = self.spawn(argv, environment, 'steamvr-application', self.profile['identity'])
        except (OSError, subprocess.SubprocessError) as error:
            self.units_stop(self.steam_units)
            self.start_native()
            raise ValueError(f'Application launch failed; desktop restored: {error}') from error
        self.mode = 'steamvr'
        self.record('steamvr_application_started', pid=self.app.pid)

    def bound_scan_log(self):
        now = time.monotonic()
        if self.scan_log is None or now < self.next_log_check:
            return
        self.next_log_check = now + 5
        active = self.scan_log
        size = os.fstat(active.fileno()).st_size
        if size < 8 * 1024 * 1024:
            return
        # The compositor retains its O_APPEND descriptor. Keep the startup
        # header in that inode and save a bounded tail from the previous segment.
        header = os.pread(active.fileno(), 65536, 0)
        tail = os.pread(active.fileno(), 262144, size - 262144)
        active.truncate(header.rfind(b'\n') + 1)
        Path(active.name).with_suffix('.log.previous').write_bytes(tail)

    def poll(self):
        if self.clock:
            self.clock.poll(self.mode == 'native')
        if self.mode == 'native':
            self.check_native()
            self.bound_scan_log()
        elif self.mode == 'steamvr' and self.app.poll() is not None:
            if self.group_alive(self.app):
                return
            result = self.app.returncode
            self.app = None
            self.units_stop(self.steam_units)
            self.mode = 'stopped'
            self.record('steamvr_released', application_exit=result)
            self.start_native()

    def close(self):
        if self.app is not None:
            self.retire(self.app)
            self.app = None
        self.units_stop(self.steam_units)
        try:
            self.stop_native()
        finally:
            if not self.children and not self.native_units:
                self.units_stop(self.shared_units)
                if self.hardware_data is not None:
                    errors = self.hardware.restore_sensor_consumers(self.hardware_data, self.hardware.save)
                    if errors:
                        raise RuntimeError('Sensor service restoration failed: ' + ', '.join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, type=Path)
    args = parser.parse_args()
    profile = read_profile(args.profile)
    directory = Path(profile['runtime_directory'])
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError('Desktop state directory must be owned by the manager')
    os.chown(directory, -1, profile['control_gid'])
    with (directory / 'owner.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve(profile, directory)


def serve(profile, directory):
    running = True

    def stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    session = DesktopSession(profile, directory)
    control = directory / 'control.sock'
    # An existing endpoint is a real ownership conflict, including a stale one.
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC) as server:
        server.bind(str(control))
        os.chown(control, -1, profile['control_gid'])
        os.chmod(control, 0o660)
        server.listen(4)
        server.settimeout(0.1)
        try:
            session.prepare_tracking()
            session.units_start(profile['shared_units'], session.shared_units)
            session.wait_controller_owner()
            session.start_native()
            while running:
                session.poll()
                try:
                    client, _ = server.accept()
                except TimeoutError:
                    continue
                with client:
                    client.settimeout(2)
                    try:
                        packet, _, flags, _ = client.recvmsg(65536)
                    except (ConnectionError, TimeoutError) as error:
                        session.record('control_request_cancelled', error=str(error))
                        continue
                    try:
                        if flags & socket.MSG_TRUNC:
                            raise ValueError('Desktop request exceeds packet limit')
                        request = json.loads(packet)
                        if request['op'] == 'launch':
                            argv = request['argv']
                            if not isinstance(argv, list) or not 1 <= len(argv) <= 128 or any(not isinstance(v, str) or '\0' in v for v in argv) or not Path(argv[0]).is_absolute():
                                raise ValueError('Launch requires an absolute executable and bounded argv')
                            session.launch(argv)
                        elif request['op'] == 'switch_display' and set(request) == {'op', 'mode'}:
                            session.switch_display(request['mode'])
                        elif request['op'] != 'status':
                            raise ValueError('Unknown desktop command')
                        response = dict(ok=True, mode=session.mode, sequence=session.sequence, display_mode=session.display_mode, display_modes=session.available_display_modes())
                    except (ValueError, KeyError, TypeError) as error:
                        response = dict(ok=False, error=str(error))
                    try:
                        client.send(json.dumps(response).encode())
                    except (ConnectionError, TimeoutError) as error:
                        session.record('control_response_cancelled', error=str(error))
        finally:
            try:
                session.close()
            finally:
                control.unlink()


if __name__ == '__main__':
    main()
