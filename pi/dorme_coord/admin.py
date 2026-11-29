"""dorme-admin: the one small root helper (2026-11-25; network provisioning rev 2026-11-29).

The coordinator stays unprivileged and sandboxed. Listens on /run/dorme-admin/admin.sock (root:dorme 0660).
One JSON request per line, one JSON reply per line. Only these operations exist; anything else is refused:

  wifi.status                       active connection, SSID, addresses, the radio's MAC (for campus registration)
  wifi.scan                         visible networks (ssid, signal %, security)
  wifi.saved                        saved profiles (names, security kind, whether an enterprise one checks its server;
                                    never secrets)
  wifi.add    {ssid, psk? | eap?, sae?, hidden?, priority?, connect?}
              writes a root-only NetworkManager keyfile (secrets never on a command line), reloads, and with
              connect=true switches in the background, ROLLING BACK to the previous network if the new one does not
              come up within 30 s. Enterprise (netcfg.normalise_eap) always checks the server certificate.
  wifi.result                       outcome of the last switch (CERT_UNTRUSTED carries the certificate to review)
  wifi.pending_cert                 the server certificate the last enterprise join saw and did not trust
  wifi.trust  {ssid, sha256}        pin that certificate (after the owner compared it) and join again
  wifi.priority {ssid, priority}    order of saved networks (higher first)
  wifi.forget {ssid}                refuses the network in use unless force=true
  wifi.diagnose                     step-by-step connection check (netcfg.evaluate_diagnosis)
  wifi.presets                      known networks from /etc/dorme/network_presets.json (domain, method, hints)
  net.state                         recovery state: online / searching / offline / hotspot, policy, MAC
  net.policy {hotspot}              maintenance-network policy: on_request (default) | auto | off
  hotspot.info / hotspot.start {minutes} / hotspot.stop    the robot's own maintenance network
  service.restart {unit}            only dorme-linkd, dorme-coordinator, dorme-face, dorme-ble
  system.reboot / system.poweroff   normal systemd paths (shutdown hook included)
  remote.up                         `tailscale up`; returns the sign-in URL
  bluetooth.on                      unblock + power the adapter

Maintenance network (2026-11-26, policy rev 2026-11-29): "DORM-E-xxxx", WPA2, NetworkManager shared mode,
robot = 10.42.0.1. Default policy is on_request: it starts only while a paired phone has asked for it (Bluetooth
or app, at most 60 min), because campus networks commonly forbid personal access points. "auto" restores the old behaviour (start after 120 s with no saved Wi-Fi).
/etc/dorme/no-hotspot (old flag) still means "off". Bluetooth recovery does not need the hotspot at all.

Run (root): python3 -m dorme_coord.admin [--socket /run/dorme-admin/admin.sock]
"""
import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path

from . import netcfg
from .netcfg import NetError as AdminError, check_secret, check_ssid, keyfile_escape, nm_fields  # noqa: F401

log = logging.getLogger("dorme-admin")
SOCKET = "/run/dorme-admin/admin.sock"
KEYFILE_DIR = Path("/etc/NetworkManager/system-connections")
RUN_DIR = Path("/run/dorme-admin")
RESULT_FILE = RUN_DIR / "wifi_result.json"
PENDING_CERT_FILE = RUN_DIR / "pending_cert.json"
NET_STATE_FILE = RUN_DIR / "net_state.json"
POLICY_FILE = Path("/etc/dorme/network.json")
SERVICES = {"dorme-linkd", "dorme-coordinator", "dorme-face", "dorme-ble"}
CA_BUNDLE = netcfg.CA_BUNDLE
SWITCH_TIMEOUT_S = 30
HOTSPOT_ID = "dorme-hotspot"
HOTSPOT_FILE = KEYFILE_DIR / "dorme-hotspot.nmconnection"
HOTSPOT_OFF_FLAG = Path("/etc/dorme/no-hotspot")
HOTSPOT_IP = "10.42.0.1"
SWITCH_BUSY = {"until": 0.0}
RECOVERY = netcfg.Recovery()


def run(*cmd, timeout=20, check=False):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if check:
            raise AdminError(f"{cmd[0]} failed: {exc.__class__.__name__}")
        return 1, ""
    if check and p.returncode != 0:
        raise AdminError((p.stderr or p.stdout or f"{cmd[0]} failed").strip()[:200])
    return p.returncode, p.stdout


