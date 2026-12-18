# SPDX-License-Identifier: GPL-3.0-or-later
"""Public system facts for the spatial settings panel. Never export raw system files."""
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import tempfile
import time

# Only user-facing components. Board overlays, local paths and package descriptions
# do not belong in the settings socket.
COMPONENTS = {
    'desktop': [
        ('空间窗口管理器', 'hyperspace-wm'),
        ('空间合成器', 'xr-shell-direct', 'xr-shell'),
        ('系统界面', 'xr-system-ui'),
        ('任务栏', 'xr-dock'),
        ('空间设置', 'xr-settings'),
        ('天象环境', 'xr-environment-aether', 'xr-environment-qingkong'),
    ],
    'services': [
        ('应用窗口服务', 'xr-window-server'),
        ('系统集成', 'openkylin-xr-defaults', 'openkylin-xr-base'),
        ('会话管理', 'xr-lumen-session'),
        ('空间协议', 'xr-protocols'),
        ('知微助手', 'xr-agent-dsh'),
        ('灵犀跨端', 'xr-synapse'),
    ],
}


def installed(packages):
    result = subprocess.run(['dpkg-query', '-W',
                             '-f=${Package}\\t${db:Status-Status}\\t${Version}\\t${Installed-Size}\\n',
                             '--', *packages], capture_output=True, text=True, timeout=4,
                            env={**os.environ, 'LC_ALL': 'C'})
    # dpkg-query returns 1 if only a subset of the optional packages is installed.
    if result.returncode not in (0, 1):
        raise ValueError('cannot query installed components')
    rows = {}
    for line in result.stdout.splitlines():
        name, status, version, size = line.split('\t')
        if status == 'installed' and name in packages:
            rows[name] = (version, int(size) * 1024 if size.isdecimal() else None)
    return rows


def resource(name):
    # The system package and a self-contained companion both own their prefix.
    file = Path(__file__).resolve()
    prefix = file.parents[3] if file.parent.name == 'dist-packages' else file.parents[1]
    try:
        data = json.loads((prefix / 'share/xr' / name).read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError('invalid XR release manifest')
    return data


def versions():
    names = {k for group in COMPONENTS.values() for _, *keys in group for k in keys}
    # Static Rust libraries do not have a runtime package. Use the versions
    # installed by their consuming shell, never an SDK installed later.
    linked = resource('linked-components.json')
    # A self-contained companion owns its entire desktop, independent of dpkg
    # packages that happen to be installed for another session on the host.
    packages = {} if 'xr-lumen-session' in linked else installed(sorted(names))
    result = {}
    for group, members in COMPONENTS.items():
        result[group] = []
        for title, *keys in members:
            version = next((linked[k] for k in keys if k in linked), None)
            if version is None:
                version = next((packages[k][0] for k in keys if k in packages), None)
            if isinstance(version, str) and re.fullmatch(r'[0-9A-Za-z.:~+-]{1,64}', version):
                result[group].append([title, version])
    return result


def overview():
    release = resource('release.json')
    try:
        base = platform.freedesktop_os_release()
    except OSError:
        base = {}
    # Preserve upstream Linux versions (including release candidates), dropping
    # vendor-specific localversion, build host, and hardware identifiers.
    kernel = re.match(r'\d+\.\d+(?:\.\d+)*(?:-rc\d+)?', os.uname().release)
    data = {k: v for k, v in release.items() if k in ('name', 'version', 'codename', 'build')
            and isinstance(v, str) and 0 < len(v) <= 48 and v.isprintable()}
    data.update(kernel=kernel[0] if kernel else None, arch=os.uname().machine,
                distribution=base.get('NAME'), distribution_version=base.get('VERSION_ID'))
    try:
        with open('/proc/meminfo') as info:
            for line in info:
                match = re.fullmatch(r'MemTotal:\s+(\d+) kB\s*', line)
                if match:
                    data['memory'] = int(match[1]) * 1024
                    break
    except OSError:
        pass
    try:
        fs = os.statvfs(Path.home())
        data['storage'] = dict(total=fs.f_blocks * fs.f_frsize,
                               available=fs.f_bavail * fs.f_frsize,
                               used=(fs.f_blocks - fs.f_bfree) * fs.f_frsize)
    except OSError:
        data['storage'] = None
    return data


def preferences(value=None):
    path = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'xr/desktop.json'
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict) or set(state) - {'startup', 'size'} or state.get('size', 'standard') not in ('small', 'standard', 'large'):
        raise ValueError('invalid desktop preferences')
    state.setdefault('size', 'standard')
    startup = state.setdefault('startup', [])
    if not isinstance(startup, list) or len(startup) > 32 or not all(desktop_id(i) for i in startup):
        raise ValueError('invalid startup list')
    if value is None:
        return state
    if not isinstance(value, dict):
        raise ValueError('invalid preference')
    if set(value) == {'size'} and value['size'] in ('small', 'standard', 'large'):
        state['size'] = value['size']
    elif set(value) == {'id', 'start'} and type(value['start']) is bool and desktop_id(value['id']):
        entry = value['id']
        if value['start'] and entry not in startup:
            if len(startup) >= 32 or not any(k == entry for k, _ in applications()):
                raise ValueError('application cannot start')
            startup.append(entry)
        elif not value['start'] and entry in startup:
            startup.remove(entry)
    else:
        raise ValueError('invalid preference')
    atomic_write(path, json.dumps(state).encode())
    return preferences()


