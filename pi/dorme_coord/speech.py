"""DORM-E audio output (2026-11-30): pre-rendered voice lines and sound effects, a prioritised queue with interruption,
volume, the microphone gate, face sync and audio-device handling. Runs inside dorme-listen (listen.py), so the gate
that keeps the robot from hearing itself is a flag in the same process, not a message between services.

Nothing here synthesises speech: the voice lines are WAV files rendered on the laptop (tools/render_voice.py) and
installed under SOUND_DIR. No TTS engine or ONNX model is ever loaded on the robot.

Playback: `aplay` on the USB card by name (plughw converts 22.05 kHz mono to the card's format). PCM is written in
40 ms pieces with the volume applied in software, so an interruption takes effect within about one piece plus the
ALSA buffer; the aplay process is then killed, which drops what is buffered.

Gate: closed just before playback starts, reopened GATE_TAIL_S after aplay has exited (all buffered audio played)
so room echo dies away. A watchdog reopens it if it stays closed longer than the clip plus GATE_MAX_EXTRA_S.
"""
import heapq
import itertools
import json
import logging
import os
import subprocess
import threading
import time
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger("dorme-listen")

SOUND_DIR = Path(os.environ.get("DORME_SOUND_DIR", "/opt/dorme/sounds/v2"))
SETTINGS_FILE = Path(os.environ.get("DORME_AUDIO_SETTINGS", "/var/lib/dorme-audio/settings.json"))
PIECE_S = 0.04
MAX_REMOTE_S = 20.0               # longest sentence accepted from the voice server
MAX_REMOTE_BYTES = 2_000_000
TTS_CONF = Path(os.environ.get("DORME_TTS_CONF", "/var/lib/dorme-audio/tts.json"))
TTS_CACHE = Path(os.environ.get("DORME_TTS_CACHE", "/var/lib/dorme-audio/cache"))
TTS_CACHE_MB = 30
LEAD_S = 0.15                     # how far the writer may run ahead of the sound card
GATE_TAIL_S = 0.30
GATE_MAX_EXTRA_S = 3.0
ENV_RATE = 25                     # face envelope samples per second
DEFAULT_SETTINGS = {"volume": 70, "max_volume": 85, "muted": False, "voice_replies": True}

# priority: lower number wins. A new item interrupts the one playing if its number is lower.
PRIORITY = {"safety": 0, "reply": 1, "ack": 2, "ambient": 3}
EXPIRES_S = {"safety": 3.0, "reply": 4.0, "ack": 1.0, "ambient": 10.0}


def volume_gain(volume, max_volume, muted):
    """0-100 -> linear gain. 0 or muted is silence; 1-100 maps to -40..0 dB; never above max_volume."""
    v = 0 if muted else max(0, min(int(volume), int(max_volume), 100))
    return 0.0 if v == 0 else 10 ** ((-40.0 + 40.0 * v / 100.0) / 20.0)