def write_private(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def build_keyfile(conn_id, ssid, psk=None, eap=None, hidden=False, priority=0, sae=False):
    """Kept for callers and tests from before 2026-11-29; enterprise settings are validated here."""
    if eap is not None and "method" not in eap:
        eap = netcfg.normalise_eap(eap, ssid)
    return netcfg.build_keyfile(conn_id, ssid, psk=psk, eap=eap, hidden=hidden, priority=priority, sae=sae)


# ------------------------------------------------------------------ policy
def load_policy():
    if HOTSPOT_OFF_FLAG.exists():
        return "off"
    try:
        value = json.loads(POLICY_FILE.read_text()).get("hotspot")
    except (OSError, ValueError, AttributeError):
        value = None
    return value if value in netcfg.HOTSPOT_POLICIES else netcfg.DEFAULT_POLICY


def save_policy(value):
    if value not in netcfg.HOTSPOT_POLICIES:
        raise AdminError("Policy must be on_request, auto or off.")
    try:
        data = json.loads(POLICY_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    data["hotspot"] = value
    write_private(POLICY_FILE, json.dumps(data, indent=1), 0o644)
    if value != "off" and HOTSPOT_OFF_FLAG.exists():
        HOTSPOT_OFF_FLAG.unlink()
    RECOVERY.policy = value
    if value == "off":
        RECOVERY.cancel_request()
    return {"hotspot": value}


# ------------------------------------------------------------------ status
def wlan_mac():
    _, out = run("ip", "-j", "link", "show", "wlan0")
    return netcfg.mac_from_ip_link(out)


def wifi_status():
    _, out = run("nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active")
    active = [nm_fields(l) for l in out.splitlines() if l]
    wifi = next((a[0] for a in active if len(a) > 2 and a[1] == "802-11-wireless" and a[2] == "wlan0"), None)
    _, out = run("nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi")
    cur = next((nm_fields(l) for l in out.splitlines() if l.startswith("yes:")), None)
    _, addr = run("ip", "-4", "-o", "addr", "show", "wlan0")
    ips = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", addr)
    mac = wlan_mac()
    return {"connection": wifi, "ssid": cur[1] if cur and wifi != HOTSPOT_ID else None,
            "signal": int(cur[2]) if cur and cur[2].isdigit() else None, "ipv4": ips,
            "mac": mac, "mac_random": netcfg.mac_is_random(mac) if mac else None,
            "hotspot_active": wifi == HOTSPOT_ID}


def wifi_scan():
    _, out = run("nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "auto", timeout=25)
    best = {}
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) < 3 or not f[0]:
            continue
        sig = int(f[1]) if f[1].isdigit() else 0
        sec = f[2]
        kind = "enterprise" if "802.1X" in sec else ("open" if sec in ("", "--") else
                                                     ("wpa3" if "SAE" in sec and "WPA2" not in sec else "password"))
        if f[0] not in best or sig > best[f[0]]["signal"]:
            best[f[0]] = {"ssid": f[0], "signal": sig, "security": kind}
            preset = netcfg.preset_public(f[0])
            if preset:
                best[f[0]]["preset"] = preset
    return {"networks": sorted(best.values(), key=lambda n: -n["signal"])[:25]}


def wifi_saved():
    _, out = run("nmcli", "-t", "-f", "NAME,TYPE,AUTOCONNECT-PRIORITY", "connection", "show")
    saved = []
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) >= 3 and f[1] == "802-11-wireless" and f[0] != HOTSPOT_ID:
            _, detail = run("nmcli", "-g", "802-11-wireless.ssid,802-11-wireless-security.key-mgmt,802-1x.ca-cert,"
                            "802-1x.domain-suffix-match,connection.timestamp", "connection", "show", f[0])
            vals = (detail.splitlines() + [""] * 5)[:5]
            kind, verified = netcfg.profile_security(vals[1], vals[2], vals[3])
            saved.append({"name": f[0], "ssid": vals[0].strip() or f[0],
                          "priority": int(f[2]) if f[2].lstrip("-").isdigit() else 0,
                          "security": kind, "verified": verified,
                          "pinned": vals[2].strip().startswith(netcfg.PINNED_CA_DIR),
                          "last_used": int(vals[4]) if vals[4].strip().isdigit() and int(vals[4]) > 0 else None})
    saved.sort(key=lambda s: -s["priority"])
    return {"saved": saved}


def _profiles_for(ssid):
    return [s["name"] for s in wifi_saved()["saved"] if s["ssid"] == ssid]


def write_result(data):
    write_private(RESULT_FILE, json.dumps(dict(data, at=time.time())), 0o600)


# ------------------------------------------------------------------ maintenance network
def hotspot_keyfile(ssid, psk):
    return "\n".join([
        "[connection]", f"id={HOTSPOT_ID}", f"uuid={uuid.uuid4()}", "type=wifi", "autoconnect=false",
        "interface-name=wlan0", "",
        "[wifi]", "mode=ap", f"ssid={keyfile_escape(ssid)}", "band=bg", "channel=6", "",
        "[wifi-security]", "key-mgmt=wpa-psk", "proto=rsn", "pairwise=ccmp", "group=ccmp", "pmf=1",
        f"psk={keyfile_escape(psk)}", "",
        "[ipv4]", "method=shared", f"address1={HOTSPOT_IP}/24", "",
        "[ipv6]", "method=ignore", ""])


def read_keyfile_value(text, section, key):
    current = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
        elif current == section and line.startswith(key + "="):
            return line.split("=", 1)[1]
    return None


def hotspot_info(create=True):
    """Name and password of the robot's own network; creates the root-only profile the first time."""
    if HOTSPOT_FILE.exists():
        text = HOTSPOT_FILE.read_text()
        ssid, psk = read_keyfile_value(text, "wifi", "ssid"), read_keyfile_value(text, "wifi-security", "psk")
    elif create:
        import secrets
        try:
            tag = Path("/etc/machine-id").read_text().strip()[-4:].upper()
        except OSError:
            tag = secrets.token_hex(2).upper()
        ssid = f"DORM-E-{tag}"
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"      # no look-alike characters, easy to type
        psk = "".join(secrets.choice(alphabet) for _ in range(12))
        fd = os.open(HOTSPOT_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(hotspot_keyfile(ssid, psk))
        run("nmcli", "connection", "load", str(HOTSPOT_FILE))
    else:
        return {"ssid": None}
    return {"ssid": ssid, "psk": psk, "ip": HOTSPOT_IP, "active": wlan_connection() == HOTSPOT_ID,
            "policy": RECOVERY.policy, "fallback": RECOVERY.policy == "auto",
            "request_left_s": RECOVERY.request_left_s()}


def wlan_connection():
    """Name of the connection active on wlan0, or None."""
    _, out = run("nmcli", "-t", "-f", "DEVICE,STATE,CONNECTION", "device")
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) >= 3 and f[0] == "wlan0" and f[1].startswith("connected"):
            return f[2] or None
    return None


def hotspot_has_guests():
    rc, out = run("iw", "dev", "wlan0", "station", "dump")
    if rc == 0:
        return "Station" in out
    _, out = run("ip", "neigh", "show", "dev", "wlan0")
    return any(state in out for state in ("REACHABLE", "DELAY", "PROBE"))


def write_net_state(extra=None):
    """Readable by the coordinator (group dorme) for the app, the BLE status and the face."""
    data = dict(RECOVERY.view(), at=time.time(), mac=wlan_mac(), **(extra or {}))
    try:
        write_private(NET_STATE_FILE, json.dumps(data), 0o640)
    except OSError:
        pass
    return data


async def network_loop(interval=15):
    """Recovery: keep NetworkManager looking for saved networks, run the maintenance network per policy."""
    RECOVERY.policy = load_policy()
    netcfg.load_presets(fallback={})          # the robot uses only its own file
    while True:
        try:
            conn = await asyncio.to_thread(wlan_connection)
            guests = conn == HOTSPOT_ID and await asyncio.to_thread(hotspot_has_guests)
            busy = time.monotonic() < SWITCH_BUSY["until"]
            for action in RECOVERY.tick(conn, HOTSPOT_ID, guests=guests, busy=busy):
                if action == "rescan":
                    await asyncio.to_thread(run, "nmcli", "device", "wifi", "rescan", timeout=15)
                elif action == "hotspot_up":
                    await asyncio.to_thread(hotspot_info)
                    log.info("Starting the maintenance network (%s)", RECOVERY.policy)
                    rc, _ = await asyncio.to_thread(run, "nmcli", "--wait", "20", "connection", "up", "id", HOTSPOT_ID,
                                                    timeout=30)
                    if rc != 0:
                        log.warning("Maintenance network did not start")
                elif action == "hotspot_down":
                    log.info("Stopping the maintenance network")
                    await asyncio.to_thread(run, "nmcli", "connection", "down", "id", HOTSPOT_ID, timeout=20)
            await asyncio.to_thread(write_net_state, {"connection": conn if conn != HOTSPOT_ID else None})
        except Exception:
            log.exception("network loop")
        await asyncio.sleep(interval)


# ------------------------------------------------------------------ certificate capture
class CertCapture:
    """Records wpa_supplicant Certification and EAP signals during one join (busctl, UNTESTED on the Pi)."""

    MATCH = "type='signal',interface='fi.w1.wpa_supplicant1.Interface'"

    def __init__(self):
        self.certs, self.events, self.proc, self.task = [], [], None, None

    async def start(self):
        if not shutil.which("busctl"):
            return self
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "busctl", "--system", "monitor", "--json=short", f"--match={self.MATCH}",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            self.proc = None
            return self
        self.task = asyncio.get_running_loop().create_task(self._read())
        await asyncio.sleep(0.3)
        return self

    async def _read(self):
        while self.proc and self.proc.stdout:
            line = await self.proc.stdout.readline()
            if not line:
                return
            hit = netcfg.parse_busctl_line(line.decode("utf-8", "replace"))
            if hit and hit[0] == "cert" and len(self.certs) < 12:
                self.certs.append(hit[1])
            elif hit and hit[0] == "eap" and len(self.events) < 64:
                self.events.append(hit[1])

    async def stop(self):
        await asyncio.sleep(0.3)
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()
        if self.task:
            self.task.cancel()


def journal_reason():
    _, text = run("journalctl", "-u", "NetworkManager", "-n", "200", "-o", "cat", "--no-pager", timeout=10)
    return netcfg.last_nm_reason(text)


async def switch_to(conn_id, previous, ssid=None, enterprise=None):
    """Bring conn_id up; on failure roll back and say why. enterprise = normalised eap dict or None."""
    SWITCH_BUSY["until"] = time.monotonic() + SWITCH_TIMEOUT_S + 60
    await asyncio.sleep(1.5)            # let the reply reach the phone before the network changes
    capture = await CertCapture().start() if enterprise else None
    rc, _ = await asyncio.to_thread(run, "nmcli", "--wait", str(SWITCH_TIMEOUT_S), "connection", "up", "id", conn_id,
                                    timeout=SWITCH_TIMEOUT_S + 10)
    if capture:
        await capture.stop()
    if rc == 0:
        status = wifi_status()
        write_result({"ok": True, "ssid": ssid or conn_id, "ipv4": status["ipv4"], "mac": status["mac"],
                      "verified": ("pinned" if enterprise and enterprise.get("ca") != "system" else
                                   "system" if enterprise else None)})
        log.info("Switched Wi-Fi to %s", conn_id)
        SWITCH_BUSY["until"] = 0.0
        return
    reason_nm = await asyncio.to_thread(journal_reason)
    log.warning("Could not join %s (%s); rolling back to %s", conn_id, reason_nm, previous)
    if previous and previous != conn_id:
        await asyncio.to_thread(run, "nmcli", "--wait", "30", "connection", "up", "id", previous, timeout=40)
    result = {"ok": False, "ssid": ssid or conn_id, "rolled_back_to": previous, "nm_reason": reason_nm}
    outcome = netcfg.eap_outcome(capture.events) if capture else None
    summary = netcfg.summarise_chain(capture.certs, enterprise["domain"]) if capture and capture.certs else None
    if enterprise and summary and (outcome in ("CERT_REJECTED", None) or outcome == "NO_EAP"):
        if outcome == "CERT_REJECTED" or enterprise.get("ca") == "system":
            write_private(PENDING_CERT_FILE, json.dumps({"ssid": ssid, "conn_id": conn_id, "summary": summary,
                                                         "chain": capture.certs, "domain": enterprise["domain"]}))
            result.update(reason="CERT_UNTRUSTED", cert=summary,
                          message="DORM-E does not recognise this network's certificate yet. Compare it with what "
                                  "your iPhone shows for the same network, then trust it. Your password was not sent.")
    elif outcome == "AUTH_FAILED":
        result.update(reason="AUTH_FAILED", message="The network refused the username or password. DORM-E will not "
                                                    "retry on its own (campus accounts lock after repeated tries).")
    if "reason" not in result:
        result.update(reason="JOIN_FAILED", message=netcfg.REASON_TEXT.get(reason_nm) or
                      "Could not join. Check the password and range.")
    write_result(result)
    SWITCH_BUSY["until"] = 0.0


def nm_load(text):
    path = KEYFILE_DIR / f"dorme-{uuid.uuid4().hex[:8]}.nmconnection"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    run("nmcli", "connection", "load", str(path), check=True)
    return path


async def wifi_add(req):
    ssid = check_ssid(req.get("ssid"))
    eap, psk = req.get("eap"), req.get("psk")
    if eap is not None:
        eap = netcfg.normalise_eap(eap, ssid)
    priority = max(-100, min(100, int(req.get("priority", 10))))
    conn_id = ssid
    if wifi_status()["ssid"] == ssid and not req.get("force"):
        raise AdminError("The robot is already on this network.")
    text = build_keyfile(conn_id, ssid, psk=psk, eap=eap, hidden=bool(req.get("hidden")), priority=priority,
                         sae=bool(req.get("sae")))
    for name in _profiles_for(ssid):        # replace an older profile for the same network (also unchecked ones)
        run("nmcli", "connection", "delete", "id", name)
    nm_load(text)
    if req.get("connect"):
        previous = wifi_status()["connection"]
        write_result({"ok": None, "ssid": ssid, "message": "Switching"})
        asyncio.get_running_loop().create_task(switch_to(conn_id, previous, ssid=ssid, enterprise=eap))
        return {"saved": True, "switching": True, "previous": previous, "checks_server": bool(eap)}
    return {"saved": True, "switching": False, "checks_server": bool(eap)}


def pending_cert():
    try:
        data = json.loads(PENDING_CERT_FILE.read_text())
    except (OSError, ValueError):
        raise AdminError("No certificate is waiting for review.")
    return data


async def wifi_trust(req):
    data = pending_cert()
    ssid = check_ssid(req.get("ssid"))
    summary = data["summary"]
    if ssid != data.get("ssid"):
        raise AdminError("That certificate belongs to another network.")
    if not summary.get("domain_matches"):
        raise AdminError(f"The server certificate is not for {summary.get('domain')}. Not trusting it.")
    want = (req.get("sha256") or "").lower()
    if not want or want != (summary["pin"].get("sha256") or "").lower():
        raise AdminError("The certificate changed since you reviewed it. Join again to see the new one.")
    anchor = next((c for c in data["chain"] if c["depth"] == summary["pin_depth"] and c.get("der")), None)
    if anchor is None:
        raise AdminError("DORM-E did not capture that certificate's contents. Join again.")
    path = Path(netcfg.PINNED_CA_DIR) / f"{want[:16]}.pem"
    Path(netcfg.PINNED_CA_DIR).mkdir(parents=True, exist_ok=True)
    os.chmod(netcfg.PINNED_CA_DIR, 0o700)
    write_private(path, netcfg.der_to_pem(anchor["der"]), 0o600)
    run("nmcli", "connection", "modify", "id", data["conn_id"], "802-1x.ca-cert", str(path), check=True)
    PENDING_CERT_FILE.unlink(missing_ok=True)
    previous = wifi_status()["connection"]
    write_result({"ok": None, "ssid": ssid, "message": "Joining with the trusted certificate"})
    asyncio.get_running_loop().create_task(switch_to(data["conn_id"], previous, ssid=ssid,
                                                     enterprise={"ca": str(path), "domain": data["domain"]}))
    return {"pinned": summary["pin"].get("cn") or want[:16], "switching": True}


def wifi_forget(req):
    ssid = check_ssid(req.get("ssid"))
    names = _profiles_for(ssid)
    if not names:
        raise AdminError("No saved network with that name.")
    if wifi_status()["connection"] in names and not req.get("force"):
        raise AdminError("That network is in use. Join another first, or confirm.")
    for name in names:
        run("nmcli", "connection", "delete", "id", name, check=True)
    return {"forgotten": names}


def wifi_priority(req):
    ssid = check_ssid(req.get("ssid"))
    priority = max(-100, min(100, int(req.get("priority", 0))))
    names = _profiles_for(ssid)
    if not names:
        raise AdminError("No saved network with that name.")
    for name in names:
        run("nmcli", "connection", "modify", "id", name, "connection.autoconnect-priority", str(priority), check=True)
    return {"ssid": ssid, "priority": priority}


def diagnose():
    status = wifi_status()
    _, radio = run("nmcli", "radio", "wifi")
    facts = {"radio_on": radio.strip() == "enabled", "mac": status["mac"], "ssid": status["ssid"],
             "signal": status["signal"], "ipv4": status["ipv4"], "hotspot_active": status["hotspot_active"]}
    _, routes = run("ip", "-j", "route", "show", "default", "dev", "wlan0")
    try:
        gw = next((r.get("gateway") for r in json.loads(routes or "[]") if r.get("gateway")), None)
    except ValueError:
        gw = None
    facts["gateway"] = gw
    if gw and status["ssid"]:
        facts["gateway_ok"] = run("ping", "-c", "1", "-W", "2", "-I", "wlan0", gw, timeout=5)[0] == 0
        old = socket.getdefaulttimeout()
        socket.setdefaulttimeout(4)
        try:
            socket.getaddrinfo(netcfg.DNS_PROBE, 80)
            facts["dns_ok"] = True
        except OSError:
            facts["dns_ok"] = False
        finally:
            socket.setdefaulttimeout(old)
        rc, out = run("curl", "-s", "--interface", "wlan0", "-m", "6", "-o", "-", "-w", "\n%{http_code}",
                      netcfg.CHECK_URL, timeout=10)
        body, _, code = (out or "").rpartition("\n")
        facts["internet"] = netcfg.classify_http_check(int(code) if rc == 0 and code.isdigit() and code != "000"
                                                       else None, body)
    _, synced = run("timedatectl", "show", "-p", "NTPSynchronized", "--value")
    facts["clock_synced"] = synced.strip() == "yes"
    if shutil.which("tailscale"):
        _, ts = run("tailscale", "status", "--json", timeout=6)
        try:
            facts["tailscale"] = json.loads(ts).get("BackendState")
        except ValueError:
            facts["tailscale"] = None
    facts["ssh_active"] = run("systemctl", "is-active", "ssh")[1].strip() == "active"
    if not status["ssid"]:
        facts["reason"] = journal_reason()
    report = netcfg.evaluate_diagnosis(facts)
    report.update(mac=status["mac"], ssid=status["ssid"], ipv4=status["ipv4"], gateway=gw,
                  recovery=RECOVERY.view())
    try:
        report["last_result"] = json.loads(RESULT_FILE.read_text())
    except (OSError, ValueError):
        pass
    if report.get("last_result", {}).get("cert"):
        report["last_result"] = {k: v for k, v in report["last_result"].items() if k != "cert"}
    return report


async def later(*cmd, delay=1.5):
    await asyncio.sleep(delay)
    await asyncio.to_thread(run, *cmd, timeout=30)


async def handle(req):
    op = req.get("op")
    if op == "wifi.status":
        return wifi_status()
    if op == "wifi.scan":
        return await asyncio.to_thread(wifi_scan)
    if op == "wifi.saved":
        return wifi_saved()
    if op == "wifi.add":
        return await wifi_add(req)
    if op == "wifi.result":
        try:
            return json.loads(RESULT_FILE.read_text())
        except (OSError, ValueError):
            return {"ok": None, "message": "No switch yet"}
    if op == "wifi.pending_cert":
        data = pending_cert()
        return {"ssid": data["ssid"], "cert": data["summary"]}
    if op == "wifi.trust":
        return await wifi_trust(req)
    if op == "wifi.forget":
        return wifi_forget(req)
    if op == "wifi.priority":
        return wifi_priority(req)
    if op == "wifi.diagnose":
        return await asyncio.to_thread(diagnose)
    if op == "wifi.presets":
        return {"presets": {ssid: netcfg.preset_public(ssid) for ssid in netcfg.PRESETS}}
    if op == "net.state":
        return await asyncio.to_thread(write_net_state)
    if op == "net.policy":
        return save_policy(req.get("hotspot"))
    if op == "hotspot.start":
        seconds = RECOVERY.request_hotspot(int(req.get("minutes", 20)) * 60)
        info = await asyncio.to_thread(hotspot_info)
        asyncio.get_running_loop().create_task(network_tick_soon())
        return dict(info, request_left_s=seconds, starting=True)
    if op == "hotspot.stop":
        RECOVERY.cancel_request()
        asyncio.get_running_loop().create_task(network_tick_soon())
        return {"stopping": True}
    if op == "service.restart":
        unit = req.get("unit")
        if unit not in SERVICES:
            raise AdminError("That service cannot be restarted from the app.")
        asyncio.get_running_loop().create_task(later("systemctl", "restart", unit))
        return {"restarting": unit}
    if op in ("system.reboot", "system.poweroff"):
        asyncio.get_running_loop().create_task(later("systemctl", op.split(".")[1], delay=2))
        return {"accepted": op}
    if op == "remote.up":
        if not shutil.which("tailscale"):
            raise AdminError("Tailscale is not installed on the robot.")
        await asyncio.to_thread(run, "tailscale", "up", "--hostname=dorm-e", "--accept-dns=false",
                                "--timeout=8s", timeout=20)
        _, out = run("tailscale", "status", "--json")
        try:
            data = json.loads(out)
        except ValueError:
            data = {}
        return {"state": data.get("BackendState"), "login_url": data.get("AuthURL") or None,
                "name": ((data.get("Self") or {}).get("DNSName") or "").rstrip(".") or None}
    if op == "hotspot.info":
        return await asyncio.to_thread(hotspot_info)
    if op == "bluetooth.on":
        run("rfkill", "unblock", "bluetooth")
        run("bluetoothctl", "power", "on")
        return {"powered": True}
    raise AdminError("Unknown operation.")


async def network_tick_soon():
    """Apply a hotspot start/stop now instead of at the next 15 s tick."""
    await asyncio.sleep(1.5)                # the reply reaches the phone first
    conn = await asyncio.to_thread(wlan_connection)
    for action in RECOVERY.tick(conn, HOTSPOT_ID, guests=False, busy=False):
        if action == "hotspot_up":
            await asyncio.to_thread(run, "nmcli", "--wait", "20", "connection", "up", "id", HOTSPOT_ID, timeout=30)
        elif action == "hotspot_down":
            await asyncio.to_thread(run, "nmcli", "connection", "down", "id", HOTSPOT_ID, timeout=20)
    await asyncio.to_thread(write_net_state)


async def serve(path):
    sock_path = Path(path)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()

    async def client(reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            req = json.loads(line or b"{}")
            if not isinstance(req, dict):
                raise AdminError("Bad request.")
            log.info("op %s", req.get("op"))        # never log the request body (it may hold passwords)
            reply = {"ok": True, "result": await handle(req)}
        except AdminError as exc:
            reply = {"ok": False, "error": str(exc)}
        except (ValueError, TypeError, KeyError, asyncio.TimeoutError):
            reply = {"ok": False, "error": "Bad request."}
        except Exception:
            log.exception("admin op failed")
            reply = {"ok": False, "error": "Internal error."}
        try:
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_unix_server(client, path)
    try:
        import grp                       # POSIX only; this server runs on the Pi
        os.chown(path, 0, grp.getgrnam("dorme").gr_gid)
    except (ImportError, KeyError, PermissionError):
        pass
    os.chmod(path, 0o660)
    log.info("dorme-admin on %s (maintenance network policy %s)", path, load_policy())
    asyncio.get_running_loop().create_task(network_loop())
    async with server:
        await server.serve_forever()


class AdminClient:
    """Used by the coordinator (user dorme). Each call is one short connection."""

    def __init__(self, path=SOCKET):
        self.path = path

    def available(self):
        return os.path.exists(self.path)

    async def call(self, op, timeout=30, **args):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.path), 3)
        except (OSError, asyncio.TimeoutError, AttributeError):
            return {"ok": False, "error": "The robot's admin helper (dorme-admin) is not running."}
        try:
            writer.write((json.dumps(dict(args, op=op)) + "\n").encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout)
            return json.loads(line) if line else {"ok": False, "error": "No reply."}
        except (OSError, ValueError, asyncio.TimeoutError):
            return {"ok": False, "error": "The admin helper did not answer."}
        finally:
            writer.close()


