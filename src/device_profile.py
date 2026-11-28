# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit board identity and capture resources; legacy defaults belong to MIX."""
import os
from pathlib import Path
import re

LEGACY_KERNELS = ('7.3.0-qiyu-mix-steamos', '7.3.0-qiyu-mix-steamos-qcft-pair',
    '7.3.0-qiyu-mix-steamos-venus', '7.3.0-qiyu-mix-steamos-preempt',
    '7.3.0-qiyu-mix-steamos-perf', '7.3.0-qiyu-mix-xr2-cameras+',
    '7.3.0-qiyu-mix-xr2-optics+', '7.3.0-qiyu-mix-usb-pd5v',
    '7.3.0-qiyu-mix-scheduling')


def ordinary_path(value, prefix='/'):
    return (isinstance(value, str) and value.startswith(prefix) and
            '..' not in Path(value).parts and not any(c.isspace() for c in value) and
            '\0' not in value and Path(value).is_absolute())


def validate_device(profile):
    device = profile.get('device')
    if device is None:
        if not profile.get('rootfs_id', 'a081-steamos-arm64').startswith('a081-'):
            raise ValueError('Non-MIX sessions require an explicit device profile')
        return
    if not isinstance(device, dict) or device.get('id') not in ('a081', 'vr700'):
        raise ValueError('Unsupported session device')
    model = device['id']
    if device.get('compatible') != 'iqiyi,' + model:
        raise ValueError('Device compatible must identify the selected board')
    marker = '/etc/xr-rootfs-id' if model == 'vr700' else '/etc/a081-rootfs-id'
    if device.get('rootfs_marker') != marker:
        raise ValueError('Device requires its own rootfs marker')
    if model == 'vr700' and profile.get('rootfs_id') != 'vr700-openkylin-3.0-arm64':
        raise ValueError('Unexpected VR700 installed root')
    kernels = device.get('kernel_releases')
    if not isinstance(kernels, list) or not kernels or any(
            not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_.+-]+', v) for v in kernels):
        raise ValueError('Explicit built kernel releases required')
    if device.get('firmware_root') != '/usr/lib/firmware/xr/' + model:
        raise ValueError('Device-specific firmware namespace required')
    rig = device.get('camera_rig', {})
    if not isinstance(rig, dict) or rig.get('camss') != 'ac6a000.camss':
        raise ValueError('Explicit CAMSS identity required')
    synchronization = rig.get('synchronization')
    if synchronization not in ('external-fsin', 'free-running', 'sensor-master'):
        raise ValueError('Explicit camera synchronization mode required')
    if synchronization == 'sensor-master':
        # VR700 CamX selects sensor 2's master settings; this candidate uses
        # the matching shipped OV7251 slave table for the other slots. It is
        # an opt-in wiring candidate, not proof of optical synchronization.
        if model != 'vr700' or type(rig.get('master_slot')) is not int or rig['master_slot'] != 2:
            raise ValueError('Sensor-master candidate requires VR700 master slot 2')
    elif 'master_slot' in rig:
        raise ValueError('A master slot requires sensor-master synchronization')
    gpio_fields = ('gpio_chip', 'gpio_label', 'active_gpio', 'fsin_gpio')
    if synchronization == 'external-fsin':
        if (not re.fullmatch(r'/dev/gpiochip[0-9]+', rig.get('gpio_chip', '')) or
                rig.get('gpio_label') != 'f100000.pinctrl'):
            raise ValueError('Explicit GPIO controller identity required')
        pins = [rig.get('active_gpio'), rig.get('fsin_gpio')]
        if any(type(v) is not int or not 0 <= v < 180 for v in pins) or len(set(pins)) != 2:
            raise ValueError('Distinct camera-active and FSIN GPIOs required')
    elif any(key in rig for key in gpio_fields):
        raise ValueError('Only external-FSIN cameras may select control GPIOs')
    transport = profile.get('controller_transport', {})
    if not isinstance(transport, dict) or transport.get('type') not in ('nordic-spi', 'uart'):
        raise ValueError('Explicit controller transport required')
    if model == 'vr700' and transport['type'] != 'uart':
        raise ValueError('VR700 requires its UART controller transport')
    if transport['type'] == 'uart':
        if (not re.fullmatch(r'/dev/tty[A-Za-z0-9]+', transport.get('device', '')) or
                type(transport.get('baud')) is not int or not 9600 <= transport['baud'] <= 12000000):
            raise ValueError('UART requires an explicit device and baud rate')
        if (transport.get('data_bits'), transport.get('parity'), transport.get('stop_bits'),
                transport.get('flow_control')) != (8, 'none', 1, 'rtscts'):
            raise ValueError('VR700 UART transport requires 8N1 and RTS/CTS')
        if any(key.startswith('nordic_') for key in rig):
            raise ValueError('UART camera profile must not select Nordic resources')
    elif (not re.fullmatch(r'/sys/bus/spi/devices/spi[0-9]+[.][0-9]+', rig.get('nordic_device', '')) or
          not re.fullmatch(r'/sys/bus/spi/drivers/[A-Za-z0-9_-]+', rig.get('nordic_driver', ''))):
        raise ValueError('Explicit Nordic device and driver required')
    slots = rig.get('slots')
    if not isinstance(slots, list) or len(slots) != 4:
        raise ValueError('Exactly four OV7251 slots required')
    for i, slot in enumerate(slots):
        if not isinstance(slot, dict) or slot.get('id') != i or slot.get('sensor') != 'ov7251':
            raise ValueError('Ordered, identified OV7251 slots required')
        for field in ('phy', 'csid', 'vfe'):
            if type(slot.get(field)) is not int or not 0 <= slot[field] < 6:
                raise ValueError('Invalid camera route: ' + field)
        for field in ('horizontal_flip', 'vertical_flip'):
            if type(slot.get(field)) is not int or slot[field] not in (0, 1):
                raise ValueError('Explicit sensor orientation required')
    for field in ('phy', 'csid', 'vfe'):
        if len({s[field] for s in slots}) != 4:
            raise ValueError('Camera routes must not share ' + field)
    if model == 'vr700' and (any(s['vfe'] >= 4 or s['csid'] >= 4 for s in slots)
                             or rig.get('rgb_passthrough') is not False):
        raise ValueError('VR700 uses four physical VFE/CSID instances and no RGB path')
    head = profile.get('head_tracking')
    if model == 'vr700' or head is not None:
        if not isinstance(head, dict) or head.get('cvp_mode') not in ('stock', 'disabled'):
            raise ValueError('Explicit head tracker XML selection required')
        if head.get('startup_ae', '') not in ('', 'stock-ov7251'):
            raise ValueError('Unsupported head camera startup exposure policy')
        if model == 'vr700':
            # Both variants select branches in the identical shipped tracker.
            config_hashes = {
                'stock': 'aeef461d9ac5b191f0d2c3e83de3a5d45f305b0f7286c8fc4c5bcecb3b612db9',
                'disabled': 'f67e7189447212a13b82bb18cc14161221e84d1f36eece205eed6a61ed9be276',
            }
            if head.get('config_sha256') != config_hashes[head['cvp_mode']]:
                raise ValueError('VR700 requires the exact selected tracker configuration digest')
        for key in ('config', 'calibration'):
            if not ordinary_path(head.get(key)):
                raise ValueError('Head tracker XML requires an absolute path')
            if model == 'vr700' and not re.fullmatch(r'[0-9a-f]{64}', head.get(key + '_sha256', '')):
                raise ValueError('VR700 requires its private profile XML digests')
    if not ordinary_path(profile.get('steamvr_settings')):
        raise ValueError('Explicit native runtime settings file required')
    models = profile.get('controller_models_directory')
    if (model == 'vr700' and not ordinary_path(models)) or (models is not None and not ordinary_path(models)):
        raise ValueError('Controller models require an explicit directory')


