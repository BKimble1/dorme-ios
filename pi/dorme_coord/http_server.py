"""App API over Wi-Fi: HTTP/1.1 + WebSocket (RFC 6455) + MJPEG, standard library only.

No third-party packages, so it runs on the Pi's system Python and on Windows for tests.
Plain HTTP/WS on the local network (declared deviation, spec section 8): driving is refused while
network_trust is "shared". Routes are listed in spec/API_V1.md.
"""
import asyncio
import base64
import hashlib
import json
import logging
import socket
import struct
import time
from urllib.parse import urlsplit

from . import api
from .provision import Provisioner, seal_reply
from .api import ack

log = logging.getLogger("dorme-coord.http")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"   # RFC 6455 section 1.3 (a typo here broke every iOS connection until 2026-11-25)
MAX_HEADER = 8192
MAX_BODY = 16384
MAX_IMAGE_BODY = 1_500_000          # POST /api/v1/screen/image (a 480x320 PNG from the screen editor)
IMAGE_PATH = "/api/v1/screen/image"
MAX_WS_FRAME = 65536
WS_RATE_PER_S = 30
REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large",
           423: "Locked", 429: "Too Many Requests", 503: "Service Unavailable"}
ACK_HTTP_STATUS = {"UNAUTHORIZED": 401, "BAD_REQUEST": 400, "UNKNOWN_COMMAND": 404, "LOCKED_OUT": 423,
                   "BAD_PIN": 403, "RATE_LIMITED": 429, "UNAVAILABLE": 503}


class HttpError(Exception):
    def __init__(self, status, message=""):
        super().__init__(message)
        self.status = status


AI_USAGE_URL = "http://127.0.0.1:59790/v1/usage"
KEY_MARKERS = ("gsk_", "sk-or-", "AIza")          # Groq, OpenRouter, Google key prefixes


def ai_usage(refresh=False, url=None, timeout=12.0):
    """GET dorme-ai's usage report (loopback). -> (http status, body). A body that looks like it holds a key is
    withheld (second guard; dorme-ai checks too)."""
    import urllib.error
    import urllib.request
    target = (url or AI_USAGE_URL) + ("?refresh=1" if refresh else "")
    try:
        with urllib.request.urlopen(urllib.request.Request(target, headers={"User-Agent": "dorme-coordinator"}),
                                    timeout=timeout) as r:
            raw = r.read(2_000_000).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError):
        return 503, {"error": "The AI service is not running on DORM-E."}
    if any(m in raw for m in KEY_MARKERS):
        return 502, {"error": "Usage report withheld: it looked like it contained a key."}
    try:
        return 200, json.loads(raw)
    except ValueError:
        return 502, {"error": "The AI service sent an unreadable report."}


AI_MODE_URL = "http://127.0.0.1:59790/v1/mode"


