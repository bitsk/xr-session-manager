# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings and package transactions for the managed xros profile."""
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
from xr_zhiwei_host import LocalHost, inventory

# Only catalog routes. A client cannot redirect an existing key to a different URL.
PROVIDERS = {
    'deepseek-official': ('DeepSeek', 'deepseek.key', ['deepseek-flash', 'deepseek-v4-pro']),
    'openai': ('OpenAI', 'openai.key', ['gpt-4.1-mini', 'gpt-4.1', 'gpt-5-mini']),
    'anthropic': ('Anthropic', 'anthropic.key', ['claude-haiku-4-5', 'claude-sonnet-4-6']),
}
SELECTION = 'xr-zhiwei.json'
PACKAGE = 'xr-dsh-runtime'


def valid_model(provider, model):
    return (
        provider in PROVIDERS
        and isinstance(model, str)
        and not model.startswith(('sk-', 'key-', 'token-'))
        and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,79}', model)
        and not any(model in row[2] for key, row in PROVIDERS.items() if key != provider)
    )


def selection(directory):
    try:
        value = json.loads((directory / SELECTION).read_text())
    except FileNotFoundError:
        provider = next(iter(PROVIDERS))
        return provider, PROVIDERS[provider][2][0]
    provider, model = value['provider'], value['model']
    if not valid_model(provider, model):
        raise ValueError('unknown model')
    return provider, model


