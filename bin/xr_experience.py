# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-user controls. The caller supplies an operation, never a command or path."""
import contextlib
import datetime
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import time
import zoneinfo

import dbus
from gi.repository import Gio, GLib
import xr_system_info as info

CHOICES = {
    'font': ('standard', 'small', 'large'),
    'distance': ('standard', 'near', 'far'),
    'shortcut': ('work', 'media', 'system'),
    'language': ('system', 'zh_CN', 'en_US'),
    'zone': ('system', 'Asia/Shanghai', 'UTC', 'Asia/Tokyo', 'Europe/London', 'America/New_York'),
    'clock': ('24h', '12h'),
    'motion': ('normal', 'reduced'),
    'idle': ('off', '2', '5', '15'),
}
PORTALS = {'camera': ('devices', 'camera'), 'microphone': ('devices', 'microphone'),
           'notifications': ('notifications', 'notification')}
ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError, dbus.DBusException, GLib.Error)


def config():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')


def command(*args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          check=True, timeout=4, env={**os.environ, 'LC_ALL': 'C'}).stdout.strip()


def optional(fn, *args):
    try:
        return fn(*args)
    except ERRORS:
        return None


def settings(schema, key, value=None):
    src = Gio.SettingsSchemaSource.get_default()
    spec = src.lookup('org.gnome.desktop.' + schema, True) if src else None
    if not spec or not spec.has_key(key):
        if value is None:
            return None
        raise ValueError('setting not installed')
    target = Gio.Settings.new_full(spec, None, None)
    if value is not None:
        item = GLib.Variant(target.get_value(key).get_type_string(), value)
        if not target.is_writable(key) or not target.set_value(key, item):
            raise ValueError('preference is locked')
        Gio.Settings.sync()
        if target.get_value(key).unpack() != value:
            raise ValueError('preference not applied')
    return target.get_value(key).unpack()


def experience():
    path = config()/'xr/experience.json'
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict) or any(v not in CHOICES.get(k, ()) for k, v in state.items()):
        raise ValueError('invalid desktop preference')
    return {k: state.get(k, choices[0]) for k, choices in CHOICES.items()}


def set_experience(key, value):
    if value not in CHOICES.get(key, ()):
        raise ValueError('invalid choice')
    state = experience()
    if key == 'zone' and value != 'system':
        zoneinfo.ZoneInfo(value)
    if key == 'font':
        settings('interface', 'text-scaling-factor', {'small': .9, 'standard': 1., 'large': 1.15}[value])
    if key == 'clock':
        settings('interface', 'clock-format', value)
    if key == 'motion':
        settings('interface', 'enable-animations', value == 'normal')
    if key == 'idle':
        settings('session', 'idle-delay', 0 if value == 'off' else int(value)*60)
    state[key] = value
    info.atomic_write(config()/'xr/experience.json', json.dumps(state).encode())
    if experience()[key] != value:
        raise ValueError('failed preference readback')


def regional():
    prefs = experience()
    zone = None if prefs['zone'] == 'system' else zoneinfo.ZoneInfo(prefs['zone'])
    instant = datetime.datetime.now(zone).astimezone(zone)
    clock = '%Y-%m-%d  %H:%M' if prefs['clock'] == '24h' else '%Y-%m-%d  %I:%M %p'
    return dict(now=instant.strftime(clock), zone_name=instant.tzname(),
                network_time=optional(command, 'timedatectl', 'show', '-p', 'NTP', '--value'))


def power():
    service = dbus.SystemBus().get_object('org.freedesktop.login1', '/org/freedesktop/login1',
                                          introspect=False)
    return dbus.Interface(service, 'org.freedesktop.login1.Manager')


def suspend_supported():
    return power().CanSuspend(timeout=2) == 'yes'


def inputs(key=None, value=None):
    def controls():
        s = json.loads(command('xr-session', 'controls', 'get'))
        if not s['session_active']:
            raise ValueError('inactive session')
        return s
    xr = optional(controls)
    if key == 'input':
        if not xr or value not in ('auto', 'controllers', 'hands') or (
                value == 'hands' and not xr['capabilities'].get('hand_tracking')):
            raise ValueError('unsupported input')
        command('xr-session', 'controls', 'set', 'input_mode', value)
        xr = controls()
        if xr['preferences']['input_mode'] != value:
            raise ValueError('input change rejected')
    if key == 'ime':
        if value not in ('pinyin', 'keyboard-us'):
            raise ValueError('invalid input method')
        command('xr-system-ui', 'action', 'ime', value)
    ime = optional(command, 'fcitx5-remote', '-n')
    if key == 'ime' and ime != value:
        raise ValueError('input method change rejected')
    return dict(ime=ime, input=xr['preferences']['input_mode'] if xr else None,
                hands=bool(xr and xr['capabilities'].get('hand_tracking')))


