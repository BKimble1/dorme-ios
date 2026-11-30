"""Wi-Fi provisioning logic shared by dorme-admin (root) and the tests (2026-11-29).

Pure functions and small state machines only: nothing here runs a command by itself. dorme-admin passes in a
`run(*cmd)` function, so every rule below is tested on Windows with fake NetworkManager output.

What lives here:
  * NetworkManager keyfiles for WPA2/WPA3-Personal, open networks and WPA2/WPA3-Enterprise (PEAP or TTLS).
    Every client profile pins the radio's permanent MAC (cloned-mac-address=permanent) so a campus device
    registration (campus MAC registration) keeps matching. Enterprise profiles ALWAYS check the server: a domain
    is required, and the CA is either the system bundle or a certificate the owner confirmed (see below).
  * Known-network presets, from the robot's own /etc/dorme/network_presets.json (installed from the local, unpublished
    pi/deploy/network_presets.json). This published code only carries a generic example.
  * Certificate capture: wpa_supplicant reports every server certificate it sees on D-Bus
    (fi.w1.wpa_supplicant1.Interface.Certification). dorme-admin records them with `busctl monitor`; when the
    system CAs do not vouch for the server, the app shows the certificate and the owner confirms it against
    what their iPhone showed for the same network. Only then is it pinned. The password is never sent before
    the server certificate passes (it travels inside the TLS tunnel), so a failed certificate check costs no
    campus login attempt.
  * Diagnostics: which step fails (radio, association, DHCP, gateway, DNS, internet, captive portal, clock).
  * Recovery: when every saved network fails, Bluetooth stays up for recovery; the robot's own maintenance
    network starts only when policy allows (default: only when a paired phone asks, for a limited time).

UNTESTED ON THE ROBOT as of 2026-11-29: busctl output shape, NetworkManager's handling of the pinned CA, and
every live connection. See output/reports/NETWORK_PROVISIONING_2026-11-29.md.
"""
import base64
import hashlib
import json
import re
import time
import uuid

CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
PINNED_CA_DIR = "/etc/dorme/eap-ca"
CHECK_URL = "http://nmcheck.gnome.org/check_network_status.txt"
CHECK_BODY = "NetworkManager is online"
DNS_PROBE = "nmcheck.gnome.org"

# Known networks: only values the network's owner publishes; anything else is left to the owner and the certificate
# check. The robot reads PRESETS_FILE at start (load_presets); without it, this generic example is used (simulator, CI).
PRESETS_FILE = "/etc/dorme/network_presets.json"
EXAMPLE_PRESETS = {
    "Campus Secure": {"kind": "enterprise", "eap": "peap", "phase2": "mschapv2", "domain": "campus.example.edu",
                      "identity_hint": "username", "register_url": "https://register.campus.example.edu",
                      "note": "Example preset (simulator)."},
}
PRESETS = dict(EXAMPLE_PRESETS)
PRESET_KEYS = ("kind", "eap", "phase2", "domain", "identity_hint", "register_url", "note", "band")
# band: "bg" = 2.4 GHz only, "a" = 5 GHz only (2026-11-30: the Pi 4's radio was rejected by a campus network's
# 5 GHz access points at association, before any sign-in, and joined at once on 2.4 GHz)
BANDS = ("bg", "a")

EAP_METHODS = {"peap": ("mschapv2",), "ttls": ("pap", "mschapv2")}
DOMAIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


class NetError(Exception):
    pass


# ------------------------------------------------------------------ validation
def check_ssid(ssid):
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or any(ord(c) < 32 for c in ssid):
        raise NetError("Network name must be 1-32 bytes with no control characters.")
    return ssid


def check_secret(value, what, lo=1, hi=128):
    if not isinstance(value, str) or not lo <= len(value) <= hi or any(ord(c) < 32 for c in value):
        raise NetError(f"{what} is not valid.")
    return value


def check_domain(domain):
    if not isinstance(domain, str) or len(domain) > 253 or not DOMAIN_RE.fullmatch(domain):
        raise NetError("Server domain is not valid (for example school.edu).")
    return domain.lower()


def keyfile_escape(value):
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace(";", "\\;")