def ai_mode(interview=None, url=None, timeout=6.0):
    """2026-12-08 interview mode: read (interview None) or switch dorme-ai's mode (loopback). -> (status, body)."""
    import urllib.error
    import urllib.request
    data = None if interview is None else json.dumps({"interview": bool(interview)}).encode()
    req = urllib.request.Request(url or AI_MODE_URL, data=data, method="GET" if data is None else "POST",
                                 headers={"User-Agent": "dorme-coordinator", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read(65536) or b"{}")
    except (urllib.error.URLError, OSError, ValueError):
        return 503, {"error": "The AI service is not running on DORM-E."}
    if not isinstance(body, dict) or not isinstance(body.get("interview"), bool):
        return 502, {"error": "The AI service sent an unreadable answer."}
    return 200, {k: body.get(k) for k in ("interview", "since", "followup_s", "held")}


class Request:
    def __init__(self, method, target, headers, body, peer):
        self.method = method
        parts = urlsplit(target)
        self.path = parts.path
        self.query = dict(q.split("=", 1) for q in parts.query.split("&") if "=" in q)
        self.headers = headers
        self.body = body
        self.peer = peer

    def json(self):
        if not self.body:
            return {}
        try:
            data = json.loads(self.body)
        except ValueError:
            raise HttpError(400, "Body is not JSON")
        if not isinstance(data, dict):
            raise HttpError(400, "Body must be a JSON object")
        return data

    @property
    def is_loopback(self):
        host = (self.peer or ("",))[0]
        return host in ("127.0.0.1", "::1", "localhost")


WIFI_SWITCH_HOLD_S = 120          # motion stays locked this long after a Wi-Fi change starts (maint.py)


def compact_for_ble(op, result):
    """Shapes the bulky admin replies so they fit one 512-byte BLE read; the app knows the short keys."""
    if op == "wifi.diagnose":
        return {"v": result.get("verdict"), "mac": result.get("mac"), "ip": (result.get("ipv4") or [None])[0],
                "c": [[c["id"], c["ok"], "" if c["ok"] else c["text"][:90]] for c in result.get("checks", [])]}
    if op == "wifi.pending_cert" or (op == "wifi.result" and result.get("cert")):
        cert = result.get("cert") or {}
        srv, pin = cert.get("server") or {}, cert.get("pin") or {}
        out = {"ssid": result.get("ssid"), "cn": srv.get("cn"), "iss": (srv.get("issuer") or "")[:80],
               "until": srv.get("not_after"), "names": (srv.get("dns_names") or [])[:3], "pin": pin.get("cn"),
               "sha": pin.get("sha256"), "self": pin.get("self_signed"), "dm": cert.get("domain_matches"),
               "dom": cert.get("domain"), "partial": cert.get("partial_chain")}
        if op == "wifi.result":
            out = dict({k: result.get(k) for k in ("ok", "reason", "message")}, cert=out)
        return out
    if op == "wifi.saved":
        return {"saved": [[s["ssid"], s.get("priority", 0), s.get("security"), s.get("verified"), s.get("pinned")]
                          for s in result.get("saved", [])][:12]}
    return result


class ApiServer:
    def __init__(self, coord, auth, host="0.0.0.0", port=8080, trust_loopback=False):
        self.coord = coord
        self.auth = auth
        self.provisioner = Provisioner(auth)
        self.pair_open_until = None          # monotonic; set by a paired phone ("Add another phone")
        self.hello_times = []                # rate limit for Bluetooth pairing attempts
        self.host, self.port = host, port
        self.trust_loopback = trust_loopback
        self.server = None
        self._conn_counter = 0
        self.ws_clients = set()

    def ble_pairing_open(self):
        """Bluetooth pairing (no code) is open: for BLE_PAIR_WINDOW_S after the robot starts (monotonic time on
        Linux counts from boot, so a power cycle by someone holding the robot reopens it), while no phone has
        ever paired, or for 5 minutes after a paired phone chooses "Add another phone"."""
        now = time.monotonic()
        if self.coord.config.get("ble_pair_always"):
            return True
        if not self.auth.has_sessions():
            return True
        if now < self.coord.config.get("ble_pair_window_s", api.BLE_PAIR_WINDOW_S):
            return True
        return bool(self.pair_open_until and now < self.pair_open_until)

    async def ble_welcome(self, client_name, issue=True):
        """What a phone needs to reach the robot from anywhere, sealed into the Bluetooth pairing reply.
        issue=False (2026-11-29 resume): the phone keeps the token it already has."""
        net = self.coord.network_view()
        welcome = {"v": 2, "token": self.auth.issue(client_name) if issue else "", "name": "DORM-E", "port": self.port,
                   "lan": (net.get("ipv4") or [])[:3], "ssid": net.get("wifi_ssid"),
                   "ts": (net.get("remote") or {}).get("name"), "tsip": ((net.get("remote") or {}).get("ips") or [])[:2]}
        admin = self.coord.admin
        if admin is not None:
            try:
                hot = await admin.call("hotspot.info", timeout=5)
                if hot.get("ok") and (hot.get("result") or {}).get("ssid"):
                    r = hot["result"]
                    welcome["ap"] = {"ssid": r["ssid"], "psk": r.get("psk"), "ip": r.get("ip", "10.42.0.1")}
            except Exception:  # pragma: no cover - helper missing or slow; the welcome works without it
                pass
        return welcome

    async def start(self):
        # 2026-11-25: "0.0.0.0" also listens on IPv6 ("::", v6-only). The robot announces IPv6 addresses over mDNS
        # (dorm-e.local), and a phone that picks one must not be refused.
        hosts = [self.host, "::"] if self.host == "0.0.0.0" and socket.has_ipv6 else self.host
        self.server = await asyncio.start_server(self._handle, hosts, self.port)
        self.port = self.server.sockets[0].getsockname()[1]
        log.info("API on http://%s:%s/api/v1/", self.host, self.port)
        return self.port

    async def close(self):
        if self.server:
            self.server.close()
            for ws in list(self.ws_clients):
                ws.close_now()
            await self.server.wait_closed()

    # ------------------------------------------------------------------ HTTP
    async def _read_request(self, reader, peer):
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        if len(head) > MAX_HEADER:
            raise HttpError(413, "Headers too large")
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _version = lines[0].split(" ", 2)
        except ValueError:
            raise HttpError(400, "Bad request line")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or 0)
        limit = MAX_BODY
        if method.upper() == "POST" and target.split("?", 1)[0].rstrip("/") == IMAGE_PATH:
            # big bodies only for a paired phone: check the token before reading the picture
            if length <= MAX_IMAGE_BODY and self._session(Request("POST", target, headers, b"", peer))["authenticated"]:
                limit = MAX_IMAGE_BODY
            elif length > MAX_BODY:
                raise HttpError(401 if length <= MAX_IMAGE_BODY else 413, "Pair first" if length <= MAX_IMAGE_BODY else "Body too large")
        if length > limit:
            raise HttpError(413, "Body too large")
        body = await asyncio.wait_for(reader.readexactly(length), 10) if length else b""
        return Request(method.upper(), target, headers, body, peer)

    async def _handle(self, reader, writer):
        peer = writer.get_extra_info("peername")
        try:
            try:
                req = await self._read_request(reader, peer)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
                return
            except HttpError as exc:
                await self._send_json(writer, exc.status, {"error": str(exc)})
                return
            try:
                await self._route(req, reader, writer)
            except HttpError as exc:
                await self._send_json(writer, exc.status, {"error": str(exc)})
        except (ConnectionError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("request failed")
            try:
                await self._send_json(writer, 500, {"error": "internal"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _send(self, writer, status, body=b"", content_type="application/json", extra=None):
        headers = [f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}", f"Content-Type: {content_type}",
                   f"Content-Length: {len(body)}", "Cache-Control: no-store", "Connection: close"]
        headers += extra or []
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        await writer.drain()

    async def _send_json(self, writer, status, obj):
        await self._send(writer, status, json.dumps(obj, separators=(",", ":")).encode())

    def _session(self, req):
        # 2026-11-25: Apple's URLSessionWebSocketTask does not send a URLRequest's Authorization header on the
        # upgrade (it is a header the URL Loading System reserves), so the app also sends X-DORME-Token; the
        # ?token= query form is a last resort for clients that cannot set headers.
        authz = req.headers.get("authorization", "")
        candidates = [authz[7:].strip()] if authz.lower().startswith("bearer ") else []
        candidates += [req.headers.get("x-dorme-token", "").strip(), req.query.get("token", "")]
        for token in candidates:
            sid = self.auth.check(token) if token else None
            if sid:
                return {"kind": "app", "id": "s-" + sid, "authenticated": True}
        if self.trust_loopback and req.is_loopback and "origin" not in req.headers:
            return {"kind": "local", "id": "local", "authenticated": True}
        peer = (req.peer or ("?",))[0]
        return {"kind": "app", "id": "anon-" + str(peer), "authenticated": False}

    def _require(self, source):
        if not source["authenticated"]:
            raise HttpError(401, "Pair first: POST /api/v1/pair")

    async def _command(self, writer, name, args, source, cid=None):
        reply = await self.coord.submit({"id": cid or f"http-{time.monotonic_ns()}", "name": name, "args": args}, source)
        status = 200 if reply["ok"] else ACK_HTTP_STATUS.get(reply["code"], 409)
        await self._send_json(writer, status, reply)

    async def _route(self, req, reader, writer):
        p, m = req.path.rstrip("/") or "/", req.method
        source = self._session(req)
        if p == "/api/v1/info" and m == "GET":
            st = self.coord.state()
            await self._send_json(writer, 200, {"name": "DORM-E", "api": api.API_VERSION,
                                                "software": api.SOFTWARE_VERSION, "mode": st["robot"]["mode"],
                                                "simulated": st["robot"]["simulated"],
                                                "paired": source["authenticated"], "pin_source": self.auth.pin_source})
        elif p == "/api/v1/pair" and m == "POST":
            body = req.json()
            token, code, wait_s = await self.auth.pair_async(str(body.get("pin", "")), body.get("client_name", "iPhone"))
            if not token:
                await self._send_json(writer, ACK_HTTP_STATUS[code], ack(None, False, code, result={"retry_after_s": wait_s}))
            else:
                # paired: the on-screen code has done its job (used, expired, or the label PIN was typed instead)
                self.auth.cancel_code()
                self.coord.hide_pairing()
                await self._send_json(writer, 200, ack(None, True, result={"token": token}))
        elif p == "/api/v1/pair/show" and m == "POST":
            # The code is drawn on the robot's own screen and never put in any reply: seeing the robot is the proof.
            if self.coord.face.status()["status"] not in ("ok", "simulated"):
                await self._send_json(writer, 503, ack(None, False, "UNAVAILABLE",
                                                       result={"reason": "The robot's screen is not available. Use the PIN."}))
            else:
                code, left_s, err, wait_s = self.auth.show_code()
                if not code:
                    await self._send_json(writer, ACK_HTTP_STATUS[err], ack(None, False, err, result={"retry_after_s": wait_s}))
                else:
                    self.coord.show_pairing(code, left_s, self.provisioner.qr_payload())
                    if self.coord.face.status()["status"] == "simulated":
                        print(f"SIMULATOR on-screen pairing code: {code}", flush=True)   # no real screen; protects nothing real
                    await self._send_json(writer, 200, ack(None, True, result={"expires_in_s": left_s,
                                                                                "shown_on": "robot_screen"}))
        elif p == "/api/v1/pair/open" and m == "POST":
            self._require(source)                    # a paired phone lets another phone pair over Bluetooth
            self.pair_open_until = time.monotonic() + 300
            await self._send_json(writer, 200, ack(None, True, result={"open_for_s": 300}))
        elif p == "/api/v1/pair/phones" and m == "GET":
            self._require(source)
            await self._send_json(writer, 200, {"phones": self.auth.session_names(), "this": source["id"][2:] if source["id"].startswith("s-") else None,
                                                "bluetooth_pairing_open": self.ble_pairing_open()})
        elif p == "/api/v1/pair/forget" and m == "POST":
            self._require(source)
            sid = req.json().get("id")
            if not isinstance(sid, str) or sid not in {s["id"] for s in self.auth.session_names()}:
                raise HttpError(404, "No such phone")
            self.auth.revoke(sid)
            await self._send_json(writer, 200, ack(None, True, result={"forgotten": sid}))
        elif p == "/api/v1/voice" and m == "POST":
            # 2026-11-30: the on-robot "Hey Dory" listener (listen.py) only; never reachable from the network.
            if not (req.is_loopback and "origin" not in req.headers):
                raise HttpError(403, "Voice events are local to the robot")
            try:
                reply = await self.coord.voice_event(req.json())
            except (ValueError, TypeError) as exc:
                raise HttpError(400, f"Bad voice event ({exc})")
            await self._send_json(writer, 200, reply)
        elif p == "/api/v1/stop" and m == "POST":
            await self._command(writer, api.CMD_STOP, {}, source)        # no pairing needed, by design
        elif p == "/api/v1/commands" and m == "POST":
            body = req.json()
            await self._command(writer, body.get("name"), body.get("args") or {}, source, body.get("id"))
        elif p == "/api/v1/state" and m == "GET":
            self._require(source)
            await self._send_json(writer, 200, self.coord.state())
        elif p == "/api/v1/capabilities" and m == "GET":
            self._require(source)
            await self._send_json(writer, 200, self.coord.capabilities())
        elif p == "/api/v1/tasks" and m == "GET":
            self._require(source)
            await self._send_json(writer, 200, {"catalog": self.coord.tasks.catalog(), **self.coord.tasks.snapshot()})
        elif p == "/api/v1/tasks" and m == "POST":
            await self._command(writer, api.CMD_TASK_START, req.json(), source)
        elif p.startswith("/api/v1/tasks/") and p.endswith("/cancel") and m == "POST":
            await self._command(writer, api.CMD_TASK_CANCEL, {"task_id": p.split("/")[4]}, source)
        elif p == "/api/v1/faults/rearm" and m == "POST":
            await self._command(writer, api.CMD_FAULT_REARM, req.json(), source)
        elif p == "/api/v1/camera/snapshot.jpg" and m == "GET":
            self._require(source)
            await self._snapshot(writer)
        elif p == "/api/v1/camera/last.jpg" and m == "GET":
            self._require(source)
            if not self.coord.last_photo:
                raise HttpError(404, "No photo yet")
            await self._send(writer, 200, self.coord.last_photo, "image/jpeg")
        elif p == "/api/v1/camera/stream.mjpg" and m == "GET":
            self._require(source)
            await self._mjpeg(writer)
        elif p == IMAGE_PATH and m == "POST":
            self._require(source)
            store = self.coord.screen_store
            if not store.available():
                await self._send_json(writer, 503, ack(None, False, "UNAVAILABLE", message=store.status()["reason"]))
                return
            try:
                name = store.save_png(req.body)
            except ValueError as exc:
                await self._send_json(writer, 400, ack(None, False, "BAD_REQUEST", message=str(exc)))
                return
            await self._send_json(writer, 200, ack(None, True, result={"file": name}))
        elif p == "/api/v1/ws" and m == "GET":
            if not source["authenticated"]:
                log.warning("WebSocket upgrade refused (401): no valid token from %s; headers seen: %s",
                            (req.peer or ("?",))[0], sorted(k for k in req.headers if k != "authorization"))
            self._require(source)
            await self._websocket(req, reader, writer, source)
        elif p in ("/api/v1/ai/usage", "/api/v1/ai/usage/refresh") and m == "GET":
            # 2026-12-01: the app's AI Usage section. Counts, timings and quota numbers from dorme-ai (loopback);
            # never keys. Paired phones only.
            self._require(source)
            status, body = await asyncio.to_thread(ai_usage,
                                                     p.endswith("/refresh") or req.query.get("refresh") == "1")
            await self._send_json(writer, status, body)
        elif p == "/api/v1/ai/mode" and m == "GET":
            # 2026-12-08: interview mode (only the name, or a follow-up right after an answer). Paired phones only.
            self._require(source)
            status, body = await asyncio.to_thread(ai_mode)
            await self._send_json(writer, status, body)
        elif p == "/api/v1/ai/mode" and m == "POST":
            self._require(source)
            on = req.json().get("interview")
            if not isinstance(on, bool):
                await self._send_json(writer, 400, ack(None, False, "BAD_REQUEST",
                                                       message="interview must be true or false."))
            else:
                status, body = await asyncio.to_thread(ai_mode, on)
                if status == 200:
                    log.info("app %s turned interview mode %s", source.get("id"), "on" if body["interview"] else "off")
                    await self._send_json(writer, 200, ack(None, True, result=body))
                else:
                    await self._send_json(writer, 200, ack(None, False, "UNAVAILABLE", message=body["error"]))
        elif p.startswith(("/api/v1/system", "/api/v1/network", "/api/v1/remote", "/api/v1/ble/",
                           "/api/v1/maintenance")):
            await self._admin_route(p, m, req, writer, source)
        elif p.startswith("/api/v1/"):
            raise HttpError(404, "No such endpoint")
        else:
            raise HttpError(404, "DORM-E app API lives under /api/v1/")

    # ------------------------------------------------------------------ system, network, remote, BLE setup
    async def _admin_call(self, writer, op, **args):
        admin = self.coord.admin
        if admin is None:
            await self._send_json(writer, 503, ack(None, False, "UNAVAILABLE", "No admin helper on this robot."))
            return None
        reply = await admin.call(op, **args)
        if not reply.get("ok"):
            await self._send_json(writer, 409, ack(None, False, "UNAVAILABLE", reply.get("error") or "Refused."))
            return None
        return reply.get("result") or {}

    async def _admin_route(self, p, m, req, writer, source):
        loopback_only = p.startswith("/api/v1/ble/")
        if loopback_only:
            if not (req.is_loopback and "origin" not in req.headers):
                raise HttpError(403, "Bluetooth setup endpoints are local to the robot")
        else:
            self._require(source)
        if p == "/api/v1/system" and m == "GET":
            await self._send_json(writer, 200, {"parts": self.coord.health_items(), "vitals": self.coord.vitals.data,
                                                "network": self.coord.network_view()})
        elif p == "/api/v1/network/wifi" and m == "GET":
            status = await self._admin_call(writer, "wifi.status")
            if status is not None:
                saved = await self.coord.admin.call("wifi.saved")
                await self._send_json(writer, 200, dict(status, saved=(saved.get("result") or {}).get("saved", [])))
        elif p == "/api/v1/network/wifi/scan" and m == "GET":
            result = await self._admin_call(writer, "wifi.scan")
            if result is not None:
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/network/wifi/result" and m == "GET":
            result = await self._admin_call(writer, "wifi.result")
            if result is not None:
                await self.settle_hold(result)
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/network/wifi" and m == "POST":
            body = req.json()
            args = {k: body[k] for k in ("ssid", "psk", "eap", "hidden", "priority", "connect", "force", "sae") if k in body}
            if args.get("connect"):
                self.coord.hold_maintenance("wifi", WIFI_SWITCH_HOLD_S, "Joining " + str(args.get("ssid"))[:32])
            result = await self._admin_call(writer, "wifi.add", **args)
            if result is not None:
                await self.settle_hold()
                await self._send_json(writer, 200, ack(None, True, result=result))
            else:
                self.coord.maint.release("wifi")
        elif p == "/api/v1/network/wifi/forget" and m == "POST":
            body = req.json()
            result = await self._admin_call(writer, "wifi.forget", ssid=body.get("ssid"), force=bool(body.get("force")))
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/network/diagnose" and m == "GET":
            result = await self._admin_call(writer, "wifi.diagnose", timeout=45)
            if result is not None:
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/network/state" and m == "GET":
            result = await self._admin_call(writer, "net.state")
            if result is not None:
                await self._send_json(writer, 200, dict(result, maintenance=self.coord.maint.view()))
        elif p == "/api/v1/network/wifi/pending_cert" and m == "GET":
            result = await self._admin_call(writer, "wifi.pending_cert")
            if result is not None:
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/network/wifi/trust" and m == "POST":
            body = req.json()
            self.coord.hold_maintenance("wifi", WIFI_SWITCH_HOLD_S, "Joining " + str(body.get("ssid"))[:32])
            result = await self._admin_call(writer, "wifi.trust", ssid=body.get("ssid"), sha256=body.get("sha256"))
            if result is not None:
                await self.settle_hold()
                await self._send_json(writer, 200, ack(None, True, result=result))
            else:
                self.coord.maint.release("wifi")
        elif p == "/api/v1/network/wifi/priority" and m == "POST":
            body = req.json()
            result = await self._admin_call(writer, "wifi.priority", ssid=body.get("ssid"), priority=body.get("priority", 0))
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/network/policy" and m == "POST":
            result = await self._admin_call(writer, "net.policy", hotspot=req.json().get("hotspot"))
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/network/hotspot" and m == "GET":
            result = await self._admin_call(writer, "hotspot.info")
            if result is not None:
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/network/hotspot" and m == "POST":
            body = req.json()
            action = body.get("action")
            if action not in ("start", "stop"):
                raise HttpError(400, "action must be start or stop")
            if action == "start":
                minutes = max(1, min(60, int(body.get("minutes", 20))))
                self.coord.hold_maintenance("hotspot", 90, "Starting the maintenance network")
                result = await self._admin_call(writer, "hotspot.start", minutes=minutes)
            else:
                result = await self._admin_call(writer, "hotspot.stop")
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/maintenance" and m == "GET":
            await self._send_json(writer, 200, self.coord.maint.view())
        elif p == "/api/v1/ble/resume" and m == "POST":
            await self._ble_resume(req, writer)
        elif p == "/api/v1/ble/cmd" and m == "POST":
            await self._ble_command(req, writer)
        elif p == "/api/v1/ble/netinfo" and m == "GET":
            await self._send_json(writer, 200, await self.ble_netinfo())
        elif p == "/api/v1/system/restart" and m == "POST":
            result = await self._admin_call(writer, "service.restart", unit=req.json().get("unit"))
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p in ("/api/v1/system/reboot", "/api/v1/system/poweroff") and m == "POST":
            if not req.json().get("confirm"):
                await self._send_json(writer, 409, ack(None, False, "CONFIRM_REQUIRED"))
                return
            result = await self._admin_call(writer, "system." + p.rsplit("/", 1)[1])
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/remote/enable" and m == "POST":
            result = await self._admin_call(writer, "remote.up", timeout=40)
            if result is not None:
                await self._send_json(writer, 200, ack(None, True, result=result))
        elif p == "/api/v1/ble/code" and m == "POST":
            code, left_s, err, wait_s = self.auth.show_code()
            if code:
                self.coord.show_pairing(code, left_s, self.provisioner.qr_payload())
            await self._send_json(writer, 200 if code else 423, ack(None, bool(code), None if code else err,
                                                                     result={"expires_in_s": left_s}))
        elif p == "/api/v1/ble/hello" and m == "POST":
            # Bluetooth pairing, two steps (provision.py): a hello shows a code on the robot's screen; a proof of that
            # code gets the welcome. The code leaves the screen as soon as a phone pairs. Loopback only (BLE bridge).
            body = req.json()
            now = time.monotonic()
            self.hello_times = [t for t in self.hello_times if now - t < 60] + [now]
            if len(self.hello_times) > 20:
                await self._send_json(writer, 429, ack(None, False, "LOCKED_OUT", "Too many pairing tries. Wait a minute."))
                return
            try:
                phone_pub = base64.b64decode(body.get("pub", ""), validate=True)
                proof = base64.b64decode(body["proof"], validate=True) if body.get("proof") else None
            except (ValueError, TypeError):
                raise HttpError(400, "pub and proof must be base64")
            if len(phone_pub) != 32:
                raise HttpError(400, "phone key must be 32 bytes")
            if self.auth.clock() < self.auth.locked_until:
                await self._send_json(writer, 429, ack(None, False, "LOCKED_OUT", "Too many wrong codes. Wait a minute."))
                return
            if proof is None:
                name = " ".join(str(body.get("name") or "iPhone").split())[:40] or "iPhone"
                code, seconds, err, _ = self.auth.show_code()
                if err:
                    await self._send_json(writer, 429, ack(None, False, err, "Too many wrong codes. Wait a minute."))
                    return
                self.coord.show_pairing(code, seconds)
                robot_pub = self.provisioner.ble_start(phone_pub, name, seconds)
                await self._send_json(writer, 200, ack(None, True, result={"robot_pub": base64.b64encode(robot_pub).decode(),
                                                                            "code_seconds": seconds}))
                return
            code = self.auth.active_code()
            if code is None:
                await self._send_json(writer, 409, ack(None, False, "NO_CODE", "The code expired. Start pairing again."))
                return
            hit = self.provisioner.ble_check(phone_pub, proof, code)
            if hit is None:
                self.auth.note_failure()
                if self.auth.clock() < self.auth.locked_until:
                    self.auth.cancel_code()
                    self.coord.hide_pairing()
                await self._send_json(writer, 403, ack(None, False, "BAD_PIN", "That code does not match DORM-E's screen."))
                return
            key, robot_pub, name = hit
            self.auth.cancel_code()                 # used up: off the screen now
            self.auth.failures, self.auth.lock_s = 0, 60
            self.coord.hide_pairing()
            blob = self.provisioner.ble_seal_welcome(phone_pub, key, robot_pub, await self.ble_welcome(name))
            self.coord.show_paired_notice(name)
            await self._send_json(writer, 200, ack(None, True, result={"blob": base64.b64encode(blob).decode()}))
        elif p == "/api/v1/ble/scan" and m == "GET":
            result = await self._admin_call(writer, "wifi.scan")
            if result is not None:
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/ble/result" and m == "GET":
            result = await self._admin_call(writer, "wifi.result")
            if result is not None:
                await self.settle_hold(result)
                await self._send_json(writer, 200, result)
        elif p == "/api/v1/ble/wifi" and m == "POST":
            try:
                blob = base64.b64decode(req.json().get("blob", ""), validate=True)
            except (ValueError, TypeError):
                raise HttpError(400, "blob must be base64")
            creds, err = self.provisioner.open_sealed(blob)
            if err:
                await self._send_json(writer, 403 if err == "BAD_PIN" else 409,
                                      ack(None, False, err if err in api.ACK_CODES else "BAD_REQUEST"))
                return
            self.coord.hide_pairing()
            args = {k: creds[k] for k in ("ssid", "psk", "eap", "hidden", "sae", "priority") if k in creds}
            self.coord.hold_maintenance("provisioning", WIFI_SWITCH_HOLD_S, "Bluetooth Wi-Fi setup")
            result = await self._admin_call(writer, "wifi.add", connect=True, **args)
            if result is not None:
                await self.settle_hold()
                await self._send_json(writer, 200, ack(None, True, result=result))
            else:
                self.coord.maint.release("provisioning")
        else:
            raise HttpError(404, "No such endpoint")

    async def settle_hold(self, result=None):
        """Release the Wi-Fi motion lock as soon as the switch has an outcome (else it expires by itself)."""
        if result is None and self.coord.admin is not None:
            reply = await self.coord.admin.call("wifi.result", timeout=5)
            result = reply.get("result") if reply.get("ok") else None
        if isinstance(result, dict) and result.get("ok") is not None:
            self.coord.maint.release("wifi")
            self.coord.maint.release("provisioning")

    # ------------------------------------------------------------------ Bluetooth recovery (2026-11-29)
    async def _ble_resume(self, req, writer):
        """A phone that paired before re-opens a Bluetooth session with its token (provision.ble_resume)."""
        body = req.json()
        now = time.monotonic()
        self.hello_times = [t for t in self.hello_times if now - t < 60] + [now]
        if len(self.hello_times) > 20 or self.auth.clock() < self.auth.locked_until:
            await self._send_json(writer, 429, ack(None, False, "LOCKED_OUT", "Too many tries. Wait a minute."))
            return
        try:
            phone_pub = base64.b64decode(body.get("pub", ""), validate=True)
        except (ValueError, TypeError):
            raise HttpError(400, "pub must be base64")
        sid = str(body.get("sid") or "")
        entry = (self.auth.data.get("sessions") or {}).get(sid)
        if len(phone_pub) != 32 or not entry:
            await self._send_json(writer, 403, ack(None, False, "UNAUTHORIZED",
                                                   "DORM-E does not know this phone. Pair with the code on its screen."))
            return
        welcome = await self.ble_welcome(entry.get("name") or "iPhone", issue=False)
        blob = self.provisioner.ble_resume(phone_pub, entry["hash"], welcome)
        await self._send_json(writer, 200, ack(None, True, result={"blob": base64.b64encode(blob).decode()}))

    async def ble_netinfo(self):
        """Public, small: what someone at the robot needs to register it or to see why it is offline."""
        info = {"v": 1}
        admin = self.coord.admin
        if admin is not None:
            st = await admin.call("net.state", timeout=5)
            r = st.get("result") or {}
            info.update(mac=r.get("mac"), st=r.get("state"), off=r.get("offline_s"), pol=r.get("policy"),
                        ap=1 if r.get("state") == "hotspot" else 0)
        net = self.coord.network_view()
        info.update(ssid=net.get("wifi_ssid"), ip=(net.get("ipv4") or [None])[0],
                    mt=1 if self.coord.maint.active() else 0)
        info["mac"] = info.get("mac") or net.get("mac")
        return {k: v for k, v in info.items() if v is not None}

    BLE_OPS = {"wifi.status", "wifi.saved", "wifi.result", "wifi.pending_cert", "wifi.trust", "wifi.forget", "wifi.presets",
               "wifi.priority", "wifi.diagnose", "net.state", "net.policy", "hotspot.start", "hotspot.stop",
               "hotspot.info", "remote.up", "maintenance", "system.reboot"}

    async def _ble_command(self, req, writer):
        try:
            blob = base64.b64decode(req.json().get("blob", ""), validate=True)
        except (ValueError, TypeError):
            raise HttpError(400, "blob must be base64")
        request, key = self.provisioner.open_command(blob)
        if request is None:
            code = key
            await self._send_json(writer, 403 if code in ("BAD_PIN", "UNAUTHORIZED") else 409,
                                  ack(None, False, code if code in api.ACK_CODES else "BAD_REQUEST"))
            return
        reply = await self.run_ble_op(request)
        sealed = seal_reply(key, reply)
        await self._send_json(writer, 200, ack(None, True, result={"blob": base64.b64encode(sealed).decode()}))

    async def run_ble_op(self, request):
        """One sealed Bluetooth command -> {"ok", "result" | "error"} (compact: one BLE long read, 512 bytes)."""
        op = request.get("op")
        args = {k: v for k, v in request.items() if k != "op"}
        if op not in self.BLE_OPS:
            return {"ok": False, "error": "Not available over Bluetooth."}
        if op == "maintenance":
            return {"ok": True, "result": self.coord.maint.view()}
        if op == "system.reboot" and args.get("confirm") is not True:
            return {"ok": False, "error": "Confirm the restart."}
        if op == "wifi.trust":
            self.coord.hold_maintenance("provisioning", WIFI_SWITCH_HOLD_S, "Bluetooth Wi-Fi setup")
        if op == "hotspot.start":
            self.coord.hold_maintenance("hotspot", 90, "Starting the maintenance network")
            args["minutes"] = max(1, min(60, int(args.get("minutes", 20))))
        admin = self.coord.admin
        if admin is None:
            return {"ok": False, "error": "No admin helper on this robot."}
        reply = await admin.call(op, timeout=45 if op == "wifi.diagnose" else 30, **args)
        if not reply.get("ok"):
            if op in ("wifi.trust", "hotspot.start"):
                self.coord.maint.release("provisioning" if op == "wifi.trust" else "hotspot")
            return {"ok": False, "error": (reply.get("error") or "Refused.")[:160]}
        if op == "wifi.result":
            await self.settle_hold(reply.get("result"))
        elif op == "wifi.trust":
            await self.settle_hold()
        return {"ok": True, "result": compact_for_ble(op, reply.get("result") or {})}

    # ------------------------------------------------------------------ camera
    async def _snapshot(self, writer):
        cam = self.coord.camera
        if not cam.available():
            await self._send_json(writer, 503, {"error": cam.status().get("reason")})
            return
        try:
            frame = await asyncio.wait_for(cam.snapshot(), 8)
        except (RuntimeError, asyncio.TimeoutError):
            await self._send_json(writer, 503, {"error": "Camera did not deliver a frame."})
            return
        await self._send(writer, 200, frame, "image/jpeg")

    async def _mjpeg(self, writer):
        cam = self.coord.camera
        if not cam.available():
            await self._send_json(writer, 503, {"error": cam.status().get("reason")})
            return
        boundary = "dormeframe"
        sock = writer.get_extra_info("socket")
        if sock is not None:        # 2026-11-30 latency: small send buffer, so a slow link drops frames instead of queueing them
            try:
                import socket as _socket
                sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)
                sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_SNDBUF, 128 * 1024)
            except OSError:
                pass
        writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary={boundary}\r\n"
                      "Cache-Control: no-store\r\nConnection: close\r\n\r\n").encode())
        try:
            async for frame in cam.frames():
                writer.write(f"--{boundary}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode()
                             + frame + b"\r\n")
                await writer.drain()
        except (ConnectionError, RuntimeError, asyncio.TimeoutError):
            pass

    # ------------------------------------------------------------------ WebSocket
    async def _websocket(self, req, reader, writer, source):
        h = req.headers
        log.info("WebSocket upgrade from %s: %s", (req.peer or ("?",))[0],
                 {k: v for k, v in h.items() if k not in ("authorization", "x-dorme-token", "cookie")})
        if h.get("upgrade", "").lower() != "websocket" or "sec-websocket-key" not in h:
            raise HttpError(400, "Expected a WebSocket upgrade")
        if h.get("sec-websocket-version") != "13":
            raise HttpError(400, "WebSocket version 13 required")
        origin = h.get("origin")
        if origin and urlsplit(origin).netloc != h.get("host"):
            log.warning("WebSocket refused (403): origin %r host %r", origin, h.get("host"))
            raise HttpError(403, "Cross-origin WebSocket refused")
        accept = base64.b64encode(hashlib.sha1((h["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        self._conn_counter += 1
        client_source = dict(source, id=f"{source['id']}#ws{self._conn_counter}")
        ws = WebSocketConn(reader, writer)
        self.ws_clients.add(ws)
        queue = asyncio.Queue(maxsize=200)

        def listener(msg):
            if queue.full():
                ws.close_now()      # slow client: drop it rather than buffer without bound
                return
            queue.put_nowait(msg)

        self.coord.add_listener(listener)
        sender = asyncio.get_running_loop().create_task(self._ws_sender(ws, queue))
        try:
            await ws.send_json({"v": api.API_VERSION, "type": "hello", "client": client_source["id"],
                                "state": self.coord.state(), "capabilities": self.coord.capabilities()})
            bucket, bucket_at = WS_RATE_PER_S, time.monotonic()
            while True:
                text = await ws.receive_text(timeout=15)
                if text is None:
                    break
                now = time.monotonic()
                bucket = min(WS_RATE_PER_S, bucket + (now - bucket_at) * WS_RATE_PER_S)
                bucket_at = now
                try:
                    msg = json.loads(text)
                except ValueError:
                    await ws.send_json(ack(None, False, "BAD_REQUEST"))
                    continue
                if not isinstance(msg, dict) or msg.get("type") != "command":
                    await ws.send_json(ack(msg.get("id") if isinstance(msg, dict) else None, False, "BAD_REQUEST"))
                    continue
                if bucket < 1 and msg.get("name") != api.CMD_STOP:     # stop is never rate limited
                    await ws.send_json(ack(msg.get("id"), False, "RATE_LIMITED"))
                    continue
                bucket -= 1
                reply = await self.coord.submit(msg, client_source)
                await ws.send_json(reply)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError, WsClosed):
            pass
        finally:
            self.coord.remove_listener(listener)
            sender.cancel()
            self.ws_clients.discard(ws)
            await self.coord.client_gone(client_source["kind"], client_source["id"])
            ws.close_now()

    async def _ws_sender(self, ws, queue):
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), 5)
                    await ws.send_json(msg)
                except asyncio.TimeoutError:
                    await ws.ping()
        except (ConnectionError, WsClosed, asyncio.CancelledError):
            pass


class WsClosed(Exception):
    pass


class WebSocketConn:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.lock = asyncio.Lock()
        self.closed = False

    async def _send_frame(self, opcode, payload):
        if self.closed:
            raise WsClosed()
        n = len(payload)
        if n < 126:
            header = struct.pack("!BB", 0x80 | opcode, n)
        elif n < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 126, n)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 127, n)
        async with self.lock:
            self.writer.write(header + payload)
            await self.writer.drain()

    async def send_json(self, obj):
        await self._send_frame(0x1, json.dumps(obj, separators=(",", ":")).encode())

    async def ping(self):
        await self._send_frame(0x9, b"dorme")

    async def receive_text(self, timeout=15):
        """Next text message, or None on close. Pings are answered; pongs only refresh the timer."""
        while True:
            head = await asyncio.wait_for(self.reader.readexactly(2), timeout)
            b1, b2 = head
            fin, opcode, masked, length = b1 & 0x80, b1 & 0x0F, b2 & 0x80, b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", await self.reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
            if not masked or length > MAX_WS_FRAME or not fin:
                await self._close(1002 if not masked else 1009)
                return None
            mask = await self.reader.readexactly(4)
            data = bytearray(await self.reader.readexactly(length))
            for i in range(length):
                data[i] ^= mask[i % 4]
            if opcode == 0x8:
                await self._close(1000)
                return None
            if opcode == 0x9:
                await self._send_frame(0xA, bytes(data))
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                return data.decode("utf-8", "replace")
            await self._close(1003)
            return None

    async def _close(self, code):
        try:
            await self._send_frame(0x8, struct.pack("!H", code))
        except (WsClosed, ConnectionError):
            pass
        self.closed = True

    def close_now(self):
        self.closed = True
        try:
            self.writer.close()
        except Exception:
            pass
