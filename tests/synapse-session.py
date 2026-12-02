#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the native supervisor with a real broker and isolated display receiver."""
import json
import os
from pathlib import Path
import pwd
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from desktop_session import DesktopSession, read_profile


def main():
    binary, wrapper = map(Path, sys.argv[1:])
    with tempfile.TemporaryDirectory(prefix="xr-fd-") as tmp:
        root = Path(tmp)
        bindir = root / "bin"
        bindir.mkdir()
        (bindir / "xr-synapse").symlink_to(binary.resolve())
        (bindir / "xr-synapse-session").symlink_to(wrapper.resolve())
        display = bindir / "xr-shell-direct"
        display.write_text(
            """#!/usr/bin/python3
import os, signal, socket, struct, sys, time
from pathlib import Path
s = socket.socket(fileno=int(os.environ['XR_SYNAPSE_GATE_FD']))
assert s.type == socket.SOCK_SEQPACKET
assert struct.unpack('3i', s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] == os.getuid()
p = Path(sys.argv[1])
control = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
control.bind(str(p))
signal.signal(signal.SIGTERM, lambda *_: (control.close(), p.unlink(), sys.exit(0)))
time.sleep(20)
"""
        )
        display.chmod(0o755)
        endpoint = root / "display.sock"
        user = pwd.getpwuid(os.geteuid()).pw_name
        profile = {
            "format": "xr-direct-desktop.v1",
            "user": user,
            "runtime_directory": tmp,
            "shared_units": [],
            "native": {
                "units": [],
                "children": [
                    {
                        "argv": [str(display), str(endpoint)],
                        "ready_socket": str(endpoint),
                    }
                ],
                "environment": {"XDG_RUNTIME_DIR": tmp},
            },
            "steamvr": {"environment": {}, "units": []},
        }
        config = root / "profile.json"
        config.write_text(json.dumps(profile))
        config.chmod(0o600)
        session = DesktopSession(read_profile(config), root)
        try:
            session.start_native()
            assert (
                len(session.children) == 2
                and (root / "xr-synapse/control.sock").is_socket()
            )
        finally:
            session.stop_native()
        assert not (root / "xr-synapse").exists() and not endpoint.exists()


if __name__ == "__main__":
    main()