def preset_for(ssid):
    return PRESETS.get(ssid)


def load_presets(path=PRESETS_FILE, fallback=None):
    """Replace PRESETS from a JSON file {ssid: {eap, phase2, domain, identity_hint, register_url, note}}.

    Invalid entries are skipped. Missing file: keep `fallback` (default: the generic example). -> PRESETS."""
    global PRESETS
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        PRESETS = dict(EXAMPLE_PRESETS if fallback is None else fallback)
        return PRESETS
    out = {}
    for ssid, entry in (raw.items() if isinstance(raw, dict) else []):
        if ssid.startswith("_") or not isinstance(entry, dict):
            continue
        try:
            check_ssid(ssid)
            entry = {k: entry[k] for k in PRESET_KEYS if isinstance(entry.get(k), str)}
            if entry.get("domain"):
                entry["domain"] = check_domain(entry["domain"])
            if entry.get("eap", "peap") not in EAP_METHODS:
                continue
            if entry.get("register_url") and not entry["register_url"].startswith("https://"):
                entry.pop("register_url")
            if entry.get("band") and entry["band"] not in BANDS:
                entry.pop("band")
        except NetError:
            continue
        out[ssid] = dict(entry, kind="enterprise")
    PRESETS = out
    return PRESETS


def preset_public(ssid):
    """What the app may show for a preset (no secrets exist in presets; this just trims the keys)."""
    p = PRESETS.get(ssid)
    return {k: p[k] for k in ("domain", "eap", "identity_hint", "register_url", "note") if k in p} if p else None


def normalise_eap(eap, ssid=None):
    """Validated enterprise settings. Raises NetError. A preset fills the domain and method the owner left out."""
    if not isinstance(eap, dict):
        raise NetError("Enterprise settings must be an object.")
    preset = preset_for(ssid) or {}
    method = (eap.get("method") or preset.get("eap") or "peap").lower()
    if method not in EAP_METHODS:
        raise NetError("EAP method must be PEAP or TTLS.")
    phase2 = (eap.get("phase2") or (preset.get("phase2") if method == preset.get("eap") else None)
              or EAP_METHODS[method][0]).lower()
    if phase2 not in EAP_METHODS[method]:
        raise NetError(f"{method.upper()} cannot use {phase2.upper()} inside the tunnel.")
    domain = eap.get("domain") or preset.get("domain")
    if not domain:
        raise NetError("Enterprise Wi-Fi needs the server domain (for example school.edu), so DORM-E can check "
                       "it is talking to the real network before sending the password.")
    out = {"method": method, "phase2": phase2, "identity": check_secret(eap.get("identity"), "Username"),
           "password": check_secret(eap.get("password"), "Password"), "domain": check_domain(domain)}
    anon = eap.get("anonymous")
    if anon:
        out["anonymous"] = check_secret(anon, "Anonymous identity", 1, 64)
    ca = eap.get("ca") or "system"
    if ca != "system" and not (isinstance(ca, str) and ca.startswith(PINNED_CA_DIR + "/") and ".." not in ca):
        raise NetError("CA must be the system list or a certificate DORM-E pinned itself.")
    out["ca"] = ca
    return out


