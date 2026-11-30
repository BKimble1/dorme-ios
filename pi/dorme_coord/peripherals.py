"""Camera, audio and BLE status with truthful availability.

Each service reports one of: available / detected / advertising (real hardware answered),
simulated (synthetic, labelled), unavailable (with the reason). Nothing here claims a device
works because it is on the parts list.
"""
import asyncio
import io
import json
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path


# =============================== camera ===============================
class JpegSplitter:
    """Splits a byte stream of concatenated JPEGs (rpicam-vid --codec mjpeg -o -) into frames."""

    def __init__(self, max_frame=2_000_000):
        self.buf = bytearray()
        self.max_frame = max_frame

    def feed(self, data):
        self.buf.extend(data)
        frames = []
        while True:
            start = self.buf.find(b"\xff\xd8")
            if start < 0:
                self.buf.clear()
                return frames
            if start > 0:
                del self.buf[:start]
            end = self.buf.find(b"\xff\xd9", 2)
            if end < 0:
                if len(self.buf) > self.max_frame:
                    self.buf.clear()
                return frames
            frames.append(bytes(self.buf[:end + 2]))
            del self.buf[:end + 2]


class CameraService:
    kind = "none"

    def __init__(self, reason="No camera configured."):
        self.reason = reason
        self.subscribers = 0

    def status(self):
        return {"status": "unavailable", "reason": self.reason}

    def available(self):
        return self.status()["status"] in ("available", "simulated")

    async def frames(self):
        raise RuntimeError(self.reason)
        yield b""  # pragma: no cover

    async def snapshot(self):
        async for frame in self.frames():
            return frame
        raise RuntimeError("no frame")


