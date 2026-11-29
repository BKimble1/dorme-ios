"""dorme-ble: Pi Bluetooth LE peripheral for nearby discovery, setup and basic status.

UNTESTED ON HARDWARE. Written against BlueZ's documented D-Bus GATT API (the pattern of BlueZ's
test/example-gatt-server) and needs python3-dbus and python3-gi, which Raspberry Pi OS normally
ships. It is a separate process so a BlueZ problem cannot stall the coordinator.

GATT service DORM-E (UUIDs in api.py):
  status  read/notify  compact JSON <= 180 bytes, refreshed every 2 s from the coordinator
  setup   read         how to reach the Wi-Fi API: {"v":1,"port":8080,"addrs":[...],"bonjour":"_dorme._tcp"}
  command write        "STOP" -> POST /api/v1/stop;  "CODE" -> robot screen shows the pairing code + QR
  wifi    write        sealed Wi-Fi details (provision.py), sent as chunks: byte 0 = index << 1 | last
  result  read/notify  {"ok": true/false/null, "ssid", "ipv4", "message"} after a Wi-Fi setup
  pair    write/read/notify  (2026-11-26) phone writes framed chunks: its X25519 key (32) | phone name (UTF-8);
          the robot notifies one byte (1 ready, 0 refused) and the phone reads (long read, <= 512 bytes):
          0x01 | robot key | nonce | sealed welcome (token + addresses)   or   0x00 | {"code","message"} JSON
  networks read/notify  {"n":[[ssid, signal %, security letter], ...]} after a "SCAN" command (<= 500 bytes)
  (2026-11-29, network provisioning and recovery)
  pair    also takes  phone key (32) | 0x01 | session id (8 ASCII): a phone that paired before re-opens a session
          with its token, no code on the screen (provision.ble_resume). Reply as step 2: 0x01 | sealed welcome.
  sealedcmd   write  framed chunks: phone key | nonce | AES-GCM(session key, {"op", ...}) (provision.open_command)
  sealedreply read/notify  1-byte ready, then long read: nonce | AES-GCM(reply)
  netinfo read  {"mac", "st" (online/searching/offline/hotspot), "ssid", "ip", "off" (s), "ap", "pol", "mt"}: public,
          so the MAC can be read for campus registration before DORM-E is on any network

Nothing here can drive the robot. Wi-Fi details only open with the token from the robot's on-screen QR.
Run: sudo python3 -m dorme_coord.ble_bridge [--api http://127.0.0.1:8080]
"""
import argparse
import json
import socket
import sys
import time
import urllib.error
import urllib.request

from . import api
from .util import atomic_write_json


def status_payload(state, max_bytes=api.BLE_MAX_PAYLOAD):
    """Compact status for the BLE status characteristic. Shrinks until it fits max_bytes."""
    b = state.get("battery", {})
    task = state.get("task") or {}
    fault = (state.get("fault") or {}).get("active") or {}
    full = {
        "v": api.API_VERSION,
        "n": state.get("robot", {}).get("name", "DORM-E"),
        "sim": 1 if state.get("robot", {}).get("simulated") else 0,
        "bv": b.get("voltage_v"),                       # volts at the logic rail, or null
        "esp": state.get("connection", {}).get("esp32"),
        "mo": state.get("motion", {}).get("state"),
        "bench": 1 if state.get("robot", {}).get("bench_mode") else 0,
        "f": fault.get("code"),
        "t": task.get("action") if task.get("state") in ("pending", "running") else None,
        "tp": task.get("progress") if task.get("state") == "running" else None,
        "s": state.get("seq"),
        "w": (state.get("network") or {}).get("wifi_ssid"),
        "ip": ((state.get("network") or {}).get("ipv4") or [None])[0],
        "h": (state.get("health") or {}).get("overall"),
    }
    for drop in (None, "tp", "t", "s", "sim", "h"):
        if drop:
            full.pop(drop, None)
        data = json.dumps(full, separators=(",", ":")).encode()
        if len(data) <= max_bytes:
            return data
    return json.dumps({"v": api.API_VERSION, "f": full.get("f"), "mo": full.get("mo")}, separators=(",", ":")).encode()


