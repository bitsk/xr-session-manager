#!/usr/bin/env python3
"""Inspect or set diagnostic switches; changes apply on the next XR session."""
import argparse
import json
import os
from pathlib import Path
import stat

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--logs', choices=('on', 'off'))
p.add_argument('--raw', choices=('on', 'off'))
a = p.parse_args()
path = Path('/etc/xr/recording.env')
values = {'XR_DIAGNOSTIC_LOGS': '0', 'XR_DIAGNOSTIC_RAW': '0'}
if path.exists():
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise SystemExit('Recording switches must be root-owned and immutable to session users')
    for line in path.read_text().splitlines():
        key, _, value = line.partition('=')
        if key in values and value in ('0','1'): values[key] = value
if a.logs is not None or a.raw is not None:
    if os.geteuid() != 0: raise SystemExit('Changing recording switches requires root')
    for option, key in ((a.logs,'XR_DIAGNOSTIC_LOGS'), (a.raw,'XR_DIAGNOSTIC_RAW')):
        if option is not None: values[key] = '1' if option == 'on' else '0'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(''.join(f'{k}={v}\n' for k,v in values.items()))
    temporary.chmod(0o644); temporary.replace(path)
print(json.dumps({'logs':values['XR_DIAGNOSTIC_LOGS']=='1','raw':values['XR_DIAGNOSTIC_RAW']=='1',
                  'changes_apply':'next XR session', 'scope':'diagnostic streams; lifecycle/error and IIO recovery state retained'}))
