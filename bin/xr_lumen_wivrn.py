# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed access to the WiVRn service on the companion login bus."""
import json

import dbus

SERVICE = 'io.github.wivrn.Server'
PATH = '/io/github/wivrn/Server'
PROPERTIES = 'org.freedesktop.DBus.Properties'


def configuration(raw):
    parsed = json.loads(str(raw))
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError('WiVRn configuration must be an object')
    return parsed


def encoder_entry(entry):
    if isinstance(entry, str):
        return {'encoder': entry}
    if isinstance(entry, dict):
        return entry.copy()
    raise ValueError('unsupported WiVRn encoder configuration')


class WiVRn:
    def __init__(self, bus):
        self.bus = bus

    def dispatch(self, action, value):
        peer = self.bus.get_object(SERVICE, PATH, introspect=False)
        props = dbus.Interface(peer, PROPERTIES)
        server = dbus.Interface(peer, SERVICE)
        if action == 'wivrn' and value is None:
            p = props.GetAll(SERVICE, timeout=3)
            enc = configuration(p['JsonConfiguration']).get('encoder', {})
            entries = (enc + [{}, {}])[:2] if isinstance(enc, list) else [enc]
            codecs = {encoder_entry(e).get('codec', 'auto') for e in entries[:2]}
            return dict(connected=bool(p['HeadsetConnected']), headset=str(p['SystemName']),
                        pairing=bool(p['PairingEnabled']),
                        pin=str(p['Pin']) if p['PairingEnabled'] else None,
                        paired=[dict(name=str(name), key=str(key)) for name, key, _ in p['KnownKeys']],
                        codec=next(iter(codecs)) if len(codecs) == 1 else 'mixed',
                        bitrate_bps=int(p['Bitrate']) if p['HeadsetConnected'] else None,
                        supported_codecs=list(p['SupportedCodecs']))
        if action == 'wivrn_pair' and type(value) is bool:
            if value:
                return {'pin': str(server.EnablePairing(dbus.Int32(120), timeout=3))}
            server.DisablePairing(timeout=3)
        elif action == 'wivrn_bitrate_settings' and value is None:
            if not props.Get(SERVICE, 'HeadsetConnected', timeout=3):
                raise ValueError('headset disconnected')
            server.SetClientTab('settings', timeout=3)
        elif action == 'wivrn_disconnect' and value is None:
            server.Disconnect(timeout=3)
        elif action == 'wivrn_revoke' and isinstance(value, str):
            server.RevokeKey(value, timeout=3)
        elif action == 'wivrn_codec' and value in ('auto', 'h264', 'h265', 'av1'):
            config = configuration(props.Get(SERVICE, 'JsonConfiguration', timeout=3))
            enc = config.get('encoder', {})
            # Preserve a separate alpha stream and per-eye device/options.
            def update(entry):
                spec = encoder_entry(entry)
                if value == 'auto':
                    spec.pop('codec', None)
                else:
                    spec['codec'] = value
                return spec
            if isinstance(enc, list):
                if len(enc) > 3:
                    raise ValueError('invalid split encoder configuration')
                eyes = [update(enc[i] if i < len(enc) else {}) for i in range(2)]
                config['encoder'] = eyes + enc[2:]
            else:
                config['encoder'] = update(enc)
            props.Set(SERVICE, 'JsonConfiguration', dbus.String(json.dumps(config), variant_level=1), timeout=3)
            if configuration(props.Get(SERVICE, 'JsonConfiguration', timeout=3)) != config:
                raise ValueError('WiVRn configuration readback differs')
        else:
            raise ValueError('unsupported WiVRn control')
        return {}
