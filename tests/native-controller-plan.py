#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate the installed VR700 plan and native graphics environment without opening UART/CDSP."""
from pathlib import Path
import sys

src = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(src))
from session import apply_controller_pose_environment, controller_tracking_fields
from profile import load


def main():
    p = load(sys.argv[1])
    fields = controller_tracking_fields(p, p['controller_plan'], 0)
    plan = fields['controller_plan_data']
    assert fields['controller_transport'] == p['controller_transport'] == plan['transport']
    assert fields['controller_reset'] is None
    assert fields['controller_transport']['type'] == 'uart'
    assert Path(plan['producer_argv'][0]).name == 'run-sdk-worker.sh'
    assert Path(plan['radio_argv'][0]).name == 'xr-controller-uart'
    assert plan['camera_env']['A081_CONTROLLER_SHARED_CDSP'] == '1'
    first = {}
    apply_controller_pose_environment(first, fields)
    assert first == {'A081_CONTROLLER_POSE_PROFILE': 'openvr-head-raw-v1',
                     'A081_CONTROLLER_POSE_SOCKET': fields['controller_pose_socket']}
    second = {'A081_CONTROLLER_POSE_SOCKET': '/wrong', 'A081_CONTROLLER_POSE_PROFILE': 'wrong'}
    apply_controller_pose_environment(second, fields)
    assert first == second
    apply_controller_pose_environment(second, controller_tracking_fields(p, None, 0))
    assert not second
    try:
        controller_tracking_fields(dict(p, controller_transport={'type':'nordic-spi'}), p['controller_plan'], 0)
    except ValueError as error:
        assert 'disagrees with the device profile' in str(error), error
    else:
        raise AssertionError('mismatched hardware and SDK transports accepted')
    print('CONTROLLER_PLAN owned=true uart=true shared_cdsp=true handoff_same_socket=true wrong_transport=rejected')


if __name__ == '__main__':
    main()
