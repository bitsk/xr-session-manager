#!/usr/bin/python3
"""Offline tests of settingsd cold-start and destructive-action guards."""
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

Controllers = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'bin/xr-settingsd'))['Controllers']


class ControllerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'management.sock'
        self.now = 100.
        self.bond = 0
        self.link = False
        self.prefix = "a081"
        self.shared = False
        self.calls = []
        for obj in (patch.dict(os.environ, XDG_RUNTIME_DIR=temp.name),
                    patch.object(Path, 'glob', side_effect=lambda pattern: [self.path] if pattern.startswith(self.prefix + '-') else []),
                    patch.object(Controllers, 'radio', side_effect=self.radio),
                    patch('time.monotonic', side_effect=lambda: self.now)):
            obj.start()
            self.addCleanup(obj.stop)
        self.manager = Controllers(self.root)

    def radio(self, path, command):
        self.assertEqual(path, self.path)
        if command != 'status':
            self.calls.append(command)
        return [dict(bond=self.bond, shared_pair=self.shared, fresh=True, percent=-1, searching=False)] * 2

    def probe(self, delta=0):
        self.now += delta
        sdk = dict(received=self.now, link_present=self.link, ctrl_state=5,
                   tracking_enabled=True, imu_fresh=False)
        self.path.with_name('sdk-status.json').write_text(json.dumps([sdk, sdk]))
        return self.manager.probe(boot=True)

    def test_unbound_stable_boot_once(self):
        self.assertTrue(self.probe()['auto_pair'])
        self.probe(2)
        self.assertFalse(self.calls)
        self.probe(1)
        self.manager = Controllers(self.root)
        self.probe(8)
        self.probe(45)
        self.assertEqual(self.calls, ['pair:both'])

    def test_unknown_until_timeout(self):
        self.bond = -1
        self.probe()
        self.probe(46)
        self.bond = 0
        self.probe(1)
        self.assertFalse(self.calls)

    def test_connected_or_paired(self):
        for bond, link in [(0, True), (1, False)]:
            self.manager = Controllers(self.root)
            self.manager.checked.unlink(missing_ok=True)
            self.bond, self.link = bond, link
            self.probe()
            self.probe(4)
        self.assertFalse(self.calls)

    def test_disable_persists(self):
        self.manager.action('auto_pair', False)
        self.manager = Controllers(self.root)
        self.assertFalse(self.probe()['auto_pair'])
        self.probe(4)
        self.assertFalse(self.calls)

    def test_uart_shared_discovery_and_forget_guard(self):
        self.prefix, self.shared, self.bond = 'xr-vr700', True, -1
        self.assertTrue(self.probe()['shared_pair'])
        self.probe(4)
        self.assertFalse(self.calls)
        self.manager.action('pair', 'both')
        self.bond, self.link = 1, True
        self.probe(1)
        with self.assertRaises(ValueError):
            self.manager.action('prepare_forget', 'right')
        self.assertEqual(self.calls, ['pair:both'])

    def test_confirmation_side_expiry_and_replay(self):
        self.bond = 1
        self.probe()
        def prepare():
            return dict(hand='left', **self.manager.action('prepare_forget', 'left'))
        wrong = dict(prepare(), hand='right')
        with self.assertRaises(ValueError):
            self.manager.action('confirm_forget', wrong)
        expired = prepare()
        self.probe(21)
        with self.assertRaises(ValueError):
            self.manager.action('confirm_forget', expired)
        valid = prepare()
        self.manager.action('confirm_forget', valid)
        with self.assertRaises(ValueError):
            self.manager.action('confirm_forget', valid)
        self.assertEqual(self.calls, ['forget:left'])


if __name__ == '__main__':
    unittest.main()
