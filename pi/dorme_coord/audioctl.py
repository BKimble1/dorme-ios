"""DORM-E audio control (2026-11-30). Run on the robot as the dorme user:
  sudo -u dorme PYTHONPATH=/opt/dorme/coord python3 -m dorme_coord.audioctl status
  ... audioctl volume 60          ... audioctl max 85        ... audioctl mute on|off
  ... audioctl replies on|off     ... audioctl play resp_happy [reply|ack|ambient|safety]     ... audioctl flush
Talks to dorme-listen over /run/dorme-audio/control.sock. Settings persist in /var/lib/dorme-audio/settings.json.
"""
import json
import os
import socket
import sys

SOCK = os.environ.get("DORME_AUDIO_SOCK", "/run/dorme-audio/control.sock")


def call(req, timeout=3.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf.decode())


def main(argv):
    if not argv or argv[0] == "status":
        req = {"cmd": "status"}
    elif argv[0] == "volume":
        req = {"cmd": "set", "volume": int(argv[1])}
    elif argv[0] == "max":
        req = {"cmd": "set", "max_volume": int(argv[1])}
    elif argv[0] in ("mute", "replies"):
        req = {"cmd": "set", ("muted" if argv[0] == "mute" else "voice_replies"): argv[1] == "on"}
    elif argv[0] == "play":
        req = {"cmd": "play", "name": argv[1], "kind": argv[2] if len(argv) > 2 else "reply"}
    elif argv[0] == "flush":
        req = {"cmd": "flush"}
    else:
        print(__doc__)
        return 2
    print(json.dumps(call(req), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