def envelope(pcm, rate, env_rate=ENV_RATE):
    """Mouth/eye motion for the face: RMS per 1/env_rate s, scaled 0..1 against the clip's own loud parts."""
    x = pcm.astype(np.float32) / 32768.0
    hop = max(1, int(rate / env_rate))
    n = max(1, len(x) // hop)
    rms = np.sqrt(np.mean(x[: n * hop].reshape(n, hop) ** 2, axis=1)) if len(x) >= hop else np.array([0.0])
    ref = float(np.percentile(rms, 95)) or 1.0
    return [round(float(min(1.0, v / ref)), 2) for v in rms]


class Clip:
    def __init__(self, name, pcm, rate, text=None):
        self.name, self.pcm, self.rate, self.text = name, pcm, rate, text
        self.seconds = len(pcm) / rate
        self.env = envelope(pcm, rate)


def load_wav(path):
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{path.name}: 16-bit only")
        rate, ch = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    if ch == 2:
        pcm = pcm.reshape(-1, 2).mean(axis=1).astype("<i2")
    return pcm, rate


def clip_from_wav_bytes(name, data, text=None, max_s=MAX_REMOTE_S):
    """A voice-server reply -> Clip. Mono or stereo 16-bit WAV, 8-48 kHz, at most max_s seconds."""
    import io
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() not in (1, 2) or not 8000 <= w.getframerate() <= 48000:
            raise ValueError("unsupported WAV")
        if w.getnframes() / w.getframerate() > max_s:
            raise ValueError("too long")
        rate, ch = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    if ch == 2:
        pcm = pcm.reshape(-1, 2).mean(axis=1).astype("<i2")
    return Clip(name, pcm, rate, text=text)


class RemoteVoice:
    """New sentences in Dorm-e's voice from a voice server (laptop today, cloud later). The robot never synthesises.

    Config: /var/lib/dorme-audio/tts.json  {"url": "http://127.0.0.1:59780/v1/speak", "token": "...", "timeout_s": 8}
    (absent = off). Request: POST JSON {"text", "emotion", "profile"} with Authorization: Bearer <token>.
    Reply: audio/wav, mono 16-bit. Replies are cached on disk by (text, emotion, profile) and the cache is capped.
    The text never leaves the robot unless a server is configured, and then only to that server."""

    def __init__(self, conf_path=TTS_CONF, cache_dir=TTS_CACHE, cache_mb=TTS_CACHE_MB):
        self.conf_path, self.cache_dir, self.cache_mb = Path(conf_path), Path(cache_dir), cache_mb
        self.stats = {"requests": 0, "cache_hits": 0, "errors": 0, "last_error": None}
        self.last_timing = None

    def conf(self):
        try:
            c = json.loads(self.conf_path.read_text())
            return c if c.get("url") else None
        except (OSError, ValueError):
            return None

    def key(self, text, emotion, profile):
        import hashlib
        return hashlib.sha256(f"{profile}|{emotion}|{text}".encode()).hexdigest()[:24]

    def fetch(self, text, emotion="neutral", profile="default"):
        """Returns WAV bytes, from the cache or the server. Raises on any failure."""
        k = self.key(text, emotion, profile)
        p = self.cache_dir / f"{k}.wav"
        if p.exists():
            self.stats["cache_hits"] += 1
            os.utime(p)
            return p.read_bytes()
        c = self.conf()
        if not c:
            raise RuntimeError("no voice server configured")
        import urllib.request
        self.stats["requests"] += 1
        req = urllib.request.Request(c["url"], data=json.dumps({"text": text, "emotion": emotion, "profile": profile}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {c.get('token', '')}"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=float(c.get("timeout_s", 8))) as r:
            data = r.read(MAX_REMOTE_BYTES + 1)
        if len(data) > MAX_REMOTE_BYTES:
            raise ValueError("reply too large")
        clip_from_wav_bytes("check", data)            # validates before anything is cached
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, p)
            self._trim_cache()
        except OSError as exc:
            log.warning("voice cache write failed: %s", exc)
        return data

    def converse(self, wav):
        """2026-12-01, conversation. One sentence the owner said AFTER the name (WAV bytes from RAM; owner's rule) ->
        (heard, reply, reply WAV bytes), or None when the server heard no speech. Nothing is cached or written: the
        audio exists only in this request. URL: tts.json "converse_url", else "url" with /v1/converse.
        Raises on any failure (the caller says the "no connection" line)."""
        c = self.conf()
        if not c:
            raise RuntimeError("no voice server configured")
        import urllib.parse
        import urllib.request
        url = c.get("converse_url") or c["url"].rsplit("/v1/", 1)[0] + "/v1/converse"
        self.stats["conversations"] = self.stats.get("conversations", 0) + 1
        req = urllib.request.Request(url, data=wav, method="POST",
                                     headers={"Content-Type": "audio/wav", "Authorization": f"Bearer {c.get('token', '')}"})
        self.last_timing = None
        self.last_look = None
        with urllib.request.urlopen(req, timeout=float(c.get("converse_timeout_s", 30))) as r:
            try:                                      # stage seconds only (stt, brain, voice); never text
                t = json.loads(r.headers.get("X-Timing") or "{}")
                self.last_timing = {k: float(v) for k, v in t.items() if isinstance(v, (int, float))}
            except (ValueError, TypeError, AttributeError):
                self.last_timing = None
            look = r.headers.get("X-Look")              # dorme-ai: "puzzled" when it could not answer or see
            self.last_look = look if look in ("happy", "puzzled") else None
            if r.status == 204:
                return None
            heard = urllib.parse.unquote(r.headers.get("X-Heard", ""))
            reply = urllib.parse.unquote(r.headers.get("X-Reply", ""))
            data = r.read(MAX_REMOTE_BYTES + 1)
        if len(data) > MAX_REMOTE_BYTES:
            raise ValueError("reply too large")
        clip_from_wav_bytes("check", data)
        return heard, reply, data

    def _trim_cache(self):
        files = sorted(self.cache_dir.glob("*.wav"), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while files and total > self.cache_mb * 1e6:
            f = files.pop(0)
            total -= f.stat().st_size
            f.unlink(missing_ok=True)


class SoundBank:
    """sfx/<name>.wav and voice/manifest.json (lines: key -> [{file, text}]). Variants are used in turn."""

    def __init__(self, root=SOUND_DIR):
        self.root = Path(root)
        self.sfx, self.lines, self.turn = {}, {}, {}
        self.voice = None
        self.problems = []

    def load(self):
        self.sfx.clear()
        self.lines.clear()
        self.problems = []
        for p in sorted((self.root / "sfx").glob("*.wav")):
            try:
                self.sfx[p.stem] = Clip(p.stem, *load_wav(p))
            except (OSError, ValueError, EOFError) as exc:
                self.problems.append(f"{p.name}: {exc}")
        man = self.root / "voice" / "manifest.json"
        try:
            data = json.loads(man.read_text())
            self.voice = f'{data.get("voice")} ({data.get("style")})'
            for key, items in data.get("lines", {}).items():
                clips = []
                for it in items:
                    try:
                        clips.append(Clip(key, *load_wav(self.root / "voice" / it["file"]), text=it.get("text")))
                    except (OSError, ValueError, KeyError, EOFError) as exc:
                        self.problems.append(f"{it.get('file')}: {exc}")
                if clips:
                    self.lines[key] = clips
        except (OSError, ValueError) as exc:
            self.problems.append(f"voice manifest: {exc}")
        if self.problems:
            log.warning("sound bank problems: %s", self.problems)
        return self

    def find_text(self, text):
        """An installed line with exactly this text (case and spacing ignored), so no server is needed."""
        norm = " ".join(text.lower().replace("dorm-e", "dormy").split())
        for clips in self.lines.values():
            for c in clips:
                if c.text and " ".join(c.text.lower().split()) == norm:
                    return c
        return None

    def clip(self, name):
        if name in self.sfx:
            return self.sfx[name]
        variants = self.lines.get(name)
        if not variants:
            return None
        i = self.turn.get(name, 0)
        self.turn[name] = i + 1
        return variants[i % len(variants)]

    def bytes_loaded(self):
        return sum(c.pcm.nbytes for c in self.sfx.values()) + sum(c.pcm.nbytes for v in self.lines.values() for c in v)


class Settings:
    def __init__(self, path=SETTINGS_FILE):
        self.path = Path(path)
        self.data = dict(DEFAULT_SETTINGS)
        try:
            saved = json.loads(self.path.read_text())
            for k in DEFAULT_SETTINGS:
                if k in saved and isinstance(saved[k], type(DEFAULT_SETTINGS[k])):
                    self.data[k] = saved[k]
        except (OSError, ValueError):
            pass

    def update(self, **kw):
        for k, v in kw.items():
            if k in ("volume", "max_volume"):
                self.data[k] = max(0, min(100, int(v)))
            elif k in ("muted", "voice_replies"):
                self.data[k] = bool(v)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("could not save audio settings: %s", exc)
        return dict(self.data)

    def gain(self):
        return volume_gain(self.data["volume"], self.data["max_volume"], self.data["muted"])


class AplaySink:
    """One clip through aplay. write() returns False once the device has failed."""

    def __init__(self, device, rate):
        self.proc = subprocess.Popen(["aplay", "-q", "-D", device, "-t", "raw", "-f", "S16_LE", "-r", str(rate),
                                      "-c", "1", "--buffer-time=120000"],
                                     stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    def write(self, data):
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def finish(self, timeout=5.0, interrupt=None):
        """Let aplay drain. Returns (rc, err, interrupted): an interrupt while draining kills it at once."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        t_end = time.monotonic() + timeout
        while self.proc.poll() is None:
            if interrupt is not None and interrupt.wait(0.02):
                self.kill()
                return None, "", True
            if interrupt is None:
                time.sleep(0.02)
            if time.monotonic() > t_end:
                self.kill()
                break
        err = self.proc.stderr.read().decode(errors="replace").strip()[-200:]
        return self.proc.returncode, err, False

    def kill(self):
        try:
            self.proc.kill()
        except OSError:
            pass
        self.proc.wait()


class Player:
    """Queue + playback thread. on_gate(closed: bool), on_speaking(dict) and on_status(dict) are callbacks."""

    def __init__(self, bank, settings, find_card, card_match="USB", sink_factory=None, on_gate=None,
                 on_speaking=None, on_status=None, realtime=True):
        self.bank, self.settings, self.find_card, self.card_match = bank, settings, find_card, card_match
        self.sink_factory = sink_factory or (lambda dev, rate: AplaySink(dev, rate))
        self.on_gate = on_gate or (lambda closed: None)
        self.on_speaking = on_speaking or (lambda info: None)
        self.on_status = on_status or (lambda info: None)
        self.realtime = realtime
        self.q, self.seq = [], itertools.count()
        self.cv = threading.Condition()
        self.current = None            # (prio, seq, item)
        self.interrupt = threading.Event()
        self.gate_closed_until = 0.0   # monotonic; inf while playing
        self.gate_deadline = 0.0
        self.running = True
        self.device_state = "unknown"
        self.stats = {"played": 0, "interrupted": 0, "dropped_expired": 0, "dropped_no_device": 0, "device_errors": 0}
        self.thread = threading.Thread(target=self._run, name="player", daemon=True)

    # ----- public -----
    def start(self):
        self.thread.start()
        return self

    def stop(self):
        with self.cv:
            self.running = False
            self.interrupt.set()
            self.cv.notify_all()
        self.thread.join(3)

    def play(self, name, kind="reply", look=None):
        """Queue a sound or voice line. Returns False if the bank has no such clip."""
        clip = self.bank.clip(name)
        if clip is None:
            log.warning("no sound %r", name)
            return False
        if kind == "reply" and not self.settings.data.get("voice_replies", True) and name not in self.bank.sfx:
            return False
        return self.play_clip(clip, kind, look)

    def play_clip(self, clip, kind="reply", look=None):
        """Queue a Clip that is not in the bank (a sentence rendered by the voice server)."""
        prio = PRIORITY[kind]
        item = {"clip": clip, "kind": kind, "look": look, "queued": time.monotonic(),
                "expires": time.monotonic() + EXPIRES_S[kind]}
        with self.cv:
            # newest reply wins: a queued reply that has not started yet is replaced. Chimes and acks just queue.
            if kind == "reply":
                self.q = [e for e in self.q if e[2]["kind"] != "reply"]
                heapq.heapify(self.q)
            heapq.heappush(self.q, (prio, next(self.seq), item))
            if self.current and prio < self.current[0]:
                self.interrupt.set()
            self.cv.notify_all()
        return True

    def flush(self, interrupt=True):
        with self.cv:
            self.q = []
            if interrupt and self.current:
                self.interrupt.set()
            self.cv.notify_all()

    def gate_closed(self, now=None):
        now = time.monotonic() if now is None else now
        if self.gate_closed_until and now >= self.gate_deadline and self.gate_deadline:
            if now < self.gate_closed_until:
                log.error("mic gate stuck closed; reopening (watchdog)")
            self.gate_closed_until = self.gate_deadline = 0.0
            return False
        return now < self.gate_closed_until

    def status(self):
        return {"device": self.device_state, "queue": len(self.q), "playing": self.current[2]["clip"].name if self.current else None,
                "volume": self.settings.data["volume"], "max_volume": self.settings.data["max_volume"],
                "muted": self.settings.data["muted"], "voice": self.bank.voice, **self.stats}

    # ----- internals -----
    def _set_device(self, state, reason=None):
        if state != self.device_state:
            self.device_state = state
            log.info("audio output: %s%s", state, f" ({reason})" if reason else "")
            self.on_status({"output": state, "reason": reason})

    def _close_gate(self, seconds):
        now = time.monotonic()
        self.gate_closed_until = float("inf")
        self.gate_deadline = now + seconds + GATE_TAIL_S + GATE_MAX_EXTRA_S
        self.on_gate(True)

    def _open_gate_after_tail(self):
        self.gate_closed_until = time.monotonic() + GATE_TAIL_S
        self.on_gate(False)

    def _run(self):
        while True:
            with self.cv:
                while self.running and not self.q:
                    self.cv.wait(0.5)
                if not self.running:
                    return
                prio, seq, item = heapq.heappop(self.q)
                if time.monotonic() > item["expires"]:
                    self.stats["dropped_expired"] += 1
                    log.info("dropped stale %s", item["clip"].name)
                    continue
                self.current = (prio, seq, item)
                self.interrupt.clear()
            try:
                self._play_one(item)
            except Exception:  # noqa: BLE001 - a bad clip must never kill the player
                log.exception("playback failed")
            finally:
                with self.cv:
                    self.current = None

    def _play_one(self, item):
        clip = item["clip"]
        card = self.find_card(self.card_match)
        if not card:
            self.stats["dropped_no_device"] += 1
            self._set_device("no_device", f"no sound card matching '{self.card_match}'")
            return
        device = f"plughw:CARD={card},DEV=0"
        gain = self.settings.gain()
        self._close_gate(clip.seconds)
        start_at = time.time() + 0.10              # the face gets the envelope a moment before the sound starts
        self.on_speaking({"start": start_at, "rate": ENV_RATE, "env": clip.env if clip.text else [],
                          "seconds": round(clip.seconds, 2), "name": clip.name, "look": item["look"],
                          "text": clip.text})
        interrupted, failed = False, False
        try:
            sink = self.sink_factory(device, clip.rate)
        except OSError as exc:
            self.stats["device_errors"] += 1
            self._set_device("error", str(exc))
            self._open_gate_after_tail()
            return
        if self.realtime:
            time.sleep(max(0.0, start_at - time.time()))
        n = max(1, int(PIECE_S * clip.rate))
        pcm = clip.pcm
        t0 = time.monotonic()
        for k, i in enumerate(range(0, len(pcm), n)):
            # Pace the writes: never more than LEAD_S ahead of playback, or the pipe would swallow the whole clip at
            # once and an interruption could not cut it short (found on the robot, 2026-11-30).
            if self.realtime:
                ahead = k * n / clip.rate - (time.monotonic() - t0)
                if ahead > LEAD_S and self.interrupt.wait(ahead - LEAD_S):
                    interrupted = True
                    break
            if self.interrupt.is_set():
                interrupted = True
                break
            piece = pcm[i:i + n]
            if gain != 1.0:
                piece = np.clip(piece.astype(np.float32) * gain, -32768, 32767).astype("<i2")
            if not sink.write(piece.tobytes()):
                failed = True
                break
        if not interrupted:
            rc, err, interrupted = sink.finish(timeout=clip.seconds + 3.0, interrupt=self.interrupt)
        if interrupted:
            sink.kill()
            self.stats["interrupted"] += 1
            self.on_speaking({"stop": True, "name": clip.name})
        else:
            if failed or rc != 0:
                self.stats["device_errors"] += 1
                self._set_device("error", err or f"aplay exit {rc}")
            else:
                self.stats["played"] += 1
                self._set_device("ok")
        self._open_gate_after_tail()
