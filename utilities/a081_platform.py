# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared identity selection for the existing A081 permission/cleanup helpers."""
import json
import os
from pathlib import Path
import platform
import pwd
import re
import stat
import sys


ROOTS = {
    'a081-steamos-arm64': {'user': 'steamos', 'desktop_unit': 'a081-steamos-desktop.service'},
    'a081-openkylin-3.0-arm64': {'user': 'mix', 'desktop_unit': 'lightdm.service'},
}


def identity():
    profile_path = os.environ.get('QIYU_VR_SESSION_PROFILE')
    if profile_path:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from profile import load
        from device_profile import require_device
        profile = load(profile_path)
        require_device(profile)
        selected = {key: profile[key] for key in
                    ('user', 'desktop_unit', 'utilities', 'uid', 'gid', 'rootfs_id')}
    else:
        if os.geteuid() != 0 or platform.machine() != 'aarch64':
            raise RuntimeError('Run as root on the native installation')
        if b'A081' not in Path('/proc/device-tree/model').read_bytes():
            raise RuntimeError('Non-MIX hardware requires an explicit session profile')
        marker = Path('/etc/a081-rootfs-id').read_text().strip()
        if marker not in ROOTS:
            raise RuntimeError('Unsupported legacy rootfs')
        selected = dict(ROOTS[marker], uid=1000, gid=1000, rootfs_id=marker,
                        utilities='/opt/mix-steamvr/bin')
    if not re.fullmatch('[a-z_][a-z0-9_-]*', selected['user']):
        raise RuntimeError('Invalid graphics user')
    user = pwd.getpwnam(selected['user'])
    if (user.pw_uid, user.pw_gid) != (1000, 1000):
        raise RuntimeError('Expected the selected graphics account at UID/GID 1000')
    if not re.fullmatch('[A-Za-z0-9_.@-]+[.]service', selected['desktop_unit']):
        raise RuntimeError('Invalid maintenance desktop service')
    if (not selected['utilities'].startswith('/') or
            any(c.isspace() for c in selected['utilities']) or
            '..' in Path(selected['utilities']).parts):
        raise RuntimeError('Expected an absolute utilities directory')
    return selected
