#!/usr/bin/python3
"""Check scoped CPU PM QoS acquisition, rollback and native-session ownership."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import display_clock
import resume_latency as qos


class ResumeLatency(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cpu = self.root / 'cpus'
        self.cpu.mkdir()
        (self.cpu / 'online').write_text('1,3-7')
        self.state = self.root / 'latency-state'
        for cpu, cap, value, slow in [(1, 810, '0', 640), (3, 270, '0', 640),
                                      (4, 810, '12', 640), (5, 900, 'n/a', 640),
                                      (6, 980, '300', 1100), (7, 990, '0', 20)]:
            node = self.cpu / f'cpu{cpu}'
            (node / 'power').mkdir(parents=True)
            (node / 'cpu_capacity').write_text(str(cap))
            self.vote(cpu).write_text(value)
            for i, latency in enumerate((1, slow)):
                idle = node / f'cpuidle/state{i}'
                idle.mkdir(parents=True)
                (idle / 'disable').write_text('0')
                (idle / 'latency').write_text(str(latency))

    def vote(self, cpu):
        return qos.request_path(self.cpu, cpu)

    def test_bound_and_restore_current_and_external_requests(self):
        qos.apply(self.state, self.cpu)
        self.assertEqual(json.loads(self.state.read_text()), {'1':'0','6':'300'})
        self.assertEqual([self.vote(i).read_text() for i in (1,3,4,5,6,7)],
                         ['25','0','12','n/a','25','0'])
        qos.apply(self.state, self.cpu)
        self.vote(6).write_text('5')  # external userspace changed the vote
        qos.restore(self.state, self.cpu)
        self.assertEqual(self.vote(1).read_text(), '0')
        self.assertEqual(self.vote(6).read_text(), '5')
        self.assertFalse(self.state.exists())
        qos.restore(self.state, self.cpu)

    def test_partial_start_rollback_and_killed_owner(self):
        write = Path.write_text
        def fail(p,value,*args,**kwargs):
            if p==self.vote(6) and value=='25':
                raise PermissionError('simulated sysfs write failure')
            return write(p,value,*args,**kwargs)
        with patch.object(Path,'write_text',fail), self.assertRaises(PermissionError):
            qos.apply(self.state, self.cpu)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.vote(1).read_text(),'0')
        self.assertEqual(self.vote(6).read_text(),'300')
        # The manager can die after journal rename and before the following
        # sysfs write. StopPost restores the previous CPU without touching this one.
        self.state.write_text('{"1":"0","6":"300"}')
        self.vote(1).write_text('25')
        qos.restore(self.state, self.cpu)
        self.assertEqual(self.vote(1).read_text(),'0')
        self.assertEqual(self.vote(6).read_text(),'300')

    def test_no_eligible_state_or_asymmetric_topology(self):
        (self.cpu/'cpu1/cpuidle/state1/disable').write_text('1')
        self.vote(6).unlink()
        qos.apply(self.state, self.cpu)
        self.assertFalse(self.state.exists())
        for cap in self.cpu.glob('cpu*/cpu_capacity'):
            cap.write_text('990')
        qos.apply(self.state, self.cpu)
        self.assertFalse(self.state.exists())

    def test_display_active_dpms_and_stoppost(self):
        gpu = self.root/'sys/class/devfreq/gpu'
        (gpu/'device/of_node').mkdir(parents=True)
        (gpu/'device/of_node/compatible').write_bytes(b'qcom,adreno\x00')
        (gpu/'available_frequencies').write_text('100 200 300')
        (gpu/'min_freq').write_text('0')
        drm = self.root/'sys/class/drm'
        (drm/'card9').mkdir(parents=True)
        dp=drm/'card9-DSI-1'
        dp.mkdir()
        (dp/'enabled').write_text('enabled')
        (dp/'dpms').write_text('Off')
        def mounted(p):
            return self.root/str(p).lstrip('/') if str(p).startswith('/sys/') else Path(p)
        acquire, release = qos.apply, qos.restore
        with patch.object(display_clock,'Path',side_effect=mounted), \
             patch.object(display_clock.time,'monotonic',side_effect=range(20)), \
             patch.object(qos,'apply',side_effect=lambda p:acquire(p,self.cpu)), \
             patch.object(qos,'restore',side_effect=lambda p:release(p,self.cpu)):
            clock = display_clock.DisplayClock(drm/'card9', self.state, manage_cpu_resume=True)
            clock.poll(True)
            self.assertEqual(self.vote(1).read_text(),'0')
            (dp/'dpms').write_text('On')
            clock.poll(True)
            self.assertEqual((gpu/'min_freq').read_text(),'200')
            self.assertEqual(self.vote(1).read_text(),'25')
            (dp/'dpms').write_text('Off')
            clock.poll(True)
            self.assertEqual(self.vote(1).read_text(),'0')
            (dp/'dpms').write_text('On')
            clock.poll(True)
            clock.poll(False)  # SteamVR or stopped
            self.assertEqual(self.vote(6).read_text(),'300')
            clock.poll(True)
            display_clock.restore(self.state)  # original systemd ExecStopPost entry
            self.assertEqual(self.vote(6).read_text(),'300')
            self.assertEqual((gpu/'min_freq').read_text(),'0')
            failed = display_clock.DisplayClock(drm/'card9', self.state, manage_cpu_resume=True)
            with patch.object(qos,'apply',side_effect=OSError('sysfs refused')), self.assertRaises(OSError):
                failed.poll(True)
            self.assertFalse(failed.applied)
            self.assertFalse(self.state.exists())
            self.assertEqual((gpu/'min_freq').read_text(),'0')


if __name__=='__main__':
    unittest.main()