class SimCamera(CameraService):
    """Synthetic portrait test card, clearly marked SIMULATED. Needs Pillow."""
    kind = "simulated"

    def __init__(self, fps=4):
        super().__init__()
        self.fps = fps
        try:
            from PIL import Image, ImageDraw  # noqa: F401
            self._ok = True
        except ImportError:
            self._ok = False
            self.reason = "Pillow is not installed, so the simulator cannot draw test frames."

    def status(self):
        if not self._ok:
            return {"status": "unavailable", "reason": self.reason}
        return {"status": "simulated", "reason": "Synthetic test frames. No real camera."}

    def render(self, t):
        from PIL import Image, ImageDraw
        w, h = 360, 480
        img = Image.new("RGB", (w, h), (236, 232, 224))
        d = ImageDraw.Draw(img)
        for i, c in enumerate([(220, 90, 70), (240, 180, 60), (90, 170, 110), (70, 120, 200), (130, 90, 180)]):
            d.rectangle((i * w // 5, 0, (i + 1) * w // 5, 60), fill=c)
        x = int((w - 60) * (0.5 + 0.45 * __import__("math").sin(t * 1.3)))
        d.ellipse((x, 200, x + 60, 260), fill=(30, 30, 30))
        d.rectangle((0, h - 70, w, h), fill=(20, 20, 20))
        d.text((14, h - 58), "SIMULATED CAMERA", fill=(255, 255, 255))
        d.text((14, h - 34), time.strftime("%H:%M:%S") + "  no real image", fill=(200, 200, 200))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=70)
        return out.getvalue()

    async def frames(self):
        if not self._ok:
            raise RuntimeError(self.reason)
        self.subscribers += 1
        try:
            while True:
                yield self.render(time.monotonic())
                await asyncio.sleep(1 / self.fps)
        finally:
            self.subscribers -= 1


def parse_camera_list(text):
    """`rpicam-hello --list-cameras` output -> (sensor or None, reason). Example line:
    `0 : ov5647 [2592x1944 10-bit GBRG] (/base/soc/i2c0mux/i2c@1/ov5647@36)`."""
    if "Available cameras" not in text or "No cameras available" in text:
        return None, "No camera detected on the CSI port."
    for line in text.split("Available cameras", 1)[1].splitlines():
        head = line.strip()
        if head[:1].isdigit() and " : " in head:
            return head.split(" : ", 1)[1].split()[0].lower(), None
    return None, "No camera detected on the CSI port."


class RpiCamera(CameraService):
    """OV5647 through rpicam-vid MJPEG, one rpicam-vid shared by every viewer, started on the first viewer and
    stopped when the last one leaves. The picture is portrait (sensor turned 90 deg in A03); rpicam can only
    rotate 180, so frames go out unrotated and `rotation_deg` tells the app how to turn them.

    2026-11-30 (camera bring-up): availability is decided while running, not once at start-up. The old start-up
    check read status() before its background probe had finished, saw "Checking for a camera." and replaced
    the camera with a permanent "unavailable" stub, so the app showed no camera whatever was plugged in.
    rpicam-vid is restarted (with back-off) if it exits while someone is watching, and its last error is kept."""
    kind = "rpicam"
    PROBE_EVERY_S = 30          # while no camera is known
    PROBE_EVERY_OK_S = 300      # while a camera is known and idle (never while streaming: the stream is the proof)
    FRAME_TIMEOUT_S = 10        # a viewer gives up (and the app reconnects) after this long without a frame

    def __init__(self, width=640, height=480, fps=8, quality=60, *, command=None, probe=None, extra_args=()):
        super().__init__()
        self.width, self.height, self.fps, self.quality = width, height, fps, quality
        self.extra_args = list(extra_args)
        self._command = command          # tests: a fake rpicam-vid
        self._probe_fn = probe or self._do_probe
        self._probe_at = 0.0
        self._probe = None
        self._probing = False
        self._proc = None
        self._latest = None
        self._latest_at = 0.0
        self._cond = asyncio.Condition()
        self._reader = None
        self.frames_total = 0
        self.restarts = 0
        self.last_error = None
        self._fps_window = []

    @property
    def clients(self):
        return self.subscribers

    def _do_probe(self):
        if not sys.platform.startswith("linux"):
            return {"status": "unavailable", "reason": "Not a Raspberry Pi."}
        tool = shutil.which("rpicam-hello") or shutil.which("libcamera-hello")
        if not shutil.which("rpicam-vid") or not tool:
            return {"status": "unavailable", "reason": "rpicam-apps is not installed."}
        try:
            out = subprocess.run([tool, "--list-cameras"], capture_output=True, text=True, timeout=8)
            text = out.stdout + out.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"status": "unavailable", "reason": f"Camera probe failed ({exc.__class__.__name__})."}
        sensor, reason = parse_camera_list(text)
        if sensor is None:
            return {"status": "unavailable", "reason": reason}
        return {"status": "available", "reason": None, "sensor": sensor}

    def _streaming(self):
        return self._reader is not None and time.monotonic() - self._latest_at < 3

    def _stats(self):
        now = time.monotonic()
        recent = [t for t in self._fps_window if now - t < 5]
        return {"clients": self.subscribers, "streaming": self._streaming(),
                "fps": round(len(recent) / 5, 1) if recent else 0.0, "frames": self.frames_total,
                "restarts": self.restarts, "last_error": self.last_error,
                "width": self.width, "height": self.height, "target_fps": self.fps}

    def status(self):
        """Never blocks: the probe (rpicam-hello, up to 8 s) runs in a thread (2026-11-26 build audit)."""
        import threading
        now = time.monotonic()
        if self._streaming():
            return dict(self._probe or {}, status="available", reason=None, **self._stats())
        known = self._probe is not None and self._probe.get("status") == "available"
        due = self._probe is None or now - self._probe_at > (self.PROBE_EVERY_OK_S if known else self.PROBE_EVERY_S)
        if due and not self._probing:
            self._probing, self._probe_at = True, now

            def probe():
                try:
                    self._probe = self._probe_fn()
                finally:
                    self._probing = False
            if sys.platform.startswith("linux") and self._command is None:
                threading.Thread(target=probe, daemon=True).start()
            else:
                probe()
        base = dict(self._probe or {"status": "unavailable", "reason": "Checking for a camera."})
        return dict(base, **self._stats())

    def _cmd(self):
        if self._command:
            return list(self._command)
        # --flush: write each frame out at once (latency). nice: the face, linkd and the coordinator come first.
        return ["nice", "-n", "5", "rpicam-vid", "-t", "0", "--codec", "mjpeg", "--width", str(self.width),
                "--height", str(self.height), "--framerate", str(self.fps), "--quality", str(self.quality),
                "--nopreview", "--flush", *self.extra_args, "-o", "-"]

    async def _run(self):
        backoff = 0.25
        try:
            while self.subscribers > 0:
                started = time.monotonic()
                try:
                    proc = await asyncio.create_subprocess_exec(*self._cmd(), stdout=asyncio.subprocess.PIPE,
                                                                stderr=asyncio.subprocess.PIPE)
                except OSError as exc:
                    self.last_error = f"rpicam-vid did not start ({exc.__class__.__name__})."
                    proc = None
                if proc is not None:
                    self._proc = proc
                    err_tail = []

                    async def read_err():
                        async for line in proc.stderr:
                            text = line.decode("utf-8", "replace").strip()
                            if text:
                                err_tail.append(text)
                                del err_tail[:-6]
                    err_task = asyncio.get_running_loop().create_task(read_err())
                    splitter = JpegSplitter()
                    try:
                        while self.subscribers > 0:
                            try:
                                chunk = await asyncio.wait_for(proc.stdout.read(65536), self.FRAME_TIMEOUT_S)
                            except asyncio.TimeoutError:
                                self.last_error = "rpicam-vid sent no picture for %d s." % self.FRAME_TIMEOUT_S
                                break
                            if not chunk:
                                break
                            for frame in splitter.feed(chunk):
                                now = time.monotonic()
                                self.frames_total += 1
                                self._fps_window.append(now)
                                del self._fps_window[:-64]
                                async with self._cond:
                                    self._latest, self._latest_at = frame, now
                                    self._cond.notify_all()
                    finally:
                        if proc.returncode is None:
                            proc.terminate()
                            try:
                                await asyncio.wait_for(proc.wait(), 3)
                            except asyncio.TimeoutError:
                                proc.kill()
                                await proc.wait()
                        err_task.cancel()
                        self._proc = None
                    if self.subscribers > 0 and err_tail:
                        self.last_error = err_tail[-1][:200]
                if self.subscribers == 0:
                    break
                # exited while someone is watching: restart with back-off, and let the probe look again
                self.restarts += 1
                # 0.5 s after a run that lasted, then 1, 2, 4, 8 s if it keeps failing at once
                backoff = 0.5 if time.monotonic() - started > 30 else min(backoff * 2, 8.0)
                self._probe_at = 0.0
                await asyncio.sleep(backoff)
        finally:
            self._reader = None
            async with self._cond:
                self._cond.notify_all()

    async def frames(self):
        if not self.available():
            raise RuntimeError(self.status()["reason"])
        self.subscribers += 1
        try:
            if self._reader is None:
                self._reader = asyncio.get_running_loop().create_task(self._run())
            # a frame older than 1 s (from an earlier viewer) is not sent: a snapshot must be current
            last = self._latest if time.monotonic() - self._latest_at > 1 else None
            while True:
                async with self._cond:
                    try:
                        await asyncio.wait_for(self._cond.wait_for(lambda: self._latest is not last), self.FRAME_TIMEOUT_S)
                    except asyncio.TimeoutError:
                        raise RuntimeError(self.last_error or "The camera stopped sending pictures.")
                    frame = last = self._latest
                yield frame
        finally:
            self.subscribers -= 1


