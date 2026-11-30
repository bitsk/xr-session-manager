#!/bin/bash
# Bounded original-library stages on the real A081; caller owns the device window.
set -euo pipefail
session_modules=$(dirname -- "$(readlink -e -- "${BASH_SOURCE[0]}")")
python3 - "$session_modules" <<'PYDEVICE'
import sys
sys.path.insert(0, sys.argv[1])
from common import PROFILE
from device_profile import require_device
require_device(PROFILE)
PYDEVICE
base=$(readlink -f "${1:?Usage: run-cdsp.sh deployed-base version|init|health|imu-live [plugin]}")
stage=${2:?Select version, init, health or imu-live}
case "$stage" in version|init|health|imu-live) ;; *) exit 2;; esac
if [[ "$stage" == imu-live ]]; then
    : "${A081_QVR_CONFIG6:?Absolute path to the original config6.xml}"
    : "${A081_QVR_CALIBRATION:?Absolute path to the original calibration.xml}"
    : "${XR_SEE_IMU_SOCKET:?Session-owned stock direct IMU endpoint}"
    export A081_QVR_CONFIG6 A081_QVR_CALIBRATION XR_SEE_IMU_SOCKET
fi
daemon=/usr/bin/xr-hexagonrpcd
plugin=$(readlink -f "${3:-/usr/lib/aarch64-linux-gnu/xr/head-tracking/liba081-qvr-client-live-stream.so}")
runtime=$base/stock-runtime/qcom
[[ -x "$daemon" && -f "$plugin" && -f "$runtime/dsp/cdsp/fastrpc_shell_3" ]]
shared_root=${XR_CDSP_ROOT_PID:-}
if [[ -n $shared_root ]]; then
    [[ $shared_root =~ ^[0-9]+$ && ${A081_CONTROLLER_SHARED_CDSP:-0} == 1 ]]
    kill -0 "$shared_root"
else
    exec 9>/run/mix-xr-stock-cdsp.lock
    flock -n 9 || { echo 'Another XR CDSP session owns the lock' >&2; exit 1; }
fi
mkdir -p "$base/runs"
logdir=$(mktemp -d "$base/runs/$stage-XXXXXXXX")
export A081_QVR_OUTPUT_DIR="$logdir"
# Device-side lifetime check, after the owning processes have been reaped.
# Keep the raw exporter list as well as parsed results. Refuse a dirty starting
# point: it cannot prove ownership/reclamation of this bounded session.
dma_snapshot() {
    python3 - "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" "$logdir" "$1" "${2:-0}" <<'PY'
import os, sys
sys.path.insert(0, sys.argv[1])
from controller_session import fastrpc_snapshot
phase, deferred = sys.argv[3], sys.argv[4] == '1'
result = fastrpc_snapshot(sys.argv[2], phase, deferred)
print('stage=session_dma_' + phase + ' rc=' + str(result['rc']) +
      ' scope=' + result['scope'] + ' fastrpc_objects=' + str(result['fastrpc_objects']) +
      ' cdsp_fds=' + str(len(result['open_cdsp_fds'])) + (' deferred=1' if deferred else ''))
if phase == 'before' and result['open_cdsp_fds'] and not os.environ.get('XR_CDSP_ROOT_PID'):
    raise SystemExit('CDSP already owned before head client startup')
raise SystemExit(result['rc'])
PY
}
# In the direct session the supervisor already checked global zero before
# starting SDSP. Its live buffers may exist before the CDSP plugin connects.
direct_session=0
if [[ -n ${XR_SEE_IMU_SOCKET:-} ]]; then
    [[ -S "$XR_SEE_IMU_SOCKET" ]]
    direct_session=1
fi
dma_snapshot before "$direct_session"
root_timeout=410s
client_timeout=400s
if [[ ${A081_QVR_CONTINUOUS:-0} == 1 ]]; then root_timeout=0s; client_timeout=0s; fi
root_pid=
cleanup() {
    if [[ -n "$root_pid" ]]; then
        kill -TERM "$root_pid" 2>/dev/null || true
        wait "$root_pid" 2>/dev/null || true
        root_pid=
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Root PD must answer stock oemconfig/testsig lookups, including ENOENT.
# Do not add testsig, unsigned flags or a global replacement sensor daemon.
if [[ -z $shared_root ]]; then
    python3 "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/bounded_run.py" --log "$logdir/root.log" -- timeout --signal=TERM --kill-after=3s "$root_timeout" "$daemon" \
        -f /dev/fastrpc-cdsp -d cdsp -R "$runtime" &
    root_pid=$!
fi
set +e
A081_QVR_STAGE=$stage python3 "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/bounded_run.py" --log "$logdir/client.log" -- timeout --signal=TERM --kill-after=3s "$client_timeout" "$daemon" \
    -f /dev/fastrpc-cdsp -c "$runtime/dsp/cdsp/fastrpc_shell_3" \
    -d cdsp -R "$runtime" -P "$plugin"
rc=$?
client_rc=$rc
set -e
# Stop the root-PD listener before examining process/session reclamation.
# Retain the snapshot while shared controller or direct SDSP consumers are
# alive. The tracking supervisor checks global zero after all owners exit.
cleanup
defer_dma=${A081_CONTROLLER_SHARED_CDSP:-0}
if [[ "$direct_session" == 1 ]]; then defer_dma=1; fi
if dma_snapshot after "$defer_dma"; then
    if [[ "$stage" == imu-live && "$rc" == 3 ]]; then
        rc=0
    fi
else
    rc=1
fi
printf 'stage=%s exit=%d client_exit=%d logs=%s\n' "$stage" "$rc" "$client_rc" "$logdir"
if [[ ${XR_DIAGNOSTIC_LOGS:-0} == 1 ]]; then
grep -E '^stage=(open|driver_version|init|tracker_version|health_|share_|request_unmap64|deinit|close|plugin_exit|xml_|imu_|ring_|set_ring|enable_position|sensor_orientation|qtimer|start|stop|external_sensor|camera_|pose_|dl_)' "$logdir/client.log" || true
fi
exit "$rc"