def atomic_write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('wb', dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def desktop_id(key):
    return (isinstance(key, str) and re.fullmatch(r'[a-zA-Z0-9_+.-]{1,200}\.desktop', key)
            and '..' not in key and not key.startswith('xr-synapse-'))


def applications(handlers=False):
    from gi.repository import Gio
    for app in Gio.AppInfo.get_all():
        key = app.get_id()
        if (desktop_id(key) and isinstance(app, Gio.DesktopAppInfo)
                and (app.should_show() or handlers and key == "org.openkylin.XRPlayer.desktop")
                and not app.get_boolean('Terminal')
                and app.get_executable() and app.get_filename() and Path(app.get_filename()).name == key):
            yield key, app


def app_name(app):
    return ' '.join(app.get_display_name().split())[:36]


TYPES = {'video': 'video/mp4', 'audio': 'audio/mpeg', 'web': 'x-scheme-handler/https',
         'image': 'image/jpeg', 'pdf': 'application/pdf'}


def application_page(value):
    from gi.repository import Gio, GLib
    if not isinstance(value, dict) or set(value) - {'page', 'type', 'id', 'set'}:
        raise ValueError('unknown catalog action')
    page = value.get('page', 0)
    if type(page) is not int or not 0 <= page < 4096:
        raise ValueError('invalid page')
    apps = dict(applications(handlers="type" in value))
    key = value.get('id')
    category = value.get('type')
    if key is not None and not desktop_id(key):
        raise ValueError('invalid desktop id')
    if category is not None:
        if not isinstance(category, str) or category not in TYPES:
            raise ValueError('invalid handler type')
        mime = TYPES[category]
        candidates = {app.get_id() for app in Gio.AppInfo.get_all_for_type(mime)}
        apps = {k: app for k, app in apps.items() if k in candidates or mime in (app.get_supported_types() or ())}
        if 'set' in value:
            if value['set'] is not True or key not in apps:
                raise ValueError('unsupported association')
            try:
                if not apps[key].set_as_default_for_type(mime):
                    raise ValueError('association rejected')
            except GLib.Error as error:
                raise ValueError('cannot set default') from error
        actual = Gio.AppInfo.get_default_for_type(mime, False)
        default = actual.get_id() if actual else None
        if 'set' in value:
            if key != default:
                raise ValueError('default readback mismatch')
            config = Path(GLib.get_user_config_dir())
            if (config/'xr').is_symlink() and (config/'mimeapps.list').is_file():
                atomic_write(config/'xr/mimeapps.list', (config/'mimeapps.list').read_bytes())
    elif 'set' in value:
        raise ValueError('missing content type')
    elif key:
        app = apps[key]
        result = dict(id=key, name=app_name(app), start=key in preferences()['startup'])
        path = Path(app.get_filename())
        if path.is_relative_to(Path(os.environ.get("XDG_DATA_HOME") or Path.home()/".local/share")):
            result['origin'] = 'user'
        else:
            owner = subprocess.run(['dpkg-query', '-S', '--', str(path)],
                                   capture_output=True, text=True, timeout=4)
            if owner.returncode == 0:
                package = owner.stdout.partition(':')[0]
                if re.fullmatch('[a-z0-9][a-z0-9+.-]+', package):
                    entry = installed([package]).get(package)
                    if entry:
                        result.update(origin='package', version=entry[0], size=entry[1])
        return result
    else:
        default = None
    startup = preferences()['startup']
    ordered = sorted(apps, key=lambda k: (app_name(apps[k]).casefold(), k))
    return dict(count=len(ordered), page=page, default=app_name(actual) if default else None,
                items=[dict(id=k, name=app_name(apps[k]), start=k in startup, selected=k == default)
                       for k in ordered[page*5:page*5+5]])


def storage_categories():
    """One user-requested scan. Do not follow symlinks, mount points or double count links."""
    from gi.repository import GLib
    home = Path.home().resolve()
    seen = set()
    totals = {}
    device = home.stat().st_dev
    deadline = time.monotonic() + 8

    def measure(parent, name):
        if time.monotonic() > deadline:
            raise TimeoutError('storage scan deadline')
        item = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if item.st_dev != device or stat.S_ISLNK(item.st_mode):
            return 0
        if item.st_nlink > 1:
            if item.st_ino in seen:
                return 0
            seen.add(item.st_ino)
        total = item.st_blocks * 512
        if stat.S_ISDIR(item.st_mode):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                with os.scandir(fd) as children:
                    for child in children:
                        total += measure(fd, child.name)
            finally:
                os.close(fd)
        return total

    for name in ('DOWNLOAD', 'MUSIC', 'PICTURES', 'VIDEOS', 'DOCUMENTS'):
        folder = GLib.get_user_special_dir(getattr(GLib.UserDirectory, 'DIRECTORY_' + name))
        if not folder:
            continue
        path = Path(folder)
        if home in path.parents and path.resolve() == path and path.is_dir():
            totals[name] = measure(None, path)
    return totals
