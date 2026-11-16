# SPDX-License-Identifier: GPL-3.0-or-later
"""Pause explicit sensor consumers and hand off the one SDSP listener."""
from pathlib import Path
import subprocess
import time


def _masked(unit, base='/run/systemd/system'):
    path = Path(base) / unit
    return path.is_symlink() and str(path.readlink()) == '/dev/null'


def _state(unit):
    output = subprocess.check_output(['systemctl', 'show', unit, '--no-pager',
        '--property=ActiveState,LoadState,UnitFileState,ControlGroup,DropInPaths'], text=True, timeout=10)
    state = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
    if state.get('LoadState') not in ('loaded', 'masked'):
        raise RuntimeError('Configured sensor consumer is not installed: ' + unit)
    enabled = subprocess.run(['systemctl', 'is-enabled', unit], text=True,
                             capture_output=True, timeout=10)
    state.update(enabled=enabled.stdout.strip(), runtime_mask=_masked(unit),
                 persistent_mask=_masked(unit, '/etc/systemd/system'))
    return state


def _run(*arguments):
    subprocess.run(['systemctl', *arguments], check=True, timeout=25)


def sdsp_owners(proc=Path('/proc')):
    """Find device owners by open FD, never by the daemon's executable name."""
    owners = []
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            fds = []
            for fd in (process / 'fd').iterdir():
                try:
                    target = str(fd.readlink())
                except FileNotFoundError:
                    continue
                if target in ('/dev/fastrpc-sdsp', '/dev/fastrpc-sdsp-secure'):
                    fds.append(fd.name)
            if fds:
                groups = [line.split(':', 2)[2] for line in (process / 'cgroup').read_text().splitlines()]
                argv = (process / 'cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
                owners.append(dict(pid=int(process.name), fds=fds, cgroups=groups, argv=argv))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return owners


def _listener_owners(listener, group, owners):
    for owner in owners:
        argv = owner['argv']
        pairs = list(zip(argv, argv[1:]))
        if (not group or not any(g == group or g.startswith(group + '/') for g in owner['cgroups']) or
                ('-R', listener['root']) not in pairs or
                ('-f', '/dev/fastrpc-sdsp') not in pairs or '-s' not in argv):
            raise RuntimeError('Unrecognized SDSP owner; leave it untouched: ' + str(owner['pid']))


def require_sdsp_released():
    owners = sdsp_owners()
    if owners:
        raise RuntimeError('SDSP still has an owner: ' + ','.join(str(o['pid']) for o in owners))


def pause(data, checkpoint, units, listener):
    """Journal original state before masking/stopping each explicit service."""
    records = data.setdefault('sensor_consumers_state', [])
    if records:
        raise RuntimeError('Sensor consumers were already paused for this session')
    units = [*units, listener['unit']]
    states = {unit: _state(unit) for unit in units}
    if any(state['ActiveState'] not in ('active', 'inactive', 'failed') for state in states.values()):
        raise RuntimeError('Sensor service is changing state; retry after it settles')
    owners = sdsp_owners()
    _listener_owners(listener, states[listener['unit']].get('ControlGroup'), owners)
    data['sdsp_owners_before_pause'] = owners
    checkpoint(data)
    for unit in units:
        before = states[unit]
        record = {'unit': unit, 'before': before,
                  'active_before': before['ActiveState'] == 'active',
                  'mask_requested': False, 'restored': False}
        records.append(record)
        checkpoint(data)
        if unit == listener['unit']:
            # A runtime mask cannot override a unit installed in /etc. An
            # additional false condition blocks every new activation without
            # modifying the installed unit or its enablement.
            condition = Path(data['producer_done'] + '.resident-start-allowed')
            dropin = Path('/run/systemd/system') / (unit + '.d') / '50-xr-sdsp-owner.conf'
            if condition.exists() or dropin.exists() or dropin.is_symlink():
                raise RuntimeError('SDSP pause condition already exists')
            record.update(sdsp_listener=listener, dropin=str(dropin),
                          dropin_content='[Unit]\nConditionPathExists=' + str(condition) + '\n')
            checkpoint(data)
            dropin.parent.mkdir(mode=0o755, exist_ok=True)
            with dropin.open('x') as output:
                output.write(record['dropin_content'])
            _run('daemon-reload')
            if str(dropin) not in _state(unit).get('DropInPaths', '').split():
                raise RuntimeError('SDSP pause condition was not loaded by systemd')
            _run('stop', unit)
            deadline = time.monotonic() + 5
            while True:
                remaining = sdsp_owners()
                _listener_owners(listener, before.get('ControlGroup'), remaining)
                if not remaining:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('Resident listener did not release SDSP')
                time.sleep(.05)
        elif not before['runtime_mask'] and not before['persistent_mask']:
            # The runtime mask is installed before systemd stops the process,
            # so a desktop D-Bus activation cannot reopen IIO in the gap.
            record['mask_requested'] = True
            checkpoint(data)
            _run('mask', '--runtime', '--now', unit)
        else:
            _run('stop', unit)
        after = _state(unit)
        if after['ActiveState'] not in ('inactive', 'failed'):
            raise RuntimeError('Sensor consumer did not stop: ' + unit)
        if unit != listener['unit'] and not after['runtime_mask'] and not after['persistent_mask']:
            raise RuntimeError('Sensor consumer can still be D-Bus activated: ' + unit)
        record.update(paused=True, after_pause=after, paused_monotonic_ns=time.monotonic_ns())
        checkpoint(data)


def restore(data, checkpoint):
    """Undo only this session's runtime mask, preserving enablement."""
    errors = []
    for record in reversed(data.get('sensor_consumers_state', [])):
        if record.get('restored'):
            continue
        unit, before = record['unit'], record['before']
        try:
            if record.get('sdsp_listener'):
                # Never restore the resident while this session (or an
                # unexpected process) still owns SDSP. Leave the IIO consumers
                # paused too if this prerequisite cannot be restored.
                _listener_owners(record['sdsp_listener'], before.get('ControlGroup'), sdsp_owners())
                dropin = Path(record['dropin'])
                if dropin.exists() or dropin.is_symlink():
                    if dropin.is_symlink() or dropin.read_text() != record['dropin_content']:
                        raise RuntimeError('SDSP pause drop-in changed outside this session')
                    dropin.unlink()
                _run('daemon-reload')
            if record['mask_requested'] and not before['runtime_mask'] and _masked(unit):
                _run('unmask', '--runtime', unit)
            temporary_unmask = record['active_before'] and before['runtime_mask']
            if temporary_unmask:
                _run('unmask', '--runtime', unit)
            try:
                if record['active_before']:
                    _run('start', unit)
            finally:
                if temporary_unmask:
                    _run('mask', '--runtime', unit)
            after = _state(unit)
            if ((after['ActiveState'] == 'active') != record['active_before'] or
                    after['enabled'] != before['enabled'] or
                    after['runtime_mask'] != before['runtime_mask'] or
                    after['persistent_mask'] != before['persistent_mask']):
                raise RuntimeError('Sensor consumer did not regain its original state')
            record.update(restored=True, after_restore=after,
                          restored_monotonic_ns=time.monotonic_ns())
        except Exception as error:
            record['restore_error'] = repr(error)
            errors.append('sensor_consumer_restore ' + unit + ': ' + str(error))
        checkpoint(data)
        if record.get('sdsp_listener') and not record.get('restored'):
            break
    return errors
