"""Maintenance lock (2026-11-29): no motion while DORM-E is being provisioned, updated or reflashed.

Two sources, both checked by the coordinator before any drive or motion task:
  * internal reasons the coordinator sets itself (a Wi-Fi switch it forwarded, Bluetooth provisioning, the
    maintenance network starting), each with an expiry;
  * the lock file LOCK_FILE, written by root tools: `python3 -m dorme_coord.maint run --reason update -- <cmd>`
    (install_coordinator.sh uses it) and dorme_robot/tools/esp_flash.py. Every entry has an expiry (at most
    MAX_S), so a crashed tool cannot lock the robot forever, and the file lives in /run (gone at reboot).

While locked the coordinator refuses drive/motion with ack code MAINTENANCE, stops anything moving, and withholds
pi_ready, which makes the ESP32 refuse new moves (NOTREADY) on its own. The ESP32 firmware is unchanged; during
esp_flash the SVC hold keeps MOT_EN low as before.

CLI (root on the Pi):
  python3 -m dorme_coord.maint status
  python3 -m dorme_coord.maint on  --reason update [--minutes 30]
  python3 -m dorme_coord.maint off --reason update
  python3 -m dorme_coord.maint run --reason esp-flash [--minutes 30] -- python3 /opt/dorme/tools/esp_flash.py
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

LOCK_DIR = Path("/run/dorme-maint")
LOCK_FILE = LOCK_DIR / "lock.json"
MAX_S = 2 * 3600
REASONS = ("update", "esp-flash", "wifi", "provisioning", "hotspot", "manual")


def read_lock(path=LOCK_FILE, now=None):
    """-> {reason: {"until": epoch, "note": str}} with expired entries dropped."""
    now = time.time() if now is None else now
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for reason, entry in (data.get("reasons") or {}).items():
        try:
            until = float(entry.get("until"))
        except (TypeError, ValueError, AttributeError):
            continue
        if until > now:
            out[str(reason)] = {"until": min(until, now + MAX_S), "note": str(entry.get("note") or "")[:80]}
    return out


def write_lock(reasons, path=LOCK_FILE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import grp
        os.chown(path.parent, 0, grp.getgrnam("dorme").gr_gid)
        os.chmod(path.parent, 0o750)
    except (ImportError, KeyError, PermissionError, OSError):
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"reasons": reasons}))
    os.chmod(tmp, 0o640)
    try:
        import grp
        os.chown(tmp, 0, grp.getgrnam("dorme").gr_gid)
    except (ImportError, KeyError, PermissionError, OSError):
        pass
    os.replace(tmp, path)


def set_reason(reason, seconds, note="", path=LOCK_FILE):
    reasons = read_lock(path)
    reasons[reason] = {"until": time.time() + max(1, min(MAX_S, int(seconds))), "note": note}
    write_lock(reasons, path)
    return reasons


def clear_reason(reason, path=LOCK_FILE):
    reasons = read_lock(path)
    reasons.pop(reason, None)
    write_lock(reasons, path)
    return reasons


class Maintenance:
    """Coordinator side: internal reasons + the root lock file (re-read at most once a second)."""

    def __init__(self, path=LOCK_FILE, clock=time.time):
        self.path, self.clock = path, clock
        self.internal = {}
        self._file, self._read_at = {}, 0.0

    def hold(self, reason, seconds, note=""):
        self.internal[reason] = {"until": self.clock() + max(1, min(MAX_S, seconds)), "note": note}

    def release(self, reason):
        self.internal.pop(reason, None)

    def reasons(self):
        now = self.clock()
        if now - self._read_at >= 1.0:
            self._file, self._read_at = read_lock(self.path, now), now
        self.internal = {k: v for k, v in self.internal.items() if v["until"] > now}
        merged = dict(self._file)
        merged.update(self.internal)
        return {k: v for k, v in merged.items() if v["until"] > now}

    def active(self):
        return bool(self.reasons())

    def view(self):
        now = self.clock()
        return {"active": self.active(),
                "reasons": [{"reason": k, "left_s": int(v["until"] - now), "note": v["note"]}
                            for k, v in sorted(self.reasons().items())]}


def parse_cli(argv):
    """Options, then an optional `-- command...` (2026-11-29: an argparse REMAINDER positional swallowed the options
    after the action, so `on --reason manual --minutes 2` silently became manual/30 min; found on the Pi)."""
    argv = list(argv)
    cmd = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    parser = argparse.ArgumentParser(description="DORM-E maintenance lock (no motion while held)",
                                     usage="maint {status,on,off,run} [--reason R] [--minutes M] [--note N] [-- cmd ...]")
    parser.add_argument("action", choices=("status", "on", "off", "run"))
    parser.add_argument("--reason", default="manual", choices=REASONS)
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    args.cmd = cmd
    if args.action == "run" and not cmd:
        parser.error("run needs a command after --")
    if args.action != "run" and cmd:
        parser.error("only run takes a command")
    return args


def main(argv=None):  # pragma: no cover - root CLI on the Pi
    args = parse_cli(sys.argv[1:] if argv is None else argv)
    if args.action == "status":
        print(json.dumps(read_lock(), indent=1))
        return 0
    if args.action == "on":
        set_reason(args.reason, args.minutes * 60, args.note)
        print(f"maintenance on ({args.reason}, {args.minutes:g} min): motion refused")
        return 0
    if args.action == "off":
        clear_reason(args.reason)
        print(f"maintenance {args.reason} cleared")
        return 0
    cmd = args.cmd
    set_reason(args.reason, args.minutes * 60, args.note or " ".join(cmd)[:80])
    time.sleep(1.5)                 # the coordinator re-reads the file once a second; let it stop first
    try:
        return subprocess.call(cmd)
    finally:
        clear_reason(args.reason)


if __name__ == "__main__":
    sys.exit(main())