def write_private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def installed(package=PACKAGE):
    query = subprocess.run(
        ['dpkg-query', '-W', '-f=${db:Status-Status} ${Version} ${Architecture}', package],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if query.returncode == 1:
        return None, None
    query.check_returncode()
    status, version, arch = query.stdout.split()
    return (version, arch) if status == 'installed' else (None, None)


class RuntimeUpdate:
    """Keep package I/O and interactive Polkit authorization off the broker loop."""

    def __init__(self):
        current = installed()[0]
        self.state = {'status': 'idle' if current else 'missing', 'current': current}
        self.lock = threading.Lock()

    def start(self, version=None):
        with self.lock:
            if self.state['status'] in ('checking', 'installing'):
                raise ValueError('transaction in progress')
            if version is not None and (
                self.state['status'] != 'available' or version != self.state['candidate']
            ):
                raise ValueError('check the candidate first')
            self.state = dict(
                status='installing' if version else 'checking',
                current=self.state['current'],
                candidate=version,
            )
            threading.Thread(target=self.run, args=(version,), daemon=True).start()

    def run(self, version):
        current = self.state['current']
        result = {'status': 'failed'}
        guard = None
        try:
            current, arch = installed()
            if current is None:
                result['status'] = 'missing'
                return
            import gi

            try:
                gi.require_version('PackageKitGlib', '1.0')
            except ValueError:
                result['status'] = 'service_error'
                return
            from gi.repository import PackageKitGlib as Pk, GLib

            client = Pk.Client()
            client.set_interactive(True)

            def transact(method, *args):
                # PackageKit flags are bitfields indexed by enum, not enum values.
                def progress(item, change, _data):
                    if change == Pk.ProgressType.PERCENTAGE:
                        with self.lock:
                            self.state = dict(self.state, percent=item.get_percentage())

                reply = method(*args, None, progress, None)
                if reply.get_exit_code() != Pk.ExitEnum.SUCCESS:
                    raise ValueError('package transaction rejected')
                return reply

            try:
                transact(client.refresh_cache, True)
                updates = transact(client.get_updates, 1 << Pk.FilterEnum.ARCH)
                package = next(
                    (
                        p
                        for p in updates.get_package_array()
                        if p.get_name() == PACKAGE and p.get_arch() == arch
                    ),
                    None,
                )
                if package is None:
                    result['status'] = 'changed' if version else 'no_update'
                    return
                candidate = package.get_version()
                if not re.fullmatch(
                    r'0\.2\.(?:[2-9]|[1-9]\d+)(?:~rc\.\d+)?(?:[+-][a-zA-Z0-9.+~-]+)?', candidate
                ):
                    result['status'] = 'unsupported'
                    return
                subprocess.run(['dpkg', '--compare-versions', candidate, 'gt', current], check=True)
                if version is None:
                    result = dict(status='available', candidate=candidate)
                    return
                if candidate != version:
                    result['status'] = 'changed'
                    return
                guard = os.open('/usr/share/xr-agent-dsh', os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    result['status'] = 'busy'
                    return
                transact(client.update_packages, 1 << Pk.TransactionFlagEnum.ONLY_TRUSTED, [package.get_id()])
                current, _ = installed()
                if current != version:
                    raise ValueError('installed package differs')
                with tempfile.TemporaryDirectory(dir=os.environ['XDG_RUNTIME_DIR']) as tmp:
                    home = os.path.join(tmp, 'profile')
                    subprocess.run(
                        [
                            '/usr/bin/node',
                            '/usr/share/xr-agent-dsh/tools/prepare-profile.mjs',
                            home,
                            '/usr/bin/dsh',
                        ],
                        check=True,
                        capture_output=True,
                        timeout=15,
                    )
                    subprocess.run(
                        ['/usr/bin/dsh', '--profile', 'xros', '--dump-config'],
                        cwd=tmp,
                        env={'PATH': '/usr/bin:/bin', 'HOME': tmp, 'DSH_HOME': home},
                        check=True,
                        capture_output=True,
                        timeout=20,
                    )
                result['status'] = 'updated'
            except GLib.Error:
                result['status'] = 'service_error'
        except ImportError:
            result['status'] = 'service_error'
        except (TypeError, ValueError, OSError, subprocess.SubprocessError, KeyError):
            result['status'] = 'failed'
        finally:
            if guard is not None:
                os.close(guard)
            with self.lock:
                self.state = dict(result, current=current)


class Zhiwei:
    def __init__(self):
        config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
        self.store = config / 'credstore.encrypted'
        self.preferences = config / 'credstore'
        self.update = RuntimeUpdate()
        self.zhiwei_version = installed('xr-agent-dsh')[0]
        self.probe = {'status': 'idle'}
        self.host = LocalHost()
        self.session = None

    def discover(self, probe):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.settimeout(15)
                peer.connect(str(Path(os.environ['XDG_RUNTIME_DIR']) / 'xr-cognitive/xr-agent-dsh.sock'))
                peer.sendall(json.dumps(dict(op='models', provider=probe['provider'])).encode() + b'\n')
                peer.shutdown(socket.SHUT_WR)
                with peer.makefile('rb') as stream:
                    models = json.loads(stream.readline(16384))['models']
            if (
                not isinstance(models, list)
                or not models
                or any(not valid_model(probe['provider'], m) for m in models)
            ):
                raise ValueError('empty catalog')
            result = dict(status='connected', models=models, provider=probe['provider'])
        except (OSError, ValueError, KeyError, TypeError):
            result = dict(status='failed', provider=probe['provider'])
        if self.probe is probe:
            self.probe = result

    def task(self, request):
        channel = {}
        if (
            isinstance(request, dict)
            and request.get('op') == 'start'
            and request.get('engine', 'dsh') == 'dsh'
        ):
            if self.update.state['status'] == 'installing':
                raise ValueError('DSH is updating')
            provider, model = self.session or selection(self.preferences)
            channel = dict(provider=provider, model=model)
        return self.host.dispatch(request, channel)

    def dispatch(self, value):
        if not isinstance(value, dict):
            raise ValueError('operation required')
        op = value.get('op')
        if op == 'save' and set(value) <= {'op', 'provider', 'model', 'api_key', 'scope'}:
            provider, model = value['provider'], value['model']
            name = PROVIDERS[provider][1]
            if not valid_model(provider, model) or value.get('scope', 'default') not in (
                'session',
                'default',
            ):
                raise ValueError('unknown model')
            if 'api_key' in value:
                key = value['api_key']
                if not isinstance(key, str) or not re.fullmatch(r'[!-~]{1,4096}', key):
                    raise ValueError('invalid key')
                encrypted = subprocess.run(
                    ['systemd-creds', '--user', '--name=' + name, 'encrypt', '-', '-'],
                    input=key.encode(),
                    capture_output=True,
                    check=True,
                    timeout=8,
                )
                if not encrypted.stdout:
                    raise ValueError('credential encryption failed')
                write_private(self.store / name, encrypted.stdout)
                self.probe = {'status': 'idle'}
            if value.get('scope') == 'session':
                self.session = (provider, model)
            else:
                write_private(
                    self.preferences / SELECTION, json.dumps(dict(provider=provider, model=model)).encode()
                )
                self.session = None
        elif value == {'op': 'use_default'}:
            self.session = None
        elif op == 'clear' and set(value) == {'op', 'provider'}:
            (self.store / PROVIDERS[value['provider']][1]).unlink(missing_ok=True)
            self.probe = {'status': 'idle'}
        elif op == 'probe' and set(value) == {'op', 'provider'}:
            provider = value['provider']
            if self.probe['status'] == 'checking' or not (self.store / PROVIDERS[provider][1]).is_file():
                raise ValueError('check unavailable')
            self.probe = dict(status='checking', provider=provider)
            threading.Thread(target=self.discover, args=(self.probe,), daemon=True).start()
        elif value == {'op': 'engines'}:
            self.host.probe()
        elif value == {'op': 'check'}:
            self.update.start()
        elif op == 'install' and set(value) == {'op', 'version'} and isinstance(value['version'], str):
            if any(t.engine == 'dsh' and t.finished is None for t in self.host.tasks.values()):
                raise ValueError('active DSH task')
            self.update.start(value['version'])
        elif value != {'op': 'status'}:
            raise ValueError('unknown operation')
        default = selection(self.preferences)
        provider, model = self.session or default
        providers = [
            dict(
                id=i,
                name=label,
                models=models + ([model] if i == provider and model not in models else []),
                configured=(self.store / filename).is_file(),
            )
            for i, (label, filename, models) in PROVIDERS.items()
        ]
        probe = self.probe
        for row in providers:
            if row['id'] == probe.get('provider'):
                row['models'] += [m for m in probe.get('models', []) if m not in row['models']]
        return dict(
            provider=provider,
            model=model,
            providers=providers,
            runtime=self.update.state,
            probe=probe,
            zhiwei_version=self.zhiwei_version,
            host='local',
            engine='dsh',
            engines=inventory(self.host.engines),
            scope='session' if self.session else 'default',
            default=dict(provider=default[0], model=default[1]),
        )