def audio(key=None, value=None):
    data = {}
    for kind in ('sink', 'source'):
        raw = optional(command, 'pactl', '-f', 'json', 'list', kind+'s')
        if not raw:
            continue
        items = [s for s in json.loads(raw) if not s['name'].endswith('.monitor')]
        if key == kind:
            if value not in [s['name'] for s in items]:
                raise ValueError('device disappeared')
            command('pactl', 'set-default-'+kind, value)
        default = command('pactl', 'get-default-'+kind)
        if key == kind and default != value:
            raise ValueError('route not applied')
        data[kind] = [dict(id=s['name'], name=s['description'][:64],
                           active=s['name'] == default) for s in items[:32]]
    if 'source' in data:
        if key == 'mic' and type(value) is bool:
            command('pactl', 'set-source-mute', '@DEFAULT_SOURCE@', '1' if value else '0')
        data['mic'] = command('pactl', 'get-source-mute', '@DEFAULT_SOURCE@') == 'Mute: yes'
    if key and (key not in data or key == 'mic' and data['mic'] != value):
        raise ValueError('audio unavailable')
    return data


def portal(app, key, value=None):
    table, entry = PORTALS[key]
    name = 'org.freedesktop.impl.portal.PermissionStore'
    proxy = dbus.SessionBus().get_object(name, '/org/freedesktop/impl/portal/PermissionStore',
                                        introspect=False)
    service = dbus.Interface(proxy, name)
    if value is not None:
        if value not in ('yes', 'no', 'ask'):
            raise ValueError('invalid portal decision')
        if value == 'ask':
            if portal(app, key) == 'ask':
                return 'ask'
            service.DeletePermission(table, entry, app, timeout=2)
        else:
            service.SetPermission(table, True, entry, app, [value], timeout=2)
    try:
        values = service.Lookup(table, entry, timeout=2)[0].get(app, [])
    except dbus.DBusException as exc:
        if not exc.get_dbus_name().endswith('.NotFound'):
            raise
        values = []
    current = str(values[0]) if values else 'ask'
    if value is not None and current != value:
        raise ValueError('portal readback mismatch')
    return current


def app_paths(key):
    app = dict(info.applications())[key]
    stem = key.removesuffix('.desktop')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.+-]+', stem):
        raise ValueError('invalid application identifier')
    data = Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home()/'.cache')
    # Never infer a deletable directory from an arbitrary Exec command.
    user = data/'applications'/key
    launcher = Path(app.get_filename())
    origin = None
    if launcher == user and user.is_file() and not user.is_symlink() and user.stat().st_uid == os.getuid():
        origin = 'launcher'
        bundle = Path.home()/'Applications'/(stem+'.AppImage')
        if (Path(app.get_executable()) == bundle and bundle.is_file() and not bundle.is_symlink()
                and bundle.resolve() == bundle and bundle.stat().st_uid == os.getuid()):
            origin = 'bundle'
    elif launcher == Path.home()/'.local/share/flatpak/exports/share/applications'/key and shutil.which('flatpak'):
        if command('flatpak', 'info', '--user', '--show-ref', stem).startswith('app/'+stem+'/'):
            origin = 'flatpak'
    path = cache/stem
    if path.is_symlink() or path.is_mount() or not path.is_dir() or path.stat().st_uid != os.getuid():
        path = None
    return stem, launcher, path, origin


