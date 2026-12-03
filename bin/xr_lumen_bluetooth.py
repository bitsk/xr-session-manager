# SPDX-License-Identifier: GPL-3.0-or-later
"""BlueZ session ownership, asynchronous pairing agent and audio handoff."""
from concurrent.futures import Future
import hashlib
import json
import re
import secrets
import subprocess
import threading
import time

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

BLUEZ = 'org.bluez'
ADAPTER, DEVICE, BATTERY = (BLUEZ + '.' + name for name in ('Adapter1', 'Device1', 'Battery1'))
PROPS = 'org.freedesktop.DBus.Properties'
AGENT = BLUEZ + '.Agent1'
AGENT_PATH = '/org/openkylin/XR/BluetoothAgent'
SCAN_SECONDS = 15


class Rejected(dbus.DBusException):
    _dbus_error_name = 'org.bluez.Error.Rejected'


def category(props):
    icon = str(props.get('Icon', ''))
    for fragment, kind in [('keyboard', 'keyboard'), ('mouse', 'mouse'), ('gaming', 'controller'),
                           ('gamepad', 'controller'), ('joystick', 'controller'), ('audio', 'audio')]:
        if fragment in icon:
            return kind
    cod = int(props.get('Class', 0))
    major, minor = (cod >> 8) & 31, (cod >> 2) & 63
    if major == 4 or any(str(v).startswith(('0000110b-', '00001108-', '0000111e-')) for v in props.get('UUIDs', [])):
        return 'audio'
    if major == 5:
        if minor & 16:
            return 'keyboard'
        if minor & 32:
            return 'mouse'
        if minor & 15 in (1, 2, 3):
            return 'controller'
    appearance = int(props.get('Appearance', 0))
    return {961: 'keyboard', 962: 'mouse', 963: 'controller', 964: 'controller'}.get(appearance, 'other')


# BlueZ may use an address with dashes as Alias until a name is resolved.
ADDRESS_LABEL = re.compile(r'(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|[0-9a-f]{12}', re.I)


def device_label(props):
    for field in ('Alias', 'Name'):
        label = str(props.get(field) or '').strip()
        if label and not ADDRESS_LABEL.fullmatch(label):
            return label[:80]
    return str(props['Address'])


def device_order(row):
    rssi = row['rssi']
    if row['connected']:
        group = 0
    elif row['paired']:
        group = 1
    elif ADDRESS_LABEL.fullmatch(row['name']):
        group = 3
    else:
        group = 2
    return (group, rssi is None, -int(rssi) if rssi is not None else 0,
            row['name'].casefold(), row['id'])


def audio_sink(objects, address):
    def props(item):
        return (item.get('info') or {}).get('props', {})
    devices = {str(item['id']) for item in objects
               if item['type'].endswith(':Device') and props(item).get('device.api') == 'bluez5'
               and str(props(item).get('api.bluez5.address', '')).upper() == address.upper()}
    for item in objects:
        p = props(item)
        if item['type'].endswith(':Node') and p.get('media.class') == 'Audio/Sink' and (
                str(p.get('device.id')) in devices or str(p.get('api.bluez5.address', '')).upper() == address.upper()):
            return item['id']
    return None


class Agent(dbus.service.Object):
    def __init__(self, owner):
        super().__init__(owner.bus, AGENT_PATH)
        self.owner = owner

    def check(self, sender, device=None):
        if sender != self.owner.service_owner or (device is not None and device != self.owner.pair_path):
            raise Rejected('No matching local pairing request')

    @dbus.service.method(AGENT, in_signature='ou', out_signature='', async_callbacks=('ok', 'fail'), sender_keyword='sender')
    def RequestConfirmation(self, device, passkey, ok, fail, sender=None):
        self.check(sender, device)
        self.owner.prompt(str(device), f'{int(passkey):06d}', ok, fail)

    @dbus.service.method(AGENT, in_signature='o', out_signature='', async_callbacks=('ok', 'fail'), sender_keyword='sender')
    def RequestAuthorization(self, device, ok, fail, sender=None):
        self.check(sender, device)
        self.owner.prompt(str(device), '', ok, fail)

    @dbus.service.method(AGENT, in_signature='os', out_signature='', async_callbacks=('ok', 'fail'), sender_keyword='sender')
    def AuthorizeService(self, device, uuid, ok, fail, sender=None):
        self.check(sender, device)
        self.owner.prompt(str(device), '', ok, fail)

    @dbus.service.method(AGENT, in_signature='ouq', out_signature='', sender_keyword='sender')
    def DisplayPasskey(self, device, passkey, entered, sender=None):
        self.check(sender, device)
        self.owner.display = f'{int(passkey):06d}'

    @dbus.service.method(AGENT, in_signature='os', out_signature='', sender_keyword='sender')
    def DisplayPinCode(self, device, pincode, sender=None):
        self.check(sender, device)
        self.owner.display = str(pincode)

    @dbus.service.method(AGENT, in_signature='', out_signature='', sender_keyword='sender')
    def Cancel(self, sender=None):
        self.check(sender)
        self.owner.reject()

    @dbus.service.method(AGENT, in_signature='', out_signature='', sender_keyword='sender')
    def Release(self, sender=None):
        self.check(sender)
        self.owner.reject()
        self.owner.registered = False


