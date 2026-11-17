#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a new profile and private asset capsule from installed packages.

Does not start/stop services, select a boot target, or write a boot partition.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from device_profile import validate_device
from profile import load, validate_sdsp_listener


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--capsule', type=Path)
    parser.add_argument('--root', type=Path, default=Path('/'))
    parser.add_argument('--sdsp-listener-unit')
    parser.add_argument('--sdsp-registry-root')
    parser.add_argument('--update-profile', action='store_true',
                        help='Only migrate the selected installed profile in place; do not copy assets')
    args = parser.parse_args()
    root = args.root.resolve()

    def inside(path):
        value = Path(path)
        if not value.is_absolute() or '..' in value.parts:
            raise ValueError('Expected an absolute target-root path')
        selected = root / value.relative_to('/')
        if root != Path('/') and not selected.resolve().is_relative_to(root):
            raise ValueError('Target-root symlink escapes the staging directory')
        return selected

    profile = json.loads(args.profile.read_text())
    if bool(args.sdsp_listener_unit) != bool(args.sdsp_registry_root):
        parser.error('Specify both the identified SDSP service and its existing registry root')
    if args.sdsp_listener_unit:
        profile['sdsp_listener'] = {'unit': args.sdsp_listener_unit, 'root': args.sdsp_registry_root}
    # Legacy profiles need an explicit deployment choice. Never infer service
    # ownership from an example or silently generate an unusable new profile.
    validate_sdsp_listener(profile)
    validate_device(profile)
    if args.update_profile:
        if args.output or args.capsule:
            parser.error('--update-profile does not create a new profile or capsule')
        path = args.profile
        info = path.lstat()
        if (not path.is_absolute() or not path.resolve().is_relative_to(root) or
                not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
            raise ValueError('Profile migration requires its existing root-owned immutable file')
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent,
                                             prefix='.' + path.name + '.', delete=False) as output:
                temporary = Path(output.name)
                os.fchown(output.fileno(), info.st_uid, info.st_gid)
                os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode))
                output.write(json.dumps(profile, indent=2) + '\n')
            load(temporary)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print(json.dumps(dict(profile=str(path), profile_updated=True,
                              assets_changed=False, boot_selection_changed=False)))
        return
    if args.output is None or args.capsule is None:
        parser.error('New installations require --output and --capsule')
    def remap(value):
        if isinstance(value, str):
            value = value.replace('/opt/mix-native-interop/share/vulkan/icd.d/native-freedreno.json',
                                  '/usr/lib/aarch64-linux-gnu/xr-mesa/icd.d/freedreno_icd.aarch64.json')
            value = value.replace('/opt/mix-steamvr-turnip/share/vulkan/icd.d/freedreno_icd.aarch64.json',
                                  '/usr/lib/aarch64-linux-gnu/xr-mesa/icd.d/freedreno_icd.aarch64.json')
            return value.replace('/opt/mix-native-interop', '/usr/lib/aarch64-linux-gnu/xr/native-interop').replace(
                '/opt/mix-steamvr-turnip/lib', '/usr/lib/aarch64-linux-gnu/xr-mesa')
        if isinstance(value, list):return [remap(v) for v in value]
        if isinstance(value, dict):return {k:remap(v) for k,v in value.items()}
        return value
    profile = remap(profile)
    output = inside(args.output)
    capsule = inside(args.capsule)
    if output.exists() or capsule.exists():
        parser.error('Choose new profile and capsule paths; existing deployments remain intact')
    if not str(args.capsule).startswith('/opt/'):
        parser.error('The private asset capsule must remain below /opt')
    original_prefix = profile['prefix']
    original = inside(original_prefix)
    library = Path('/usr/lib/aarch64-linux-gnu/xr')
    required = {
        'tracking/a081-qvr-stock-live-stream': library / 'head-tracking/a081-qvr-stock-live-stream',
        'tracking/liba081-qvr-client-live-stream.so': library / 'head-tracking/liba081-qvr-client-live-stream.so',
        'tracking/a081-tracking-observe': Path('/usr/bin/xr-head-observe'),
        'tracking/hexagonrpcd-a081': Path('/usr/bin/xr-hexagonrpcd'),
        'controller-sdk-pose': library / 'controller/controller-sdk-pose',
        'controller-radio': Path('/usr/bin/xr-controller-radio'),
        'controller-observe': Path('/usr/bin/xr-controller-observe'),
        'liba081-sdk-log.so': library / 'controller/liba081-sdk-log.so',
        'controller-dsp/libcdsprpc.so': library / 'controller/libcdsprpc.so',
        'controller-dsp/libcdsprpc_system.so': library / 'controller/libcdsprpc_system.so',
        'controller-dsp/liba081-snpe-runtime.so': library / 'controller/liba081-snpe-runtime.so',
    }
    if profile.get('controller_transport', {}).get('type') == 'uart':
        required.pop('controller-radio')
        required['controller-uart'] = Path('/usr/bin/xr-controller-uart')
    installed_controller = {name for name, path in required.items()
                            if path.is_relative_to(library / 'controller')}
    forbidden = {'.py', '.pyc', '.sh', '.c', '.cc', '.cpp', '.h', '.hpp', '.patch'}

    def excluded(relative):
        relative = Path(relative)
        return (relative.parts[0] == 'monado' or 'runs' in relative.parts or
                '__pycache__' in relative.parts or relative.suffix in forbidden or
                str(relative) in ('manifest.json', 'SHA256SUMS') or str(relative) in required)

    def relocate(value):
        if isinstance(value, str):
            return value.replace(original_prefix + '/', str(args.capsule) + '/')
        if isinstance(value, list): return [relocate(v) for v in value]
        if isinstance(value, dict): return {k:relocate(v) for k,v in value.items()}
        return value
    original_plan = profile.get('controller_plan')
    listener = profile['sdsp_listener']
    profile = relocate(profile)
    # This root belongs to the resident service, not the copied asset capsule.
    profile['sdsp_listener'] = listener
    for key in ('_path', '_sha256'): profile.pop(key, None)
    # Runtime data and external libraries are imported as files. Executable
    # project scripts always come from the installed session package.
    capsule.mkdir(parents=True)
    for source in original.rglob('*'):
        relative = source.relative_to(original)
        if excluded(relative):
            continue
        if source.is_file() and not source.is_symlink():
            target = capsule / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    imported = {}
    for relative, installed in required.items():
        source = inside(installed)
        if not source.is_file():
            raise FileNotFoundError('Install the owning component first: ' + str(installed))
        if relative not in installed_controller:
            target = capsule / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        imported[relative] = dict(installed=str(installed))
    driver = library / 'monado'
    binary = inside(driver / 'bin/linuxarm64/driver_monado.so')
    if not binary.is_file():
        raise FileNotFoundError('Install xr-monado-steamvr-driver first')
    for field in ('driver_directory', 'driver_sha256', 'head_tracking_plugin_sha256'):
        profile.pop(field, None)
    profile.update(prefix=str(args.capsule),
                   head_tracking_plugin=str(library / 'head-tracking/liba081-qvr-client-live-stream.so'),
                   utilities='/usr/lib/xr/session-manager/utilities')
    scene = profile.get('scene', {})
    if scene.get('mode') == 'command':
        argv = scene.get('argv', [])
        if argv and Path(argv[0]).name == 'xr-shell-session':
            argv[0] = '/usr/bin/xr-shell-session'
            if '--prefix' in argv:
                argv[argv.index('--prefix') + 1] = '/usr'
            else:
                argv.extend(['--prefix', '/usr'])
    plan_name = profile.get('controller_plan')
    if plan_name:
        plan = relocate(json.loads(inside(original_plan).read_text()))
        argv = plan['producer_argv']
        launcher = Path('/usr/lib/xr/session-manager/run-sdk-worker.sh')
        argv[0] = str(launcher)
        plan.pop('producer_executable_sha256', None)
        if '--worker' in argv:
            worker_index = argv.index('--worker') + 1
            worker = library / 'controller/controller-sdk-pose'
            installed = inside(worker)
            if not installed.is_file():
                raise FileNotFoundError('Install xr-controller-worker-bionic first')
            argv[worker_index] = str(worker)
            if '--worker-sha256' in argv:
                index = argv.index('--worker-sha256')
                del argv[index:index + 2]
            imported['controller-sdk-pose'] = dict(installed=str(worker))
        if plan.get('radio_argv'):
            plan['radio_argv'][0] = ('/usr/bin/xr-controller-uart'
                                     if profile.get('controller_transport', {}).get('type') == 'uart'
                                     else '/usr/bin/xr-controller-radio')
            plan.pop('radio_executable_sha256', None)
        destination = output.with_suffix('.controller.json')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(plan, indent=2) + '\n')
        profile['controller_plan'] = '/' + str(destination.relative_to(root))
    manifest = {'installed_components': imported,
                'files': sorted(str(p.relative_to(capsule)) for p in capsule.rglob('*') if p.is_file())}
    (capsule / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(profile, indent=2) + '\n')
    print(json.dumps(dict(profile=str(args.output), capsule=str(args.capsule),
                          services_changed=False, partitions_written=False)))


if __name__ == '__main__':
    main()