def measure(path):
    if not path:
        return 0
    size = 0
    deadline = time.monotonic()+2
    for base, dirs, files, fd in os.fwalk(path, follow_symlinks=False):
        if time.monotonic() > deadline or any((Path(base)/d).is_mount() for d in dirs):
            raise ValueError('cache busy or contains mounts')
        for file in files:
            s = os.stat(file, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(s.st_mode):
                size += s.st_blocks * 512
    return size


def app_policy(key, field=None, value=None):
    stem, launcher, cache, origin = app_paths(key)
    if field in PORTALS:
        portal(stem, field, value)
    permissions = {k: optional(portal, stem, k) for k in PORTALS}
    return dict(permissions=permissions, removal=origin, cache=optional(measure, cache))


def removal_target(stem, launcher, origin):
    return (origin, fingerprint(launcher),
            fingerprint(Path.home()/'Applications'/(stem+'.AppImage')) if origin == 'bundle' else None)


def remove_app(key, operation, expected):
    stem, launcher, cache, origin = app_paths(key)
    target = fingerprint(cache) if operation == 'cache' else removal_target(stem, launcher, origin)
    if expected != target:
        raise ValueError('application changed')
    if operation == 'cache':
        if not cache or not measure(cache) or not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError('no removable cache')
        shutil.rmtree(cache)
        return
    if origin == 'flatpak':
        command('flatpak', 'uninstall', '--user', '--noninteractive', '--app', stem)
    elif origin in ('launcher', 'bundle'):
        if origin == 'bundle':
            Gio.File.new_for_path(str(Path.home()/'Applications'/(stem+'.AppImage'))).trash(None)
        launcher.unlink()
    else:
        raise ValueError('protected system application')
    info.preferences({'id': key, 'start': False})


def fingerprint(path):
    if path is None:
        raise ValueError('missing target')
    s = path.lstat()
    return (s.st_dev, s.st_ino, s.st_mtime_ns)


@contextlib.contextmanager
def guest_argv(runtime, display):
    # A private mount, network, UTS, IPC and PID namespace. Expose one Wayland
    # socket, never the desktop bus, settings socket, user files or DRM nodes.
    if not re.fullmatch(r'[A-Za-z0-9_-]+', display) or not (runtime/display).is_socket():
        raise ValueError('no guest display')
    args = ['bwrap', '--unshare-all', '--new-session', '--die-with-parent',
            '--cap-drop', 'ALL', '--clearenv', '--ro-bind', '/usr', '/usr',
            '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/lib', '/lib',
            '--symlink', 'usr/lib64', '/lib64', '--dev', '/dev', '--proc', '/proc',
            '--tmpfs', '/tmp', '--tmpfs', '/guest', '--perms', '0700', '--dir', '/run/guest',
            '--ro-bind', str(runtime/display), '/run/guest/display', '--chdir', '/guest']
    for name in ('fonts', 'ld.so.cache', 'localtime'):
        path = Path('/etc')/name
        if path.exists():
            args += ['--ro-bind', str(path), str(path)]
    for key, value in dict(HOME='/guest', XDG_RUNTIME_DIR='/run/guest',
                           PATH='/usr/bin:/bin', WAYLAND_DISPLAY='display', LANG='C.UTF-8',
                           GDK_BACKEND='wayland', GSETTINGS_BACKEND='memory',
                           NO_AT_BRIDGE='1', XDG_CURRENT_DESKTOP='XROS').items():
        args += ['--setenv', key, value]
    # D-Bus resolves its own UID even on a private bus. Provide only a
    # synthetic guest record and a fresh, session-local machine identity.
    with contextlib.ExitStack() as files:
        uid, gid = os.getuid(), os.getgid()
        descriptors = []
        for name, text in [('passwd', f'guest:x:{uid}:{gid}:Guest:/guest:/bin/false'),
                           ('group', f'guest:x:{gid}:'),
                           ('machine-id', secrets.token_hex(16))]:
            fd = os.memfd_create(name)
            files.callback(os.close, fd)
            os.write(fd, (text+'\n').encode())
            os.lseek(fd, 0, os.SEEK_SET)
            descriptors.append(fd)
            args += ['--file', str(fd), '/etc/'+name]
        yield args, descriptors


def account():
    current = pwd.getpwuid(os.getuid())
    home = Path.home().stat()
    return dict(user=current.pw_name, uid=current.pw_uid,
                private=home.st_uid == current.pw_uid and not (home.st_mode & 0o007),
                guest=bool(shutil.which('bwrap') and shutil.which('pluma')))


def catalog(directory, keyring):
    # Validate the published archive against the installed trust root. The
    # public key on removable media must never be allowed to vouch for itself.
    import hashlib
    if not keyring.is_file():
        return dict(status='no_key')
    manifest = directory/'repo.lock.json'
    if not manifest.is_file():
        return dict(status='no_media')
    if manifest.stat().st_size > 8*1024*1024:
        raise ValueError('oversize signed catalog')
    raw = manifest.read_bytes()
    subprocess.run(['gpgv', '--keyring', keyring, directory/'repo.lock.json.asc', '-'],
                   input=raw, capture_output=True, check=True, timeout=5)
    lock = json.loads(raw)
    arch = command('dpkg', '--print-architecture')
    if (lock['schema'] != 1 or lock['suite'] != 'lumen' or not lock['signed']
            or arch not in lock['architectures'] or hashlib.sha256(
                (directory/'dists/lumen/Release').read_bytes()).hexdigest() != lock['release_sha256']):
        raise ValueError('incompatible archive')
    entries = [i for i in lock['packages'] if i['architecture'] in (arch, 'all')
               and re.fullmatch(r'[a-z0-9][a-z0-9+.-]+', i['package'])]
    installed = info.installed([i['package'] for i in entries]) if entries else {}
    newer = []
    for item in entries:
        name = item['package']
        if name not in installed:
            continue
        cmp = subprocess.run(['dpkg', '--compare-versions', item['version'], 'gt', installed[name][0]],
                             timeout=2, capture_output=True)
        if cmp.returncode == 1:
            continue
        if cmp.returncode:
            raise ValueError('invalid version')
        payload = (directory/item['file']).resolve(strict=True)
        if not payload.is_relative_to((directory/'pool').resolve()) or not payload.is_file():
            raise ValueError('invalid package location')
        digest = hashlib.sha256()
        with payload.open('rb') as stream:
            while block := stream.read(262144):
                digest.update(block)
        if digest.hexdigest() != item['sha256']:
            raise ValueError('package changed')
        newer.append(dict(name=name, version=item['version']))
    return dict(status='checked', count=len(newer), packages=newer[:32],
                checked=len(installed))


def update_status():
    # Never mix a live dpkg upgrade into the headset's active root. Only
    # installations provisioned with signed, redundant root slots may switch.
    if shutil.which('rauc') and Path('/etc/rauc/system.conf').is_file():
        state = json.loads(command('rauc', 'status', '--output-format=json'))
        roots = [slot for row in state['slots'] for name, slot in row.items()
                 if name.startswith('rootfs.')]
        if (state.get('compatible') and any(r.get('state') == 'booted' and r.get('boot_status') == 'good' for r in roots)
                and any(r.get('state') == 'inactive' and r.get('bootname') for r in roots)):
            bundle = Path('/media/xros-apt/system.raucb')
            if bundle.is_file():
                # RAUC checks the CMS signature with its configured system keyring.
                meta = json.loads(command('rauc', 'info', '--output-format=json', bundle))
                if meta['compatible'] != state['compatible'] or not meta.get('version'):
                    raise ValueError('incompatible update')
                return dict(status='ready', version=meta['version'])
    return catalog(Path('/media/xros-apt'), Path('/usr/share/keyrings/xros-appliance.gpg'))


def reset_files():
    # Only manage session-owned data. Do not traverse arbitrary HOME entries or
    # touch device calibration, system accounts or hardware pairing material.
    from xr_zhiwei import PROVIDERS
    data = Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')
    paths = [config()/'xr/experience.json', config()/'xr/desktop.json',
             config()/'xr-system-ui/preferences.json', data/'xr/themes',
             data/'xr/controllers.json', config()/'credstore/xr-zhiwei.json',
             Path(os.environ['XDG_RUNTIME_DIR'])/'xr-zhiwei.json']
    paths += [config()/'credstore.encrypted'/item[1] for item in PROVIDERS.values()]
    for path in paths:
        if path.is_symlink() or path.is_mount():
            raise ValueError('unsafe personal storage')
        if path.exists():
            if path.stat().st_uid != os.getuid():
                raise ValueError('not owned')
            if path.is_dir():
                if path != data/'xr/themes' or any(p.is_symlink() or not p.is_file()
                                                   or not p.match('aether.*.json') for p in path.iterdir()):
                    raise ValueError('unrecognized theme data')
            yield path


class Management:
    def __init__(self, broker):
        self.broker = broker
        self.pending = None
        self.guest = None
        self.update = {'status': 'idle'}
        self.install = None

    def guest_state(self, action):
        state = account()
        running = self.guest is not None and self.guest.poll() is None
        if action == 'start':
            if running or not state['guest']:
                raise ValueError('guest unavailable')
            with guest_argv(Path(os.environ['XDG_RUNTIME_DIR']),
                            os.environ.get('WAYLAND_DISPLAY', 'xr-wayland-0')) as (args, fds):
                self.guest = subprocess.Popen([*args, 'dbus-run-session', '--', 'pluma', '--new-window'],
                                              pass_fds=fds, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            try:
                self.guest.wait(timeout=.45)
            except subprocess.TimeoutExpired:
                running = True
            else:
                raise ValueError('guest could not start')
        elif action == 'stop':
            if not running:
                raise ValueError('guest not running')
            self.guest.terminate()
            try:
                self.guest.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.guest.kill()
                self.guest.wait(timeout=2)
            running = False
        return dict(state, running=running)

    def prepare(self, op, app):
        self.pending = None
        target = None
        if op in ('cache', 'remove'):
            stem, launcher, cache, origin = app_paths(app)
            if (op == 'remove' and not origin) or (op == 'cache' and not measure(cache)):
                raise ValueError('protected target')
            target = fingerprint(cache) if op == 'cache' else removal_target(stem, launcher, origin)
        elif op == 'suspend':
            if not suspend_supported():
                raise ValueError('suspend unavailable')
        elif op == 'personal':
            target = [(p, fingerprint(p)) for p in reset_files()]
        elif op == 'install':
            if self.update.get('status') != 'ready':
                raise ValueError('no verified system image')
            target = self.update['version']
        elif op not in ('layout', 'preferences', 'stop'):
            raise ValueError('unknown operation')
        token = secrets.token_hex(16)
        self.pending = (token, time.monotonic()+30, op, app, target)
        return dict(token=token, count=len(target) if op == 'personal' else None)

    def confirm(self, token):
        pending, self.pending = self.pending, None
        if (not pending or not isinstance(token, str) or not secrets.compare_digest(token, pending[0])
                or time.monotonic() > pending[1]):
            raise ValueError('confirmation expired')
        _, _, op, app, target = pending
        if op in ('cache', 'remove'):
            remove_app(app, op, target)
        elif op == 'suspend':
            if not suspend_supported():
                raise ValueError('suspend unavailable')
            power().Suspend(False, timeout=4)
        elif op == 'layout':
            self.broker.dispatch(dict(action='taskbar', value='fixed'))
            info.preferences({'size': 'standard'})
            set_experience('distance', 'standard')
        elif op == 'preferences':
            for name in ('font', 'motion', 'idle', 'clock', 'zone', 'language', 'shortcut'):
                set_experience(name, CHOICES[name][0])
        elif op == 'stop':
            self.guest_state('stop')
        elif op == 'personal':
            if [(p, fingerprint(p)) for p in reset_files()] != target:
                raise ValueError('personal data changed')
            for path, _ in target:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            self.broker.zhiwei = None
        elif op == 'install':
            if update_status() != dict(status='ready', version=target):
                raise ValueError('update changed')
            self.install = subprocess.Popen(['rauc', 'install', '/media/xros-apt/system.raucb'],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            self.update = dict(status='installing')
        return dict(done=op)

    def dispatch(self, request):
        if not isinstance(request, dict) or set(request)-{'section', 'field', 'value', 'id'}:
            raise ValueError('invalid management request')
        section = request['section']
        field, value, app = request.get('field'), request.get('value'), request.get('id')
        if field is not None and not isinstance(field, str):
            raise ValueError('invalid field')
        if section == 'prepare':
            return self.prepare(field, app)
        if section == 'confirm':
            return self.confirm(value)
        if section == 'power' and field is None:
            return dict(suspend=optional(suspend_supported) is True)
        if section == 'experience':
            if field is not None:
                set_experience(field, value)
            return experience()
        if section == 'input' and field in (None, 'input', 'ime'):
            return inputs(field, value)
        if section == 'audio' and field in (None, 'mic', 'sink', 'source'):
            return audio(field, value)
        if section == 'notifications' and field in (None, 'banners'):
            if field and type(value) is not bool:
                raise ValueError('invalid notification preference')
            return {'banners': settings('notifications', 'show-banners', value if field else None)}
        if section == 'policy' and (field is None or field in PORTALS) and info.desktop_id(app):
            return app_policy(app, field, value)
        if section == 'regional':
            if field == 'ntp' and type(value) is bool:
                command('timedatectl', '--no-ask-password', 'set-ntp', 'true' if value else 'false')
            elif field in ('clock', 'zone', 'language'):
                set_experience(field, value)
            elif field is not None:
                raise ValueError('invalid locale')
            region = regional()
            if field == 'ntp' and region['network_time'] != ('yes' if value else 'no'):
                raise ValueError('clock readback mismatch')
            return region
        if section == 'account' and field in (None, 'start'):
            return self.guest_state(field)
        if section == 'updates':
            if self.install is not None:
                code = self.install.poll()
                if code is not None:
                    self.update = dict(status='staged' if code == 0 else 'failed')
                    self.install = None
            elif field == 'check':
                self.update = dict(status='failed')
                try:
                    self.update = update_status()
                except ERRORS:
                    return self.update
            return self.update
        raise ValueError('unsupported management section')