SIM_CERT = {"server": {"cn": "radius.campus.example.edu", "issuer": "CN=Example Campus CA", "not_after": "2027-06-30",
                       "dns_names": ["radius.campus.example.edu"], "sha256": "11" * 32},
            "pin": {"cn": "Example Campus CA", "issuer": "CN=Example Campus CA", "not_after": "2035-01-01",
                    "sha256": "22" * 32, "self_signed": True, "is_ca": True},
            "pin_depth": 1, "chain_length": 2, "domain": None, "domain_matches": True, "partial_chain": False}


class SimAdmin:
    """Simulator stand-in: plausible answers, changes nothing on the computer it runs on.

    Enterprise networks behave like a campus whose certificate is not in the system list: the first join reports
    CERT_UNTRUSTED with SIM_CERT, wifi.trust then succeeds. `online = False` simulates every saved network failing
    (the recovery path tests use it).
    """

    def __init__(self, clock=time.monotonic):
        self.saved = [{"name": "Home", "ssid": "Home", "priority": 0, "security": "password", "verified": None,
                       "pinned": False, "last_used": None}]
        self.current = "Home"
        self.online = True
        self.result = {"ok": True, "ssid": "Home", "simulated": True}
        self.pending = None
        self.recovery = netcfg.Recovery(clock=clock)
        self.hotspot_on = False
        self.mac = "dc:a6:32:00:00:01"
        self.slow = False          # True: joins stay "Switching" until finish_join() (tests of the motion lock)
        self._joining = None

    def finish_join(self):
        if self._joining:
            self.current, self.online = self._joining, True
            self.result = {"ok": True, "ssid": self._joining, "ipv4": ["127.0.0.1"], "mac": self.mac, "simulated": True}
            self._joining = None

    def available(self):
        return True

    def _tick(self):
        conn = HOTSPOT_ID if self.hotspot_on else (self.current if self.online else None)
        for action in self.recovery.tick(conn, HOTSPOT_ID):
            if action == "hotspot_up":
                self.hotspot_on = True
            elif action == "hotspot_down":
                self.hotspot_on = False

    def _status(self):
        on = self.online and not self.hotspot_on
        return {"connection": self.current if on else (HOTSPOT_ID if self.hotspot_on else None),
                "ssid": self.current if on else None, "signal": 78 if on else None,
                "ipv4": ["127.0.0.1"] if on else [], "mac": self.mac, "mac_random": False,
                "hotspot_active": self.hotspot_on}

    async def call(self, op, timeout=30, **args):
        self._tick()
        try:
            return {"ok": True, "result": self._call(op, args)}
        except (AdminError, ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc) if isinstance(exc, AdminError) else "Bad request."}

    def _call(self, op, args):
        if op == "wifi.status":
            return self._status()
        if op == "wifi.saved":
            return {"saved": sorted(self.saved, key=lambda s: -s["priority"])}
        if op == "wifi.scan":
            nets = [{"ssid": "Home", "signal": 78, "security": "password"}]
            nets += [{"ssid": ssid, "signal": 61, "security": "enterprise", "preset": netcfg.preset_public(ssid)}
                     for ssid in netcfg.PRESETS]
            nets += [{"ssid": "Other Secure", "signal": 55, "security": "enterprise"},
                     {"ssid": "Guest", "signal": 40, "security": "open"}]
            return {"networks": nets}
        if op == "wifi.presets":
            return {"presets": {ssid: netcfg.preset_public(ssid) for ssid in netcfg.PRESETS}}
        if op == "wifi.add":
            ssid = check_ssid(args.get("ssid"))
            eap = netcfg.normalise_eap(args["eap"], ssid) if args.get("eap") is not None else None
            if args.get("psk") is not None:
                check_secret(args["psk"], "Wi-Fi password", 8, 64)
            kind = "enterprise" if eap else ("wpa3" if args.get("sae") else ("password" if args.get("psk") else "open"))
            self.saved = [s for s in self.saved if s["ssid"] != ssid] + [
                {"name": ssid, "ssid": ssid, "priority": int(args.get("priority", 10)), "security": kind,
                 "verified": True if eap else None, "pinned": False, "last_used": None}]
            if args.get("connect"):
                if eap:
                    self.pending = {"ssid": ssid, "cert": dict(SIM_CERT, domain=eap["domain"])}
                    self.result = {"ok": False, "ssid": ssid, "reason": "CERT_UNTRUSTED", "cert": self.pending["cert"],
                                   "message": "DORM-E does not recognise this network's certificate yet.",
                                   "rolled_back_to": self.current, "simulated": True}
                elif self.slow:
                    self._joining = ssid
                    self.result = {"ok": None, "ssid": ssid, "message": "Switching", "simulated": True}
                else:
                    self.current, self.online = ssid, True
                    self.result = {"ok": True, "ssid": ssid, "ipv4": ["127.0.0.1"], "mac": self.mac, "simulated": True}
            return {"saved": True, "switching": bool(args.get("connect")), "checks_server": bool(eap), "simulated": True}
        if op == "wifi.result":
            return self.result
        if op == "wifi.pending_cert":
            if not self.pending:
                raise AdminError("No certificate is waiting for review.")
            return self.pending
        if op == "wifi.trust":
            if not self.pending or args.get("ssid") != self.pending["ssid"]:
                raise AdminError("No certificate is waiting for review.")
            if (args.get("sha256") or "").lower() != self.pending["cert"]["pin"]["sha256"]:
                raise AdminError("The certificate changed since you reviewed it. Join again to see the new one.")
            ssid = self.pending["ssid"]
            self.pending = None
            for s in self.saved:
                if s["ssid"] == ssid:
                    s["pinned"] = True
            self.current, self.online = ssid, True
            self.result = {"ok": True, "ssid": ssid, "ipv4": ["127.0.0.1"], "verified": "pinned", "simulated": True}
            return {"pinned": "Example Campus CA", "switching": True, "simulated": True}
        if op == "wifi.forget":
            self.saved = [s for s in self.saved if s["ssid"] != args.get("ssid")]
            return {"forgotten": [args.get("ssid")]}
        if op == "wifi.priority":
            for s in self.saved:
                if s["ssid"] == args.get("ssid"):
                    s["priority"] = int(args.get("priority", 0))
            return {"ssid": args.get("ssid"), "priority": int(args.get("priority", 0))}
        if op == "wifi.diagnose":
            st = self._status()
            facts = {"radio_on": True, "mac": self.mac, "ssid": st["ssid"], "signal": st["signal"], "ipv4": st["ipv4"],
                     "hotspot_active": self.hotspot_on, "gateway": "127.0.0.1" if st["ssid"] else None,
                     "gateway_ok": bool(st["ssid"]), "dns_ok": False, "internet": "offline", "clock_synced": False,
                     "tailscale": "NeedsLogin", "ssh_active": True, "reason": None if st["ssid"] else "ssid-not-found"}
            report = netcfg.evaluate_diagnosis(facts)
            report.update(mac=self.mac, ssid=st["ssid"], ipv4=st["ipv4"], recovery=self.recovery.view(), simulated=True)
            return report
        if op == "net.state":
            return dict(self.recovery.view(), mac=self.mac, connection=self._status()["connection"], simulated=True)
        if op == "net.policy":
            if args.get("hotspot") not in netcfg.HOTSPOT_POLICIES:
                raise AdminError("Policy must be on_request, auto or off.")
            self.recovery.policy = args["hotspot"]
            return {"hotspot": args["hotspot"]}
        if op == "hotspot.start":
            seconds = self.recovery.request_hotspot(int(args.get("minutes", 20)) * 60)
            self._tick()
            return {"ssid": "DORM-E-SIM0", "psk": "simulator123", "ip": "10.42.0.1", "active": self.hotspot_on,
                    "request_left_s": seconds, "starting": True, "simulated": True}
        if op == "hotspot.stop":
            self.recovery.cancel_request()
            self._tick()
            return {"stopping": True}
        if op in ("service.restart", "system.reboot", "system.poweroff"):
            return {"accepted": op, "simulated": True}
        if op == "remote.up":
            return {"state": "NeedsLogin", "login_url": None, "simulated": True}
        if op == "hotspot.info":
            return {"ssid": "DORM-E-SIM0", "psk": "simulator123", "ip": "10.42.0.1", "active": self.hotspot_on,
                    "policy": self.recovery.policy, "fallback": self.recovery.policy == "auto",
                    "request_left_s": self.recovery.request_left_s(), "simulated": True}
        raise AdminError("Unknown operation.")


def main():  # pragma: no cover - needs root and NetworkManager
    parser = argparse.ArgumentParser(description="DORM-E root helper")
    parser.add_argument("--socket", default=SOCKET)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="dorme-admin: %(levelname)s %(message)s")
    asyncio.run(serve(args.socket))


if __name__ == "__main__":
    main()
