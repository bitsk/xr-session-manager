# SPDX-License-Identifier: GPL-3.0-or-later
"""System-owned activation and health of the XROS OpenXR passthrough provider."""
import json
import os
from pathlib import Path
import stat
import time

LAYER = 'XR_APILAYER_XROS_passthrough'
DIRECTORY = Path('/usr/lib/aarch64-linux-gnu/xr/passthrough')


def validate(profile):
    choice = profile.get('passthrough')
    if choice is None:
        return
    if not isinstance(choice, dict) or set(choice) - {'config', 'reader_gid'} or 'config' not in choice:
        raise ValueError('Passthrough requires an explicit calibration config')
    if 'reader_gid' in choice:
        gid = choice['reader_gid']
        if type(gid) is not int or not 0 < gid < 0xffffffff:
            raise ValueError('Passthrough reader group must be an explicit non-root GID')
    path = Path(choice['config'])
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Passthrough calibration path must be absolute')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('Passthrough calibration must be a root-owned immutable regular file')
    payload = path.read_bytes()
    config = json.loads(payload)
    if (config.get('schema') != 'org.openkylin.xr.passthrough' or config.get('version') != 2
            or config.get('directory') != '/run/qiyu-passthrough'
            or config.get('source_size') not in ([1928, 1088], [1728, 1728])):
        raise ValueError('Expected the system-owned QSP1 stereo snapshot configuration')


def token(session):
    return session['boot_id'] + ':' + session['trial']


def status_path(profile, session):
    return Path('/run/user') / str(profile['uid']) / ('xros-passthrough-' + session['trial'] + '.json')


def scene_environment(profile, session, environment):
    # Do not inherit a different scene/device's camera binding.
    for key in ('XROS_PASSTHROUGH_CONFIG', 'XR_RUNTIME_PASSTHROUGH_STATUS_FILE', 'XROS_SESSION_TOKEN'):
        environment.pop(key, None)
    layers = [v for v in environment.get('XR_ENABLE_API_LAYERS', '').split(os.pathsep) if v and v != LAYER]
    if layers:
        environment['XR_ENABLE_API_LAYERS'] = os.pathsep.join(layers)
    else:
        environment.pop('XR_ENABLE_API_LAYERS', None)
    if not profile.get('passthrough'):
        return
    validate(profile)
    for path in (DIRECTORY / 'libxros-passthrough.so', DIRECTORY / 'explicit.d/layer.json'):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Install the xr-runtime-passthrough package before enabling passthrough')
    def prepend(key, value):
        values = environment.get(key, '').split(os.pathsep)
        environment[key] = os.pathsep.join([value, *(v for v in values if v and v != value)])
    prepend('XR_API_LAYER_PATH', str(DIRECTORY / 'explicit.d'))
    prepend('XR_ENABLE_API_LAYERS', LAYER)
    environment['XROS_PASSTHROUGH_CONFIG'] = profile['passthrough']['config']
    environment['XROS_SESSION_TOKEN'] = token(session)
    environment['XR_RUNTIME_PASSTHROUGH_STATUS_FILE'] = str(status_path(profile, session))


def producer_environment(profile):
    if not profile.get('passthrough'):
        return {}
    validate(profile)
    config = json.loads(Path(profile['passthrough']['config']).read_text())
    gid = profile['passthrough'].get('reader_gid', profile['gid'])
    return {'A081_PASSTHROUGH': '1', 'A081_PASSTHROUGH_READER_GID': str(gid),
            'A081_PASSTHROUGH_SIZE': 'x'.join(map(str, config['source_size']))}


def read_status(profile, session):
    """Telemetry is unprivileged; it never grants camera ownership or permissions."""
    if not profile.get('passthrough'):
        return None
    try:
        path = status_path(profile, session)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != profile['uid'] or info.st_size > 16384:
                return None
            value = json.loads(source.read(16385))
        age = time.monotonic_ns() - value['reported_monotonic_ns']
        if (value.get('schema') == 1 and value.get('provider') == 'xros-openxr-passthrough'
                and value.get('session_token') == token(session) and 0 <= age < 2_000_000_000):
            return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None
