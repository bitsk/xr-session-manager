"""Private native MIX VR shell environment; never changes the global registry."""
import json
import os
import stat
from pathlib import Path
import re
from profile import load as load_profile
from trusted_paths import trusted_opt_path

PROFILE = load_profile(os.environ['QIYU_VR_SESSION_PROFILE']) if os.environ.get('QIYU_VR_SESSION_PROFILE') else {}

PROGRAMS = Path(__file__).resolve().parent
PREFIX = Path(PROFILE.get('prefix', '/opt/mix-vr-shell-controller'))
CURRENT = Path(PROFILE.get('runtime_directory', '/run/mix-vr-shell-controller')) / 'session.json'
UNIT = PROFILE.get('unit', 'a081-mix-vr-shell-controller.service')
TRACKING_UNIT = PROFILE.get('tracking_unit', 'a081-mix-vr-shell-controller-tracking.service')
DESKTOP = PROFILE.get('desktop_unit', 'a081-steamos-desktop.service')
VIEWER = PROFILE.get('viewer_unit', 'a081-remote-view.service')
USER = PROFILE.get('user', 'steamos')
UID = PROFILE.get('uid', 1000)
GID = PROFILE.get('gid', 1000)
SESSION_HOME = Path(PROFILE.get('home', '/home/steamos'))
ROOTFS = PROFILE.get('rootfs_id', 'a081-steamos-arm64')
# SteamVR compares server/client runtime paths as strings. Use the same real
# directory for its registry, overrides, executable paths and library search.
STEAMVR = Path(PROFILE.get('steamvr', '/opt/steamvr')).resolve()
RUNTIME_LIBRARY_PATH = ':'.join(dict.fromkeys(
    [*PROFILE.get('runtime_library_paths', []), str(STEAMVR / 'bin/linuxarm64')]))
UTILITIES = Path(PROFILE.get('utilities', '/opt/mix-steamvr/bin'))
SYSTEM_ICD = PROFILE.get('system_icd', '/usr/share/vulkan/icd.d/freedreno_icd.aarch64.json')
KMS_ICD = PROFILE.get('kms_icd', '/opt/mix-steamvr-turnip/share/vulkan/icd.d/freedreno_icd.aarch64.json')
SCENE = PROFILE.get('scene', {'mode': 'steam'})


def check_driver(directory):
    directory = Path(directory)
    if directory.name != 'monado':
        raise RuntimeError('Expected the selected Monado driver directory')
    if directory == Path('/usr/lib/aarch64-linux-gnu/xr/monado'):
        binary = directory / 'bin/linuxarm64/driver_monado.so'
        info = binary.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('The installed driver must be a root-owned package file')
    else:
        binary = trusted_opt_path(directory / 'bin/linuxarm64/driver_monado.so')
    header = binary.read_bytes()[:20]
    if header[:6] != b'\x7fELF\x02\x01' or header[18:20] != b'\xb7\x00':
        raise RuntimeError('Expected a native AArch64 driver ELF')
    return {'directory': str(directory)}


def selected_driver(directory=None):
    return check_driver(directory or '/usr/lib/aarch64-linux-gnu/xr/monado')



def selected_gamescope():
    """Select an explicit private path, or the system package."""
    choice_path = Path('/etc/mix-vr-shell-gamescope.json')
    binary = Path('/usr/bin/gamescope')
    if os.path.lexists(choice_path):
        info = choice_path.lstat()
        if choice_path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Gamescope choice must be a root-owned immutable file')
        choice = json.loads(choice_path.read_text())
        if (set(choice) != {'format', 'binary'}
                or choice['format'] != 'mix-vr-gamescope-v1'):
            raise RuntimeError('Unexpected Gamescope choice format')
        binary = trusted_opt_path(choice['binary'])
    payload = binary.read_bytes()
    if payload[:6] != b'\x7fELF\x02\x01' or payload[18:20] != b'\xb7\x00':
        raise RuntimeError('Expected a native AArch64 Gamescope ELF')
    return {'binary': str(binary)}