def setup_payload(port, addrs):
    data = {"v": api.API_VERSION, "port": port, "addrs": addrs[:3], "bonjour": api.BONJOUR_TYPE}
    out = json.dumps(data, separators=(",", ":")).encode()
    while len(out) > api.BLE_MAX_PAYLOAD and data["addrs"]:
        data["addrs"].pop()
        out = json.dumps(data, separators=(",", ":")).encode()
    return out


def local_addresses():
    addrs = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in addrs:
                addrs.append(ip)
    except OSError:
        pass
    return addrs


def fetch_state(base):
    with urllib.request.urlopen(base + "/api/v1/state", timeout=2) as resp:
        return json.loads(resp.read())


def post_json(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read())
        except ValueError:
            return {"ok": False, "code": str(exc.code)}


def get_json(base, path):
    with urllib.request.urlopen(base + path, timeout=4) as resp:
        return json.loads(resp.read())


class ChunkAssembler:
    """Reassembles framed writes: byte 0 = index << 1 | last-flag, rest = data. Index restarts at 0."""

    def __init__(self, limit=1024):
        self.parts, self.limit = [], limit

    def feed(self, data):
        if not data:
            return None
        index, last = data[0] >> 1, data[0] & 1
        if index == 0:
            self.parts = []
        if index != len(self.parts):
            self.parts = []
            return None
        self.parts.append(bytes(data[1:]))
        if sum(len(p) for p in self.parts) > self.limit:
            self.parts = []
            return None
        if last:
            blob, self.parts = b"".join(self.parts), []
            return blob
        return None


def networks_payload(networks, limit=500):
    """[[ssid, signal, 'o'pen/'p'assword/'e'nterprise], ...] strongest first, trimmed to fit one long read."""
    rows, seen = [], set()
    for n in sorted(networks or [], key=lambda n: -(n.get("signal") or 0)):
        ssid = n.get("ssid")
        if not ssid or ssid in seen or ssid.startswith("DORM-E-"):
            continue
        seen.add(ssid)
        rows.append([ssid[:32], n.get("signal"), (n.get("security") or "p")[0]])
    while True:
        out = json.dumps({"n": rows}, separators=(",", ":"), ensure_ascii=False).encode()
        if len(out) <= limit or not rows:
            return out
        rows.pop()


def pair_reply(reply):
    """Coordinator answer to /api/v1/ble/hello -> the bytes the phone reads from the pair characteristic."""
    import base64
    if reply.get("ok") and (reply.get("result") or {}).get("blob"):
        return b"\x01" + base64.b64decode(reply["result"]["blob"])
    if reply.get("ok") and (reply.get("result") or {}).get("robot_pub"):      # step 1: the code is on the screen
        return b"\x02" + base64.b64decode(reply["result"]["robot_pub"])
    err = {"code": reply.get("code") or "REFUSED", "message": (reply.get("message") or "")[:160]}
    return b"\x00" + json.dumps(err, separators=(",", ":")).encode()


def result_payload(res, limit=api.BLE_MAX_PAYLOAD):
    """Wi-Fi join outcome for the result characteristic. CERT_UNTRUSTED details travel as a sealed command
    (wifi.pending_cert), so this only says which step failed."""
    out = {k: res.get(k) for k in ("ok", "ssid", "ipv4", "reason", "message") if res.get(k) is not None}
    if not out:
        return {"ok": None}
    while len(json.dumps(out, separators=(",", ":")).encode()) > limit:
        if out.get("message") and len(out["message"]) > 20:
            out["message"] = out["message"][: max(20, len(out["message"]) - 40)]
        elif out.get("ipv4") and len(out["ipv4"]) > 1:
            out["ipv4"] = out["ipv4"][:1]
        else:
            out.pop("message", None)
            break
    return out


def send_stop(base):
    req = urllib.request.Request(base + "/api/v1/stop", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=2) as resp:
        return json.loads(resp.read())