# =============================== audio ===============================
class AudioService:
    """Detects the U16 USB audio card by name. Playback is not wired to the coordinator yet:
    sounds still belong to dorme-audio (dorme_robot), which follows dorme-core's events."""

    def __init__(self, card_match="USB", cards_path="/proc/asound/cards", simulated=False):
        self.card_match = card_match
        self.cards_path = Path(cards_path)
        self.simulated = simulated

    def status(self):
        if self.simulated:
            return {"status": "unavailable", "reason": "The simulator has no audio device.",
                    "playback": "not_connected"}
        try:
            text = self.cards_path.read_text()
        except OSError:
            return {"status": "unavailable", "reason": "No ALSA sound cards on this computer.",
                    "playback": "not_connected"}
        for line in text.splitlines():
            if self.card_match.lower() in line.lower() and "[" in line:
                return {"status": "detected", "reason": "Card found; playback not connected to the coordinator yet.",
                        "card": line.strip()[:80], "playback": "not_connected"}
        return {"status": "unavailable", "reason": f"No sound card matching '{self.card_match}'.",
                "playback": "not_connected"}


# =============================== BLE ===============================
class BleStatus:
    """Reads the status file the BLE bridge (ble_bridge.py) writes while it advertises."""

    def __init__(self, status_file="/run/dorme/ble.json", simulated=False):
        self.path = Path(status_file)
        self.simulated = simulated

    def status(self):
        if self.simulated:
            return {"status": "unavailable", "reason": "The simulator does not advertise over Bluetooth."}
        if not sys.platform.startswith("linux"):
            return {"status": "unavailable", "reason": f"No BlueZ on {platform.system()}."}
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {"status": "not_running", "reason": "dorme-ble bridge is not running."}
        age = time.time() - float(data.get("updated_at", 0))
        if age > 10:
            return {"status": "not_running", "reason": "dorme-ble bridge stopped reporting."}
        return {"status": data.get("state", "unknown"), "reason": data.get("reason")}
