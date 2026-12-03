#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the production broker and agent against a private D-Bus BlueZ service."""
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'bin'))
import xr_lumen_bluetooth as bt

ROOT='/org/bluez/hci9'
DEV=ROOT+'/dev_test'

class Service(dbus.service.Object):
    @dbus.service.method('org.freedesktop.DBus.ObjectManager', out_signature='a{oa{sa{sv}}}')
    def GetManagedObjects(self):
        devices={ROOT:{bt.ADAPTER:{'Powered':self.power,'Discovering':self.discovery}}}
        if self.exists:
            devices[DEV]={bt.DEVICE:{'Adapter':dbus.ObjectPath(ROOT),'Alias':'Test keyboard','Address':'fixture',
                'Icon':'input-keyboard','Paired':self.paired,'Connected':self.connected,'Trusted':self.trusted,
                'RSSI':dbus.Int16(-62)},bt.BATTERY:{'Percentage':dbus.Byte(83)}}
        return devices

    @dbus.service.method(bt.ADAPTER)
    def StartDiscovery(self):
        if self.discovery or not self.power: raise bt.Rejected('scan refused')
        self.discovery=True

    @dbus.service.method(bt.ADAPTER)
    def StopDiscovery(self):
        if not self.discovery: raise bt.Rejected('no scan')
        self.discovery=False

    @dbus.service.method(bt.BLUEZ+'.AgentManager1',in_signature='os',sender_keyword='sender')
    def RegisterAgent(self, path, capability, sender=None):
        self.agent=self.bus.get_object(sender,path,introspect=False)

    @dbus.service.method(bt.DEVICE, async_callbacks=('ok','fail'))
    def Pair(self,ok,fail):
        def accepted():
            self.paired=True
            ok()
        method=self.agent.get_dbus_method('RequestAuthorization' if self.justworks else 'RequestConfirmation',bt.AGENT)
        args=[dbus.ObjectPath(DEV)] if self.justworks else [dbus.ObjectPath(DEV),dbus.UInt32(42)]
        self.justworks=True
        method(*args,reply_handler=accepted,error_handler=fail)

    @dbus.service.method(bt.PROPS,in_signature='ssv')
    def Set(self,interface,name,value):
        if (interface,name)==(bt.DEVICE,'Trusted'):self.trusted=bool(value)
        elif (interface,name)==(bt.ADAPTER,'Powered'):self.power=bool(value)
        else:raise ValueError('unknown property')

    @dbus.service.method(bt.DEVICE)
    def Connect(self): self.connected=True

    @dbus.service.method(bt.DEVICE)
    def Disconnect(self): self.connected=False

    @dbus.service.method(bt.ADAPTER,in_signature='o')
    def RemoveDevice(self,path):
        if path!=DEV:raise ValueError('unknown device')
        self.exists=False

    def __init__(self,bus):
        super().__init__(bus,'/',bus_name=None)
        self.bus=bus
        self.power=self.exists=True
        self.discovery=self.trusted=self.connected=self.paired=self.justworks=False

    SUPPORTS_MULTIPLE_OBJECT_PATHS=True

class Contract(unittest.TestCase):
    def test_lifecycle(self):
        daemon=subprocess.Popen(['dbus-daemon','--session','--nofork','--print-address=1'],stdout=subprocess.PIPE,text=True)
        self.addCleanup(lambda:(daemon.terminate(),daemon.wait(),daemon.stdout.close()))
        os.environ['DBUS_SYSTEM_BUS_ADDRESS']=daemon.stdout.readline().strip()
        mock=subprocess.Popen([sys.executable,__file__,'--service'],stdout=subprocess.PIPE,text=True)
        self.addCleanup(lambda:(mock.terminate(),mock.wait(),mock.stdout.close()))
        self.assertEqual(mock.stdout.readline().strip(),'ready')
        bt.SCAN_SECONDS=1
        manager=bt.Bluetooth()
        def send(op='state',client='quick',**value):
            return manager.dispatch(dict(op=op,client=client,**value))
        def until(check):
            for _ in range(100):
                state=send()
                if check(state):return state
                time.sleep(.04)
            self.fail('Bluetooth state timed out')
        initial=send()['devices'][0];key=initial['id']
        self.assertEqual((initial['kind'],initial['battery'],initial['rssi']),('keyboard',83,-62))
        send('off')
        with self.assertRaises(ValueError):send('scan')
        send('on');send('scan');send('scan','settings');send('close')
        self.assertTrue(send(client='settings')['scanning'])
        send('stop','settings');self.assertFalse(send()['discovering'])
        send('scan');until(lambda v:not v['discovering'])
        send('pair',id=key);prompt=until(lambda v:v['prompt'])['prompt']
        self.assertEqual(prompt['code'],'000042')
        with self.assertRaises(ValueError):send('accept',id='expired')
        send('reject',id=prompt['token']);until(lambda v:not v['busy'] and v['error'])
        send('pair',id=key);prompt=until(lambda v:v['prompt'])['prompt']
        self.assertEqual(prompt['code'],'')
        send('accept',id=prompt['token']);until(lambda v:v['devices'][0]['paired'])
        for op,field,expected in [('trust','trusted',True),('connect','connected',True),('disconnect','connected',False)]:
            send(op,id=key);until(lambda v:v['devices'][0][field]==expected and not v['busy'])
        send('forget',id=key);until(lambda v:not v['devices'])
        with self.assertRaises(ValueError):send('connect',id=key)
        manager.loop.quit();manager.thread.join(2)

    def test_device_priority_before_paging(self):
        addr = '02:00:00:00:00:01'
        self.assertEqual(bt.device_label(dict(Address=addr, Alias=addr.replace(':', '-'), Name='Desk keyboard')), 'Desk keyboard')
        self.assertEqual(bt.device_label(dict(Address=addr, Alias=addr.lower())), addr)
        def row(name, rssi, connected=False, paired=False):
            return dict(name=name, rssi=rssi, connected=connected, paired=paired, id=name)
        rows = [row(addr, -12), row('Quiet', -90), row('Offline', None),
                row('Loud', -32), row('Bond', None, paired=True), row('Active', -100, connected=True)]
        self.assertEqual([r['name'] for r in sorted(rows, key=bt.device_order)],
                         ['Active', 'Bond', 'Loud', 'Quiet', 'Offline', addr])

    def test_classes_and_pipewire_identity(self):
        for icon,expected in [('audio-headset','audio'),('input-gaming','controller'),('input-mouse','mouse')]:
            self.assertEqual(bt.category(dict(Icon=icon)),expected)
        objects=[dict(id=21,type='PipeWire:Interface:Device',info={'props':{'device.api':'bluez5','api.bluez5.address':'fixture'}}),
                 dict(id=32,type='PipeWire:Interface:Node',info={'props':{'media.class':'Audio/Sink','device.id':21}})]
        self.assertEqual(bt.audio_sink(objects,'fixture'),32)
        self.assertIsNone(bt.audio_sink(objects,'unrelated'))

if __name__=='__main__':
    if sys.argv[1:]==['--service']:
        bus=dbus.SystemBus(mainloop=DBusGMainLoop())
        name=dbus.service.BusName(bt.BLUEZ,bus)
        service=Service(bus)
        for path in ('/org/bluez',ROOT,DEV):service.add_to_connection(bus,path)
        print('ready',flush=True);GLib.MainLoop().run()
    else:unittest.main()