def main():  # pragma: no cover - needs BlueZ
    parser = argparse.ArgumentParser(description="DORM-E BLE bridge (untested on hardware)")
    parser.add_argument("--api", default="http://127.0.0.1:8080")
    parser.add_argument("--status-file", default="/run/dorme/ble.json")
    parser.add_argument("--name", default="DORM-E")
    args = parser.parse_args()
    try:
        import dbus
        import dbus.mainloop.glib
        import dbus.service
        from gi.repository import GLib
    except ImportError as exc:
        atomic_write_json(args.status_file, {"state": "unavailable", "reason": f"Missing {exc.name}", "updated_at": time.time()})
        sys.exit(f"dorme-ble needs python3-dbus and python3-gi: {exc}")

    BLUEZ = "org.bluez"
    GATT_MGR, ADV_MGR = "org.bluez.GattManager1", "org.bluez.LEAdvertisingManager1"
    PROPS, OM = "org.freedesktop.DBus.Properties", "org.freedesktop.DBus.ObjectManager"
    GATT_SVC, GATT_CHR = "org.bluez.GattService1", "org.bluez.GattCharacteristic1"

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM)
    adapter = next((path for path, ifaces in om.GetManagedObjects().items() if GATT_MGR in ifaces), None)
    if not adapter:
        atomic_write_json(args.status_file, {"state": "unavailable", "reason": "No BLE adapter", "updated_at": time.time()})
        sys.exit("No Bluetooth adapter with GATT support")
    import glob
    for rf in glob.glob("/sys/class/rfkill/rfkill*"):     # this Pi booted with Bluetooth soft-blocked (2026-11-25)
        try:
            if open(rf + "/type").read().strip() == "bluetooth" and open(rf + "/soft").read().strip() == "1":
                with open(rf + "/soft", "w") as fh:
                    fh.write("0")
                time.sleep(1.0)
        except OSError:
            pass
    try:      # the adapter boots powered off on this Pi (2026-11-25); advertising needs it on
        dbus.Interface(bus.get_object(BLUEZ, adapter), PROPS).Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
    except dbus.DBusException as exc:
        print(f"dorme-ble: could not power the adapter: {exc}", flush=True)

    class Characteristic(dbus.service.Object):
        def __init__(self, path, uuid, flags, service_path, reader=None, writer=None):
            self.path, self.uuid, self.flags = path, uuid, flags
            self.service_path, self.reader, self.writer = service_path, reader, writer
            self.notifying = False
            dbus.service.Object.__init__(self, bus, path)

        def props(self):
            return {GATT_CHR: {"Service": dbus.ObjectPath(self.service_path), "UUID": self.uuid,
                               "Flags": dbus.Array(self.flags, signature="s")}}

        @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            return self.props()[GATT_CHR]

        @dbus.service.method(GATT_CHR, in_signature="a{sv}", out_signature="ay")
        def ReadValue(self, options):
            # BlueZ splits long reads (> MTU) into several ReadValue calls with an "offset" (2026-11-26)
            offset = int(options.get("offset", 0)) if options else 0
            return dbus.Array(self.reader()[offset:], signature="y")

        @dbus.service.method(GATT_CHR, in_signature="aya{sv}")
        def WriteValue(self, value, options):
            if self.writer:
                self.writer(bytes(value))

        @dbus.service.method(GATT_CHR)
        def StartNotify(self):
            self.notifying = True

        @dbus.service.method(GATT_CHR)
        def StopNotify(self):
            self.notifying = False

        @dbus.service.signal(PROPS, signature="sa{sv}as")
        def PropertiesChanged(self, interface, changed, invalidated):
            pass

        def notify(self, data):
            if self.notifying:
                self.PropertiesChanged(GATT_CHR, {"Value": dbus.Array(data, signature="y")}, [])

    class Service(dbus.service.Object):
        def __init__(self, path, uuid, chars):
            self.path, self.uuid, self.chars = path, uuid, chars
            dbus.service.Object.__init__(self, bus, path)

        @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            return {"UUID": self.uuid, "Primary": True}

    class App(dbus.service.Object):
        def __init__(self, services):
            self.services = services
            dbus.service.Object.__init__(self, bus, "/dorme")

        @dbus.service.method(OM, out_signature="a{oa{sa{sv}}}")
        def GetManagedObjects(self):
            out = {}
            for svc in self.services:
                out[dbus.ObjectPath(svc.path)] = {GATT_SVC: {"UUID": svc.uuid, "Primary": True}}
                for ch in svc.chars:
                    out[dbus.ObjectPath(ch.path)] = ch.props()
            return out

    class Advert(dbus.service.Object):
        def __init__(self):
            self.path = "/dorme/adv0"
            dbus.service.Object.__init__(self, bus, self.path)

        @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            return {"Type": "peripheral", "ServiceUUIDs": dbus.Array([api.BLE_SERVICE_UUID], signature="s"),
                    "LocalName": args.name, "Includes": dbus.Array(["tx-power"], signature="s")}

        @dbus.service.method("org.bluez.LEAdvertisement1")
        def Release(self):
            pass

    cache = {"status": b'{"v":1}', "state": None, "result": b'{"ok":null}', "addrs": [],
             "pair": b"\x00{}", "networks": b'{"n":[]}', "reply": b"\x00{}"}
    assembler = ChunkAssembler()
    pair_assembler = ChunkAssembler(limit=200)
    import threading

    def in_background(work, done):
        """Blocking HTTP off the GLib loop; `done(result)` runs back on the loop."""
        def run():
            try:
                result = work()
            except (OSError, ValueError) as exc:
                result = exc
            GLib.idle_add(lambda: (done(result), False)[1])
        threading.Thread(target=run, daemon=True).start()

    def on_pair(data):
        blob = pair_assembler.feed(data)
        if blob is None:
            return
        import base64
        if len(blob) < 32:
            cache["pair"] = pair_reply({"code": "BAD_REQUEST"})
            pair_chr.notify(b"\x00")
            return
        path = "/api/v1/ble/hello"
        if len(blob) >= 65 and blob[32] == 0:            # step 2: pub | 0x00 | proof(32)
            body = {"pub": base64.b64encode(blob[:32]).decode(), "proof": base64.b64encode(blob[33:65]).decode()}
        elif len(blob) == 41 and blob[32] == 1:          # resume: pub | 0x01 | session id (8 hex)
            body = {"pub": base64.b64encode(blob[:32]).decode(), "sid": blob[33:41].decode("ascii", "replace")}
            path = "/api/v1/ble/resume"
        else:                                            # step 1: pub | name
            body = {"pub": base64.b64encode(blob[:32]).decode(), "name": blob[32:72].decode("utf-8", "replace")}

        def done(reply):
            if isinstance(reply, Exception):
                reply = {"ok": False, "code": "UNAVAILABLE", "message": "Robot service not answering"}
            cache["pair"] = pair_reply(reply)
            pair_chr.notify(cache["pair"][:1])
        in_background(lambda: post_json(args.api, path, body), done)

    def scan():
        def done(res):
            if not isinstance(res, Exception):
                cache["networks"] = networks_payload(res.get("networks"))
            networks_chr.notify(b"\x01")
        in_background(lambda: get_json(args.api, "/api/v1/ble/scan"), done)

    def on_command(data):
        word = data.strip().upper()
        try:
            if word == b"STOP":
                send_stop(args.api)
            elif word == b"CODE":
                post_json(args.api, "/api/v1/ble/code", {})
            elif word == b"SCAN":
                scan()
        except OSError:
            pass

    def set_result(obj):
        cache["result"] = json.dumps(result_payload(obj), separators=(",", ":")).encode()
        result_chr.notify(cache["result"])

    def poll_result(tries=[0]):
        try:
            res = get_json(args.api, "/api/v1/ble/result")
        except (OSError, ValueError):
            res = {"ok": None}
        if res.get("ok") is None and tries[0] < 60:
            tries[0] += 1
            return True                      # keep polling every 2 s while the switch runs (join 30 s + rollback 40 s)
        tries[0] = 0
        if res.get("ok") is None:
            res = {"ok": False, "message": "No result after 110 s. If DORM-E's Wi-Fi did not change, try again."}
        set_result(result_payload(res))
        return False

    def on_wifi(data):
        blob = assembler.feed(data)
        if blob is None:
            return
        import base64
        try:
            reply = post_json(args.api, "/api/v1/ble/wifi", {"blob": base64.b64encode(blob).decode()})
        except OSError:
            reply = {"ok": False, "message": "Robot service not answering"}
        if reply.get("ok"):
            set_result({"ok": None, "message": "Joining"})
            GLib.timeout_add_seconds(2, poll_result)
        else:
            set_result({"ok": False, "message": reply.get("message") or reply.get("code") or "Refused"})

    cmd_assembler = ChunkAssembler(limit=700)

    def on_sealed_cmd(data):
        blob = cmd_assembler.feed(data)
        if blob is None:
            return
        import base64

        def done(reply):
            if isinstance(reply, Exception) or not reply.get("ok"):
                cache["reply"] = b"\x00" + json.dumps({"code": (reply.get("code") if isinstance(reply, dict) else None)
                                                        or "UNAVAILABLE"}).encode()
            else:
                cache["reply"] = b"\x01" + base64.b64decode(reply["result"]["blob"])
            reply_chr.notify(cache["reply"][:1])
        in_background(lambda: post_json(args.api, "/api/v1/ble/cmd", {"blob": base64.b64encode(blob).decode()}), done)

    def netinfo():
        try:
            data = json.dumps(get_json(args.api, "/api/v1/ble/netinfo"), separators=(",", ":")).encode()
        except (OSError, ValueError):
            data = b'{"v":1,"err":"coordinator"}'
        return data[:api.BLE_MAX_PAYLOAD]

    svc_path = "/dorme/service0"
    status_chr = Characteristic(svc_path + "/char0", api.BLE_STATUS_UUID, ["read", "notify"], svc_path,
                                reader=lambda: cache["status"])
    setup_chr = Characteristic(svc_path + "/char1", api.BLE_SETUP_UUID, ["read"], svc_path,
                               reader=lambda: setup_payload(int(args.api.rsplit(":", 1)[-1]), cache["addrs"] or local_addresses()))
    cmd_chr = Characteristic(svc_path + "/char2", api.BLE_COMMAND_UUID, ["write"], svc_path, writer=on_command)
    wifi_chr = Characteristic(svc_path + "/char3", api.BLE_WIFI_UUID, ["write"], svc_path, writer=on_wifi)
    result_chr = Characteristic(svc_path + "/char4", api.BLE_RESULT_UUID, ["read", "notify"], svc_path,
                                reader=lambda: cache["result"])
    pair_chr = Characteristic(svc_path + "/char5", api.BLE_PAIR_UUID, ["read", "write", "notify"], svc_path,
                              reader=lambda: cache["pair"], writer=on_pair)
    networks_chr = Characteristic(svc_path + "/char6", api.BLE_NETWORKS_UUID, ["read", "notify"], svc_path,
                                  reader=lambda: cache["networks"])
    sealed_chr = Characteristic(svc_path + "/char7", api.BLE_SEALED_CMD_UUID, ["write"], svc_path,
                                writer=on_sealed_cmd)
    reply_chr = Characteristic(svc_path + "/char8", api.BLE_SEALED_REPLY_UUID, ["read", "notify"], svc_path,
                               reader=lambda: cache["reply"])
    netinfo_chr = Characteristic(svc_path + "/char9", api.BLE_NETINFO_UUID, ["read"], svc_path, reader=netinfo)
    app = App([Service(svc_path, api.BLE_SERVICE_UUID,
                       [status_chr, setup_chr, cmd_chr, wifi_chr, result_chr, pair_chr, networks_chr,
                        sealed_chr, reply_chr, netinfo_chr])])
    advert = Advert()

    reg = {"adv": None, "gatt": None}        # None = pending, True = accepted, str = BlueZ error

    def report(state, reason=None):
        if state == "advertising" and reg["adv"] is not True:
            state, reason = ("error", reg["adv"]) if isinstance(reg["adv"], str) else ("starting", reason)
        atomic_write_json(args.status_file, {"state": state, "reason": reason, "updated_at": time.time()})

    def registered(kind, ok):
        reg[kind] = True if ok is True else str(ok)[:80]

    def refresh():
        try:
            state = fetch_state(args.api)
            cache["status"] = status_payload(state)
            net = state.get("network") or {}
            cache["addrs"] = list(net.get("ipv4") or []) + list((net.get("remote") or {}).get("ips") or [])
            report("advertising")
        except (OSError, ValueError):
            cache["status"] = json.dumps({"v": 1, "err": "coordinator"}).encode()
            report("advertising", "Coordinator not answering")
        status_chr.notify(cache["status"])
        return True

    gatt = dbus.Interface(bus.get_object(BLUEZ, adapter), GATT_MGR)
    adv = dbus.Interface(bus.get_object(BLUEZ, adapter), ADV_MGR)
    gatt.RegisterApplication("/dorme", {}, reply_handler=lambda: registered("gatt", True),
                             error_handler=lambda e: registered("gatt", e))
    adv.RegisterAdvertisement(advert.path, {}, reply_handler=lambda: registered("adv", True),
                              error_handler=lambda e: registered("adv", e))
    GLib.timeout_add_seconds(2, refresh)
    refresh()
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