def current():
    info = CURRENT.lstat()
    if CURRENT.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('Expected root-owned session state')
    data = json.loads(CURRENT.read_text())
    if not re.fullmatch(r'vr-shell-[a-zA-Z0-9_-]+', data['trial']):
        raise RuntimeError('Invalid trial name')
    if data['boot_id'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip():
        raise RuntimeError('Session belongs to another boot')
    return data


def diagnostic_recording():
    path = Path('/etc/xr/recording.env')
    values = {'XR_DIAGNOSTIC_LOGS': '0', 'XR_DIAGNOSTIC_RAW': '0'}
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Recording switches must be root-owned')
        for line in path.read_text().splitlines():
            key, _, value = line.partition('=')
            if key in values and value in ('0', '1'): values[key] = value
    return values


def apply_controller_pose_environment(env, data):
    if 'controller_pose_socket' in data:
        env.update(A081_CONTROLLER_POSE_SOCKET=data['controller_pose_socket'],
                   A081_CONTROLLER_POSE_PROFILE='openvr-head-raw-v1')
    else:
        env.pop('A081_CONTROLLER_POSE_SOCKET', None)
        env.pop('A081_CONTROLLER_POSE_PROFILE', None)


def environment(data):
    env = dict(os.environ)
    for name in ('LD_PRELOAD', 'VR_DRIVER_PATH', 'STEAMVR_VRENV', 'VK_ICD_FILENAMES',
                 'LIBGL_DRIVERS_PATH', 'GBM_BACKENDS_PATH', '__EGL_VENDOR_LIBRARY_FILENAMES',
                 'LIBGL_ALWAYS_SOFTWARE', 'gamescope_vr_use_modifiers', 'TU_A081_KMS_DEVICE'):
        env.pop(name, None)
    state = Path(data['directory'])
    env.update({
        'HOME': str(SESSION_HOME), 'VR_OVERRIDE': str(STEAMVR),
        'STEAMVR_TOOLSDIR': str(STEAMVR),
        'VR_PATHREG_OVERRIDE': str(state / 'openvrpaths.vrpath'),
        'VR_CONFIG_PATH': str(state / 'config'), 'VR_LOG_PATH': data.get('runtime_log_directory', str(state / 'logs')),
        'LD_LIBRARY_PATH': RUNTIME_LIBRARY_PATH,
        'VRCOMPOSITOR_LD_LIBRARY_PATH': RUNTIME_LIBRARY_PATH,
        'A081_BRINGUP': '1', 'A081_STEAMVR_EXTENDED': '0',
        'A081_QVR_POSE_PROFILE': 'android-portrait-v1',
        'A081_QVR_TRACKING_SOCKET': data['public_socket'],
        'XRT_COMPOSITOR_SCALE_PERCENTAGE': '100', 'XRT_LOG': 'info' if data.get('diagnostic_recording', {}).get('XR_DIAGNOSTIC_LOGS') == '1' else 'warn',
        'VK_DRIVER_FILES': KMS_ICD,
        'MESA_LOADER_DRIVER_OVERRIDE': 'zink',
        'QT_QPA_PLATFORM': 'xcb', 'XDG_RUNTIME_DIR': '/run/user/' + str(UID),
        'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/' + str(UID) + '/bus',
        'MIX_VR_SHELL_TRIAL': data['trial'],
    })
    if PROFILE.get('display_topology', 'split') == 'split':
        env['TU_A081_KMS_DEVICE'] = data['kms_device']
    env.update(data.get('diagnostic_recording', diagnostic_recording()))
    env['XR_SYSTEM_CONTROLS_COMMAND'] = json.dumps(['/usr/bin/xr-session', 'controls'])
    env.pop('XR_CONTROLLER_MODEL_DIR', None)
    model_directory = PROFILE.get('controller_models_directory')
    if model_directory is None and PROFILE.get('device', {}).get('id', 'a081') == 'a081':
        model_directory = '/usr/share/xr/devices/a081/controllers'
    if model_directory:
        env['XR_CONTROLLER_MODEL_DIR'] = model_directory
    if PROFILE.get('device'):
        env['XR_DEVICE'] = PROFILE['device']['id']
        env['XR_DEVICE_PROFILE'] = PROFILE['_path']
    env['XR_SESSION_CONTROLS_FILE'] = '/run/xr-session/controls.json'
    env['XR_INPUT_STATUS_FILE'] = '/run/user/' + str(UID) + '/xr-input-status.json'
    env['XR_SCENE_CONTROLS_STATUS_FILE'] = '/run/user/' + str(UID) + '/xr-scene-controls.json'
    # Persisted root-owned session data reaches every real vrserver child,
    # including systemd launch; this does not rely on caller shell variables.
    apply_controller_pose_environment(env, data)
    for hand in ('LEFT', 'RIGHT'):
        name = 'A081_CONTROLLER_RENDER_MODEL_' + hand
        env.pop(name, None)
        model = PROFILE.get('controller_render_models', {}).get(hand.lower())
        if model:
            env[name] = model
    # load_profile restricts this namespace to graphics choices. Session paths,
    # account identity and real tracking endpoint metadata cannot be replaced.
    env.pop('QIYU_TRACKING_RECOVERY_DISPLAY_GUARD', None)
    if PROFILE.get('tracking_recovery_display_guard'):
        env['QIYU_TRACKING_RECOVERY_DISPLAY_GUARD'] = '1'
    env.pop('XR_HAND_STATE_SOCKET', None)
    env.pop('XR_SHELL_INPUT_MODE', None)
    hand = PROFILE.get('hand_tracking', {})
    if hand.get('enabled') and hand.get('runtime_input', True):
        env['XR_HAND_STATE_SOCKET'] = hand['state_socket']
    env.update(PROFILE.get('runtime_environment', {}))
    return env