def build_keyfile(conn_id, ssid, psk=None, eap=None, hidden=False, priority=0, sae=False):
    """NetworkManager keyfile text (written root-only 0600 by dorme-admin; secrets never on a command line).

    psk with sae=False: WPA2-Personal (WPA3 transition networks accept it). sae=True: WPA3-Personal only.
    eap: output of normalise_eap (WPA2/WPA3-Enterprise; NM negotiates PMF on its own). Neither: open network.
    """
    lines = ["[connection]", f"id={keyfile_escape(conn_id)}", f"uuid={uuid.uuid4()}", "type=wifi",
             "autoconnect=true", f"autoconnect-priority={int(priority)}",
             "autoconnect-retries=0", "",            # 0 = keep retrying (default gives up after 4)
             "[wifi]", "mode=infrastructure", f"ssid={keyfile_escape(ssid)}", "powersave=2",
             "cloned-mac-address=permanent"]          # campus registration matches the burned-in MAC
    if hidden:
        lines.append("hidden=true")
    band = (preset_for(ssid) or {}).get("band")
    if band in BANDS:
        lines.append(f"band={band}")
    lines.append("")
    if eap:
        ca_path = CA_BUNDLE if eap["ca"] == "system" else eap["ca"]
        lines += ["[wifi-security]", "key-mgmt=wpa-eap", "", "[802-1x]", f"eap={eap['method']};",
                  f"identity={keyfile_escape(eap['identity'])}", f"password={keyfile_escape(eap['password'])}",
                  f"phase2-auth={eap['phase2']}", f"ca-cert={ca_path}", f"domain-suffix-match={eap['domain']}"]
        if eap.get("anonymous"):
            lines.append(f"anonymous-identity={keyfile_escape(eap['anonymous'])}")
        lines.append("")
    elif psk is not None:
        check_secret(psk, "Wi-Fi password", 8, 64)
        lines += ["[wifi-security]", "key-mgmt=sae" if sae else "key-mgmt=wpa-psk", f"psk={keyfile_escape(psk)}"]
        if sae:
            lines.append("pmf=3")                     # required
        lines.append("")
    lines += ["[ipv4]", "method=auto", "", "[ipv6]", "addr-gen-mode=default", "method=auto", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ saved profiles
def profile_security(key_mgmt, ca_cert, domain_match):
    """-> (kind, verified). verified is None for non-enterprise networks."""
    km = (key_mgmt or "").strip()
    if km == "wpa-eap" or km == "wpa-eap-suite-b-192":
        ok = bool((ca_cert or "").strip()) and bool((domain_match or "").strip())
        return "enterprise", ok
    if km in ("wpa-psk", "sae"):
        return ("wpa3" if km == "sae" else "password"), None
    if km in ("", "--", "none"):
        return "open", None
    return km, None


# ------------------------------------------------------------------ MAC address
def mac_from_ip_link(json_text, ifname="wlan0"):
    """Permanent MAC from `ip -j link show wlan0` (permaddr appears only when the current one differs)."""
    try:
        for link in json.loads(json_text or "[]"):
            if link.get("ifname") == ifname:
                mac = (link.get("permaddr") or link.get("address") or "").lower()
                return mac if MAC_RE.match(mac) else None
    except (ValueError, AttributeError):
        pass
    return None


def mac_is_random(mac):
    """Locally administered bit set = a randomised MAC (would break campus registration)."""
    try:
        return bool(int(mac.split(":")[0], 16) & 0x02)
    except (ValueError, AttributeError, IndexError):
        return False


# ------------------------------------------------------------------ certificate capture
def parse_busctl_line(line):
    """One `busctl monitor --json=short` line -> ("cert", {...}) / ("eap", (status, parameter)) / None.

    wpa_supplicant D-Bus API: Certification(a{sv}: depth u, subject s, altsubject as, cert_hash s, cert ay),
    EAP(s status, s parameter). Written from the documented API; the exact JSON shape is UNTESTED on the Pi,
    so this accepts both plain values and {"type","data"} variants.
    """
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("interface") != "fi.w1.wpa_supplicant1.Interface":
        return None
    payload = msg.get("payload") or {}
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        return None
    unwrap = lambda v: v.get("data") if isinstance(v, dict) and "data" in v and "type" in v else v
    if msg.get("member") == "Certification" and data and isinstance(data[0], dict):
        d = {k: unwrap(v) for k, v in data[0].items()}
        der = d.get("cert")
        der = bytes(der) if isinstance(der, list) else None
        return "cert", {"depth": int(d.get("depth") or 0), "subject": str(d.get("subject") or ""),
                        "altsubject": [str(a) for a in (d.get("altsubject") or [])],
                        "der": base64.b64encode(der).decode() if der else None,
                        "sha256": hashlib.sha256(der).hexdigest() if der else (d.get("cert_hash") or None)}
    if msg.get("member") == "EAP" and len(data) >= 2:
        return "eap", (str(unwrap(data[0])), str(unwrap(data[1])))
    return None


def cn_of(subject):
    """CN from an OpenSSL one-line subject (/C=US/O=x/CN=radius.example.edu) or an RFC 4514 one."""
    m = re.search(r"(?:^|[/,])\s*CN=([^/,]+)", subject or "")
    return m.group(1).strip() if m else None


def describe_cert(entry):
    """Adds issuer, validity, self-signed and DNS names from the DER (needs `cryptography`, as on the Pi)."""
    out = dict(entry)
    out.pop("der", None)
    out["cn"] = cn_of(entry.get("subject"))
    names = [a[4:] for a in entry.get("altsubject") or [] if a.startswith("DNS:")]
    if entry.get("der"):
        try:
            from cryptography import x509
            cert = x509.load_der_x509_certificate(base64.b64decode(entry["der"]))
            out["issuer"] = cert.issuer.rfc4514_string()
            out["subject_rfc"] = cert.subject.rfc4514_string()
            out["self_signed"] = cert.issuer == cert.subject
            after = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
            before = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before
            out["not_after"] = after.strftime("%Y-%m-%d")
            out["not_before"] = before.strftime("%Y-%m-%d")
            try:
                san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                names = names or san.get_values_for_type(x509.DNSName)
            except x509.ExtensionNotFound:
                pass
            try:
                out["is_ca"] = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            except x509.ExtensionNotFound:
                out["is_ca"] = None
        except Exception:                      # a damaged capture is shown without the extra fields
            pass
    out["dns_names"] = list(names)
    return out


def name_matches_domain(names, domain):
    domain = (domain or "").lower().rstrip(".")
    for n in names:
        n = (n or "").lower().rstrip(".")
        if n == domain or n.endswith("." + domain):
            return True
    return False


def summarise_chain(chain, domain):
    """What the app shows before the owner trusts a server: the server certificate and the one to pin.

    chain: Certification entries in arrival order. Pins the highest certificate the server sent (a root when the
    server sends one; otherwise its top intermediate, which needs the robot's TLS library to accept a partial
    chain: UNTESTED). The domain must match the server certificate, or nothing can be pinned.
    """
    by_depth = {}
    for c in chain:
        by_depth[c["depth"]] = c                     # last capture per depth wins (retries)
    if 0 not in by_depth:
        return None
    leaf = describe_cert(by_depth[0])
    anchor_raw = by_depth[max(by_depth)]
    anchor = describe_cert(anchor_raw)
    names = leaf["dns_names"] + ([leaf["cn"]] if leaf.get("cn") else [])
    return {"server": {k: leaf.get(k) for k in ("cn", "issuer", "not_after", "dns_names", "sha256")},
            "pin": {k: anchor.get(k) for k in ("cn", "issuer", "not_after", "sha256", "self_signed", "is_ca")},
            "pin_depth": max(by_depth), "chain_length": len(by_depth),
            "domain": domain, "domain_matches": name_matches_domain(names, domain),
            "partial_chain": not anchor.get("self_signed")}


def der_to_pem(der_b64):
    body = "\n".join(der_b64[i:i + 64] for i in range(0, len(der_b64), 64))
    return f"-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


def eap_outcome(events):
    """Classify a failed enterprise join from wpa_supplicant EAP signals.

    -> CERT_REJECTED (server certificate failed the check: password was NOT sent),
       AUTH_FAILED (certificate fine, username/password refused), NO_EAP (never got that far), None (no signals).
    """
    if not events:
        return None
    cert_fail = any(s == "remote certificate verification" and p == "failure" for s, p in events)
    if cert_fail:
        return "CERT_REJECTED"
    cert_ok = any(s == "remote certificate verification" and p == "success" for s, p in events)
    done_fail = any(s == "completion" and p == "failure" for s, p in events)
    if cert_ok and done_fail:
        return "AUTH_FAILED"
    if done_fail:
        return "AUTH_FAILED"
    if not any(s == "started" for s, p in events):
        return "NO_EAP"
    return None


# ------------------------------------------------------------------ diagnostics
def nm_fields(line):
    """Split one `nmcli -t` line on unescaped colons."""
    return [f.replace("\\:", ":").replace("\\\\", "\\") for f in re.split(r"(?<!\\):", line)]


def last_nm_reason(journal_text):
    """Last NetworkManager state-change reason for wlan0 from `journalctl -u NetworkManager -o cat`."""
    reason = None
    for line in (journal_text or "").splitlines():
        if "wlan0" in line or "device (wlan0)" in line:
            m = re.search(r"reason '([^']+)'", line)
            if m and m.group(1) not in ("none", "new-activation", "user-requested", "managed"):
                reason = m.group(1)
    return reason


REASON_TEXT = {
    "supplicant-timeout": "The network did not accept DORM-E in time (wrong password, or the server certificate "
                          "check failed).",
    "no-secrets": "The saved password was refused or is missing.",
    "ssid-not-found": "That network is out of range or its name changed.",
    "ip-config-unavailable": "Joined, but got no address (DHCP failed). On campus this can mean the device is "
                             "not registered.",
    "supplicant-disconnect": "The network dropped DORM-E during sign-in.",
    "carrier-changed": "The radio lost the network.",
}


def evaluate_diagnosis(facts):
    """facts (collected by dorme-admin) -> ordered checks [{id, ok, text}] and a one-line verdict.

    ok is True/False, or None when a step was not reached.
    """
    checks = []

    def add(cid, ok, text):
        checks.append({"id": cid, "ok": ok, "text": text})

    mac = facts.get("mac")
    add("radio", bool(facts.get("radio_on")), "Wi-Fi radio on" if facts.get("radio_on") else "Wi-Fi radio is off or blocked")
    if mac:
        add("mac", not mac_is_random(mac), f"MAC {mac}" + (" (randomised: campus registration will not match)"
                                                            if mac_is_random(mac) else " (fixed)"))
    hotspot = facts.get("hotspot_active")
    ssid = facts.get("ssid")
    if hotspot:
        add("associated", None, "DORM-E is running its own maintenance network, not a client connection")
    else:
        add("associated", bool(ssid), f"On {ssid} ({facts.get('signal')} %)" if ssid else
            ("Not on any network: " + REASON_TEXT.get(facts.get("reason"), facts.get("reason") or "no saved network in range")))
    ips = facts.get("ipv4") or []
    if ssid and not hotspot:
        good = [ip for ip in ips if not ip.startswith("169.254.")]
        add("address", bool(good), f"Address {good[0]}" if good else "No address from the network (DHCP)")
        gw = facts.get("gateway")
        add("gateway", facts.get("gateway_ok") if gw else False,
            f"Router {gw} " + ("answers" if facts.get("gateway_ok") else "does not answer ping (some campuses block "
                                                                         "ping; not always a fault)") if gw else "No router")
        add("dns", facts.get("dns_ok"), "Names resolve" if facts.get("dns_ok") else "Name lookup fails (DNS)")
        inet = facts.get("internet")
        add("internet", inet == "online",
            {"online": "Internet reachable",
             "portal": "A sign-in or registration page intercepts traffic (captive portal / device registration)",
             "offline": "No internet through this network"}.get(inet, "Internet not checked"))
    add("clock", facts.get("clock_synced"), "Clock synchronised" if facts.get("clock_synced") else
        "Clock not synchronised yet (needs internet; a badly wrong clock fails enterprise certificate checks)")
    add("remote", facts.get("tailscale") == "Running",
        "Remote access (Tailscale) connected" if facts.get("tailscale") == "Running" else
        f"Remote access not connected ({facts.get('tailscale') or 'not installed'})")
    add("ssh", facts.get("ssh_active"), "SSH service running (updates, firmware flashing)" if facts.get("ssh_active")
        else "SSH service not running")
    verdict = next((c["text"] for c in checks if c["ok"] is False and c["id"] not in ("gateway", "remote", "clock")), None)
    return {"checks": checks, "verdict": verdict or "No problem found on DORM-E's side",
            "isolation_note": "If the app cannot reach DORM-E while both are on the same network, the network "
                              "probably isolates devices from each other (common on campus Wi-Fi). Use remote "
                              "access, an iPhone hotspot, or Bluetooth."}


def classify_http_check(status, body):
    if status == 200 and CHECK_BODY in (body or ""):
        return "online"
    if status is None:
        return "offline"
    return "portal"


# ------------------------------------------------------------------ recovery and the maintenance network
HOTSPOT_POLICIES = ("on_request", "auto", "off")
DEFAULT_POLICY = "on_request"
HOTSPOT_REQUEST_MAX_S = 60 * 60
HOTSPOT_REQUEST_DEFAULT_S = 20 * 60


class Recovery:
    """Decides, every tick, what the robot's Wi-Fi should do. Pure: the caller runs the actions.

    States: online | searching (just lost Wi-Fi, NetworkManager retrying saved networks) | offline (every saved
    network has failed for OFFLINE_AFTER_S; Bluetooth recovery is the way in) | hotspot (maintenance network up).
    Actions returned: "rescan", "hotspot_up", "hotspot_down".
    Policy: on_request = maintenance network only while a paired phone's request is live; auto = also start it
    after AUTO_AFTER_S offline (the 2026-11-26 behaviour); off = never.
    """
    OFFLINE_AFTER_S = 90
    AUTO_AFTER_S = 120
    RESCAN_EVERY_S = 60
    IDLE_RETRY_S = 300            # auto mode: drop an unused hotspot this often to look for saved Wi-Fi
    SCAN_WINDOW_S = 45

    def __init__(self, clock=time.monotonic, policy=DEFAULT_POLICY):
        self.clock = clock
        self.policy = policy
        self.offline_since = None
        self.hotspot_since = None
        self.last_rescan = None
        self.request_until = None
        self.state = "searching"
        self.retry_until = None
        self.saved_networks = 0

    def request_hotspot(self, seconds=HOTSPOT_REQUEST_DEFAULT_S):
        if self.policy == "off":
            raise NetError("The maintenance network is turned off on this robot.")
        seconds = max(60, min(HOTSPOT_REQUEST_MAX_S, int(seconds)))
        self.request_until = self.clock() + seconds
        return seconds

    def cancel_request(self):
        self.request_until = None

    def request_left_s(self):
        if self.request_until is None:
            return 0
        return max(0, int(self.request_until - self.clock()))

    def tick(self, conn, hotspot_id, guests=False, busy=False):
        """conn = active wlan0 connection name or None. -> list of actions."""
        now = self.clock()
        actions = []
        requested = self.request_until is not None and now < self.request_until
        if self.request_until is not None and not requested:
            self.request_until = None
        if busy:
            return actions
        if conn and conn != hotspot_id:                          # on a client network
            self.offline_since, self.hotspot_since, self.retry_until = None, None, None
            self.state = "online"
            if requested:                                        # owner asked for maintenance mode while online
                actions.append("hotspot_up")
            return actions
        if conn == hotspot_id:
            self.state = "hotspot"
            self.hotspot_since = self.hotspot_since or now
            up_s = now - self.hotspot_since
            keep = (requested
                    or (self.policy == "auto" and up_s < self.IDLE_RETRY_S)
                    or (guests and up_s < HOTSPOT_REQUEST_MAX_S))      # never hold it past an hour for a guest
            if self.policy == "off" or not keep:
                actions.append("hotspot_down")
                self.hotspot_since = None
                # auto: look for saved Wi-Fi for SCAN_WINDOW_S, then bring the hotspot back
                self.offline_since = now - (self.AUTO_AFTER_S if self.policy == "auto" else self.OFFLINE_AFTER_S)
                self.retry_until = now + self.SCAN_WINDOW_S
            return actions
        # no connection at all
        self.offline_since = self.offline_since or now
        gone = now - self.offline_since
        self.state = "offline" if gone >= self.OFFLINE_AFTER_S else "searching"
        if requested:
            actions.append("hotspot_up")
            return actions
        if self.last_rescan is None or now - self.last_rescan >= self.RESCAN_EVERY_S:
            actions.append("rescan")
            self.last_rescan = now
        if (self.policy == "auto" and gone >= self.AUTO_AFTER_S
                and (self.retry_until is None or now >= self.retry_until)):
            actions.append("hotspot_up")
        return actions

    def view(self):
        now = self.clock()
        return {"state": self.state, "offline_s": int(now - self.offline_since) if self.offline_since else 0,
                "policy": self.policy, "hotspot_request_s": self.request_left_s()}
