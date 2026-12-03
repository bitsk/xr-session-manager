#!/usr/bin/env python3
"""Root relay of unchanged real SDK controller packets to the graphics user.

Input is a pipe carrying the current 96-byte a081_controller_pose_packet, never JSON
or a replay file. No timestamps, coordinate profiles or validity flags are
created here. Closing the source closes subscribers and invalidates poses.
"""
import argparse
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import socket
import stat
import struct
import sys
import time
from common import USER, UID, GID, ROOTFS, PROFILE
from device_profile import require_device

WIRE = struct.Struct('<4I4Q2IfI7fI')
assert WIRE.size == 96

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--input-fd', type=int, default=0)
    parser.add_argument('--seconds', type=int, default=120)
    parser.add_argument('--record', type=Path, help='Optional new root-private raw packet log')
    args = parser.parse_args()
    directory = args.directory
    if os.geteuid() != 0 or not 0 <= args.seconds <= 3600:
        parser.error('Run as root; duration 0 (continuous) through 3600')
    require_device(PROFILE)
    if directory.parent != Path('/run') or not re.fullmatch(r'(?:a081|xr-vr700)-controller-pose-[A-Za-z0-9_-]+', directory.name):
        parser.error('Select a new private controller-pose directory under /run')
    account = pwd.getpwnam(USER)
    if (account.pw_uid, account.pw_gid) != (UID, GID) or not stat.S_ISFIFO(os.fstat(args.input_fd).st_mode):
        parser.error('Expected the selected graphics account and a live producer pipe; files are not input')
    directory.mkdir(mode=0o755)
    path = directory / 'tracking.sock'
    pending_path = directory / 'listening.sock'
    server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC)
    selector = selectors.DefaultSelector()
    clients = {}
    record = None
    packets = dropped_clients = rejected_clients = 0
    pending = bytearray()
    started = time.monotonic()
    cause = 'duration'

    def close_client(client, reason, error_number=None):
        pid, sent, skipped = clients.pop(client)
        selector.unregister(client)
        client.close()
        print(json.dumps({'kind':'controller_relay_peer_closed', 'peer_pid':pid, 'reason':reason,
                          'send_errno':error_number, 'sent_packets':sent, 'skipped_packets':skipped,
                          'monotonic_ns':time.monotonic_ns()}), flush=True)

    try:
        server.bind(str(pending_path))
        os.chown(pending_path, 0, account.pw_gid)
        os.chmod(pending_path, 0o660)
        server.listen(4)
        pending_path.rename(path)
        server.setblocking(False)
        selector.register(server, selectors.EVENT_READ, 'accept')
        os.set_blocking(args.input_fd, False)
        selector.register(args.input_fd, selectors.EVENT_READ, 'source')
        if args.record:
            record = open(args.record, 'xb', buffering=0); os.fchmod(record.fileno(), 0o600)
        print(json.dumps({'kind':'controller_relay_ready','socket':str(path),'source':'live_pipe',
                          'rewrites_packets':False,'producer_uid':os.getuid()}), flush=True)
        while not args.seconds or time.monotonic() - started < args.seconds:
            for key, _ in selector.select(.1):
                if key.data == 'accept':
                    client, _ = server.accept(); client.setblocking(False)
                    pid, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != account.pw_uid or len(clients) >= 4:
                        rejected_clients += 1; client.close(); continue
                    clients[client] = [pid, 0, 0]
                    selector.register(client, selectors.EVENT_READ, 'client')
                    print(json.dumps({'kind':'controller_relay_peer_connected', 'peer_pid':pid,
                                      'monotonic_ns':time.monotonic_ns()}), flush=True)
                elif key.data == 'client':
                    # Receivers may not issue producer commands. Any data or EOF
                    # closes only this receiver, without affecting the source.
                    client = key.fileobj
                    if client not in clients: continue
                    close_client(client, 'peer_readable')
                else:
                    chunk = os.read(args.input_fd, 96 * 128)
                    if not chunk:
                        cause = 'source_eof'
                        if pending: raise ValueError('partial final packet')
                        return
                    pending.extend(chunk)
                    while len(pending) >= WIRE.size:
                        packet = bytes(pending[:WIRE.size]); del pending[:WIRE.size]
                        values = WIRE.unpack(packet)
                        if (values[:3] != (0x43503841, 2, 96) or
                            values[3] & ~127 or
                            not values[4] or not values[5] or values[8] > 1 or values[9] > 1 or
                            values[11] & 0xe0f0000f or values[-1] & 0xffff0000):
                            raise ValueError('producer packet contract mismatch')
                        if record:
                            fs = os.fstatvfs(record.fileno())
                            if record.tell() + len(packet) > 32 * 1024**2 or fs.f_bavail * fs.f_frsize < 2 * 1024**3:
                                record.close(); record = None
                            else:
                                try: record.write(packet)
                                except OSError: record.close(); record = None
                        packets += 1
                        for client in tuple(clients):
                            try:
                                sent = client.send(packet)
                            except BlockingIOError:
                                # Pose samples expire. A full queue only skips this sample for this reader.
                                state = clients[client]
                                if state[2] == 0:
                                    print(json.dumps({'kind':'controller_relay_peer_backpressure',
                                                      'peer_pid':state[0]}), flush=True)
                                state[2] += 1
                                continue
                            except OSError as error:
                                close_client(client, 'send_error', error.errno)
                                dropped_clients += 1
                                continue
                            if sent != WIRE.size:
                                close_client(client, 'short_seqpacket')
                                dropped_clients += 1
                            else:
                                clients[client][1] += 1
    except BaseException as error:
        cause = type(error).__name__ + ': ' + str(error)
        raise
    finally:
        for client in tuple(clients): close_client(client, cause)
        selector.close(); server.close()
        if record: record.close()
        path.unlink(missing_ok=True)
        pending_path.unlink(missing_ok=True)
        directory.rmdir()
        print(json.dumps({'kind':'controller_relay_end','cause':cause,'packets':packets,
                          'rejected_clients':rejected_clients,'dropped_clients':dropped_clients,
                          'elapsed_seconds':time.monotonic()-started}), flush=True)

if __name__ == '__main__':
    main()