def camera_rig(profile):
    if profile.get('device'):
        return profile['device']['camera_rig']
    return dict(camss='ac6a000.camss', synchronization='external-fsin', gpio_chip='/dev/gpiochip3',
        gpio_label='f100000.pinctrl', active_gpio=15, fsin_gpio=144,
        nordic_device='/sys/bus/spi/devices/spi3.0',
        nordic_driver='/sys/bus/spi/drivers/a081-nordic', rgb_passthrough=True,
        slots=[dict(id=i, phy=phy, csid=i, vfe=i, sensor='ov7251',
                    horizontal_flip=0 if i == 2 else 1, vertical_flip=0 if i == 2 else 1)
               for i, phy in enumerate((5, 4, 2, 3))])


def require_device(profile):
    validate_device(profile)
    if os.geteuid() != 0 or os.uname().machine != 'aarch64':
        raise RuntimeError('Native ARM64 session coordination requires root')
    device = profile.get('device')
    marker = Path(device['rootfs_marker'] if device else '/etc/a081-rootfs-id')
    if marker.read_text().strip() != profile.get('rootfs_id', 'a081-steamos-arm64'):
        raise RuntimeError('Installed root does not match the selected device profile')
    releases = device['kernel_releases'] if device else LEGACY_KERNELS
    if os.uname().release not in releases:
        raise RuntimeError('Kernel release is not selected by this device profile')
    if device:
        compatible = Path('/proc/device-tree/compatible').read_bytes().split(b'\0')
        if device['compatible'].encode() not in compatible:
            raise RuntimeError('Device-tree compatible does not match the selected board')
    elif b'A081' not in Path('/proc/device-tree/model').read_bytes():
        raise RuntimeError('Legacy profile requires MIX hardware')