class Bluetooth:
    def __init__(self):
        self.bus = self.agent = self.adapter = self.service_owner = None
        self.registered = False
        self.scanners = {}
        self.scan_path = self.pair_path = self.pending = self.active = None
        self.display = self.error = ''
        self.audio_epoch = 0
        self.audio_device = None
        self.loop = GLib.MainLoop()
        self.thread = threading.Thread(target=self.loop.run, daemon=True)
        self.thread.start()

    def iface(self, path, interface):
        return dbus.Interface(self.bus.get_object(BLUEZ, path, introspect=False), interface)

    def connect_bus(self):
        if self.bus is None:
            self.bus = dbus.SystemBus(private=True, mainloop=DBusGMainLoop())
            self.agent = Agent(self)
            self.bus.add_signal_receiver(self.changed, 'PropertiesChanged', PROPS, bus_name=BLUEZ, path_keyword='path')
            self.bus.add_signal_receiver(self.device_added, 'InterfacesAdded', 'org.freedesktop.DBus.ObjectManager', bus_name=BLUEZ)
            self.bus.add_signal_receiver(self.removed, 'InterfacesRemoved', 'org.freedesktop.DBus.ObjectManager', bus_name=BLUEZ)
            self.bus.add_signal_receiver(self.owner_changed, 'NameOwnerChanged', 'org.freedesktop.DBus',
                                         bus_name='org.freedesktop.DBus', arg0=BLUEZ)
        self.service_owner = self.bus.get_name_owner(BLUEZ)

    def owner_changed(self, name, old, new):
        self.reject()
        self.scanners.clear()
        self.active = self.scan_path = self.pair_path = None
        self.registered = False
        self.service_owner = str(new)
        self.audio_epoch += 1
        self.audio_device = None

    def removed(self, path, interfaces):
        if ADAPTER in interfaces and self.scan_path == path:
            self.scanners.clear()
            self.scan_path = None
        if DEVICE in interfaces and self.audio_device == path:
            self.audio_epoch += 1
            self.audio_device = None

    def device_added(self, path, interfaces):
        if DEVICE in interfaces:
            self.changed(DEVICE, interfaces[DEVICE], [], path)

    def changed(self, interface, props, invalidated, path):
        if interface == ADAPTER and path == self.scan_path and props.get('Powered') == False:
            self.scan_path = None
            self.scanners.clear()
        if interface != DEVICE or 'Connected' not in props:
            return
        if not props['Connected']:
            if self.audio_device == path:
                self.audio_epoch += 1
                self.audio_device = None
            return
        try:
            device = self.iface(path, PROPS).GetAll(DEVICE, timeout=2)
        except dbus.DBusException as exc:
            self.error = exc.get_dbus_name()
            return
        if category(device) != 'audio':
            return
        self.audio_epoch += 1
        self.audio_device = path
        def route(epoch, address):
            try:
                for _ in range(24):
                    if epoch != self.audio_epoch:
                        return
                    info = subprocess.check_output(['pw-dump'], timeout=3, stderr=subprocess.DEVNULL)
                    sink = audio_sink(json.loads(info), address)
                    if sink is not None and epoch == self.audio_epoch:
                        subprocess.run(['wpctl', 'set-default', str(sink)], check=True, timeout=3,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        return
                    time.sleep(.5)
                raise ValueError('sink unavailable')
            except (OSError, ValueError, subprocess.SubprocessError):
                def report():
                    if epoch == self.audio_epoch:
                        self.error = 'PipeWire 输出未就绪'
                GLib.idle_add(report)
        threading.Thread(target=route, args=(self.audio_epoch, str(device['Address'])), daemon=True).start()

    def prompt(self, path, code, ok, fail):
        self.reject()
        token = secrets.token_hex(8)
        self.pending = (token, code, ok, fail)
        def expire():
            if self.pending and self.pending[0] == token:
                self.reject()
            return False
        GLib.timeout_add_seconds(25, expire)

    def reject(self):
        if self.pending:
            _, _, _, fail = self.pending
            self.pending = None
            fail(Rejected('Pairing cancelled'))
        self.display = ''

    def stop(self, client):
        self.scanners.pop(client, None)
        if self.scan_path and not self.scanners:
            self.iface(self.scan_path, ADAPTER).StopDiscovery(timeout=3)
            self.scan_path = None

    def scan(self, client):
        if not self.scan_path:
            self.iface(self.adapter, ADAPTER).StartDiscovery(timeout=3)
            self.scan_path = self.adapter
        deadline = time.monotonic() + SCAN_SECONDS
        self.scanners[client] = deadline
        def expire():
            if self.scanners.get(client) == deadline or (not self.scanners and self.scan_path):
                try:
                    self.stop(client)
                except dbus.DBusException as exc:
                    self.error = exc.get_dbus_name()
                    return True
            return False
        GLib.timeout_add_seconds(SCAN_SECONDS, expire)

    def request(self, value):
        if not isinstance(value, dict) or value.get('client') not in ('quick', 'settings'):
            raise ValueError('Invalid Bluetooth client')
        client, op = value['client'], value.get('op', 'state')
        self.connect_bus()
        if op == 'close':
            self.stop(client)
            if self.pair_path and self.active and self.active[0] == client:
                self.reject()
                self.iface(self.pair_path, DEVICE).CancelPairing(reply_handler=lambda: None,
                    error_handler=lambda exc: setattr(self, 'error', exc.get_dbus_name()))
            return {}
        objects = self.iface('/', 'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=3)
        adapters = sorted((str(k) for k, v in objects.items() if ADAPTER in v),
                          key=lambda k: (not objects[k][ADAPTER].get('Powered'), k))
        if not adapters:
            raise ValueError('蓝牙适配器不可用')
        self.adapter = self.scan_path if self.scan_path in adapters else adapters[0]
        adapter = objects[self.adapter][ADAPTER]
        rows, paths = [], {}
        for path, interfaces in objects.items():
            p = interfaces.get(DEVICE)
            if not p or p.get('Adapter') != self.adapter:
                continue
            key = hashlib.sha256(str(path).encode()).hexdigest()[:24]
            paths[key] = str(path)
            rows.append(dict(id=key, name=device_label(p),
                             address=str(p['Address']), kind=category(p), rssi=p.get('RSSI'),
                             battery=interfaces.get(BATTERY, {}).get('Percentage'), connected=bool(p.get('Connected')),
                             paired=bool(p.get('Paired')), trusted=bool(p.get('Trusted'))))
        rows.sort(key=device_order)
        if op == 'state':
            page = value.get('page', 0)
            if type(page) is not int or page < 0:
                raise ValueError('Invalid Bluetooth page')
            page = min(page, max(0, (len(rows)-1)//2))
            prompt = None
            if self.active and self.active[0] == client and self.pair_path:
                if self.pending:
                    prompt = dict(token=self.pending[0], code=self.pending[1])
                elif self.display:
                    prompt = dict(code=self.display)
            return dict(powered=bool(adapter['Powered']), scanning=client in self.scanners,
                        discovering=bool(adapter.get('Discovering')), page=page, total=len(rows),
                        devices=rows[page*2:page*2+2], busy=bool(self.active), prompt=prompt, error=self.error)
        if op in ('accept', 'reject'):
            if not self.pending or not self.active or self.active[0] != client or value.get('id') != self.pending[0]:
                raise ValueError('配对确认已过期')
            if op == 'reject':
                self.reject()
            else:
                _, _, ok, _ = self.pending
                self.pending = None
                ok()
            return {}
        if op == 'stop':
            self.stop(client)
            return {}
        if self.active:
            raise ValueError('蓝牙操作进行中')
        self.error = ''
        if op == 'scan':
            self.scan(client)
        elif op in ('on', 'off'):
            if op == 'off':
                for scanner in list(self.scanners):
                    self.stop(scanner)
            self.iface(self.adapter, PROPS).Set(ADAPTER, 'Powered', dbus.Boolean(op == 'on', variant_level=1), timeout=3)
        elif op in ('pair', 'trust', 'connect', 'disconnect', 'forget'):
            key = value.get('id')
            if key not in paths:
                raise ValueError('设备已离开')
            path = paths[key]
            if op == 'pair' and not self.registered:
                self.iface('/org/bluez', BLUEZ+'.AgentManager1').RegisterAgent(dbus.ObjectPath(AGENT_PATH), 'DisplayYesNo', timeout=3)
                self.registered = True
            ticket = (client, op, key, object())
            def finish(error=None):
                if self.active == ticket:
                    self.reject()
                    self.pair_path = self.active = None
                    if error:
                        self.error = error.get_dbus_name()
            self.active = ticket
            handlers = dict(reply_handler=finish, error_handler=finish, timeout=60)
            try:
                if op == 'pair':
                    self.pair_path = path
                    self.iface(path, DEVICE).Pair(**handlers)
                elif op == 'trust':
                    self.iface(path, PROPS).Set(DEVICE, 'Trusted', dbus.Boolean(True, variant_level=1), **handlers)
                elif op == 'forget':
                    self.iface(self.adapter, ADAPTER).RemoveDevice(dbus.ObjectPath(path), **handlers)
                else:
                    getattr(self.iface(path, DEVICE), {'connect':'Connect','disconnect':'Disconnect'}[op])(**handlers)
            except dbus.DBusException as exc:
                finish(exc)
                raise
        else:
            raise ValueError('未知蓝牙操作')
        return {}

    def dispatch(self, value):
        future = Future()
        def perform():
            try:
                future.set_result(self.request(value))
            except dbus.DBusException as exc:
                future.set_exception(ValueError(exc.get_dbus_name()))
            except (ValueError, TypeError, KeyError, OSError) as exc:
                future.set_exception(exc)
            return False
        GLib.idle_add(perform)
        return future.result(timeout=10)
