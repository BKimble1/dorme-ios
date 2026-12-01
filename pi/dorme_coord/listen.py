"""dorme-listen: "Hey Dorm-e" wake phrase + face-expression voice commands (2026-11-30).

Microphone: the Waveshare USB TO AUDIO board (U16, ALSA card found by name). arecord streams 16 kHz mono into a
Vosk recogniser with a closed grammar, so the only text it can ever produce is one of the phrases below or "[unk]".
Nothing is written to disk or sent anywhere: audio lives only in the pipe and the recogniser's memory, and the log
records only which grammar phrase was accepted or rejected.

What a voice can do here (and nothing else):
  * the name: "hey dorm e" (Hey Dorm-e), "dorm e", "hi / hello / okay dorm e", and "e dorm e" (how the recogniser
    often hears a quick "hey Dorm-e")   -> the face shows "listening" for WINDOW_S seconds
  * within that window, or in the same breath ("hey dorm e smile"):
      smile / be happy / hello    -> happy        look confused            -> puzzled
      go to sleep / good night    -> sleepy       wake up                  -> back to the normal face
      small talk (TALK below: how are you, what is your name, thank you, ...) -> a pre-rendered spoken answer
  * after any answer the robot keeps listening WINDOW_S more, so a conversation needs the name only once
  * conversation (2026-12-01, owner's choice): speech the grammar cannot match, said after the name (in the same
    breath, or while the window is open), is sent ONCE as a WAV from RAM to the laptop's voice server
    (/v1/converse: Whisper + local Ollama model + Rocky voice) and the spoken answer is played. Nothing is stored; the
    robot logs only word counts and timings, never what was said. The answer is only ever played as audio: it is never
    turned into a command, except that if the laptop's transcript is exactly one of the phrases above it runs that
    phrase locally instead (a command the small recogniser misheard).
  * "stop" (no wake phrase needed) -> the coordinator's ordinary stop command, source "voice". A false stop is harmless;
    it is the same stop the app's button sends.
No movement phrase exists in the grammar, so no voice path can request motion.

2026-12-01: the owner's real attempts (journal 2026-11-30) were often heard as "e dorm e" / "dorm e" and thrown away
as decoys, and 3 "hey dorm e" fell under the 0.70 confidence bar (accepted ones scored 0.81-0.83 on "hey"). The name
is now found wherever "dorm e" comes first or after one lead word, its confidence is judged on "dorm e" itself, and
the bar is 0.60.

2026-12-01 (later; journal of the owner's real speech + the real recogniser fed test sentences on the Pi):
  * the name's last "e" often scores 0.53-0.54 while "dorm" scores 0.89-1.0 (3 real wakes thrown away): "dorm" must
    reach 0.60 and "e" 0.45. "Hey Dorm-e" is also heard as "hey dorm me": accepted as the name.
  * Vosk joins phrases: "dorm e e confused", "dorm e dorm e dorm [unk]", "go sleep", "to sleep" now mean what was said.
  * "sleep" then "wake up" 4 s later, and "go to sleep" 17 s after "smile", were ignored for want of the name: for
    RECENT_S after any exchange, a bare command or small-talk phrase at high confidence (>= 0.90) works without it.
  * conversation sentences were cut: the closed grammar ends a free sentence 0.6-1.8 s BEFORE it is over ("Hey
    Dorm-e, what is the tallest mountain in the world?" arrived as "hey dorm e what is [unk]"), and a sentence said in
    the open window took 2.8 s after it ended to be finalised. A simple level detector (Vad) now decides where a
    sentence for the laptop ends: CONV_END_SIL_S of quiet after speech. Commands, the name and stop are still decided
    by the recogniser alone. Shorter Vosk endpoint rules were tested and NOT adopted (saved 0.3 s on two of five
    commands, none on "stop", and split "Hey Dorm-e ... smile" at a 0.55 s pause).

Every accepted phrase goes to the coordinator's loopback-only endpoint POST /api/v1/voice.
Run with the venv that has vosk:  PYTHONPATH=/opt/dorme/coord /opt/dorme/venv/bin/python -m dorme_coord.listen
"""
import argparse
import json
import logging
import os
import queue
import socket
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import speech as S

RATE = 16000
CHUNK = 3200                 # 100 ms of S16_LE mono
WINDOW_S = 8.0               # how long the name (or an answer) keeps the robot listening (was 6.0)
MODEL_DEFAULT = "/opt/dorme/models/vosk-model-small-en-us-0.15"
API_DEFAULT = "http://127.0.0.1:8080/api/v1/voice"

MAX_UTTERANCE_S = 20.0       # force an utterance end after this long without a pause (bounds Vosk's memory)
HEARTBEAT_S = 30.0           # status to the coordinator, so it recovers what it knows after its own restart
STARTUP_CHIME_WITHIN_S = 240.0   # chime + "ready" only when the listener starts this soon after boot
CONTROL_SOCK = Path(os.environ.get("DORME_AUDIO_SOCK", "/run/dorme-audio/control.sock"))
SAY_MAX_CHARS = 280
SAY_EMOTIONS = ("neutral", "happy", "curious", "confused", "concerned", "sleepy")
REPLIES = {"happy": "resp_happy", "puzzled": "resp_puzzled", "sleepy": "resp_sleepy", "idle": "resp_wake"}
WAKE = "hey dorm e"         # Hey Dorm-e: Vosk spells the name as two words, as the old dorme_robot grammar did
NAME = ["dorm", "e"]
NAMES = (["dorm", "e"], ["dorm", "me"])   # "hey dorm me": how the recogniser hears a quick "Hey Dorm-e" (Pi test)
WAKE_LEADS = ("hey", "hi", "hello", "okay", "e")   # at most one of these before the name; "e" = a clipped "hey"
WAKE_FORMS = ["hey dorm e", "dorm e", "hi dorm e", "hello dorm e", "okay dorm e"]
# command phrase -> (event, look, seconds)
COMMANDS = {
    "smile": ("expression", "happy", 3.0),
    "be happy": ("expression", "happy", 3.0),
    "hello": ("expression", "happy", 3.0),
    "look confused": ("expression", "puzzled", 3.0),
    "go to sleep": ("expression", "sleepy", 8.0),
    "good night": ("expression", "sleepy", 8.0),
    "wake up": ("expression", "idle", 0.0),
    "sleep": ("expression", "sleepy", 8.0),          # 2026-12-01 owner said these alone (journal)
    "confused": ("expression", "puzzled", 3.0),
}
# small talk: phrase -> (voice line key, face look). Answers are pre-rendered Rocky lines (voice_phrases_rocky.json).
TALK = {
    "how are you": ("talk_how_are_you", "happy"),
    "what is your name": ("talk_name", "happy"),
    "who are you": ("talk_name", "happy"),
    "what can you do": ("talk_can_do", "idle"),
    "thank you": ("talk_thanks", "happy"),
    "good job": ("talk_praise", "happy"),
    "good robot": ("talk_praise", "happy"),
    "can you hear me": ("talk_here", "idle"),
    "are you there": ("talk_here", "idle"),
}
STOP = "stop"
CONVERSE_MIN_S = 0.7         # shorter sounds are not sentences
CONVERSE_MAX_S = 10.0        # the sentence buffer keeps at most this much audio (RAM only, ~320 KB)
CONVERSE_HOLD_S = 45.0       # keep the window open while the laptop answers
NO_BRAIN_EVERY_S = 60.0      # "my brain is not connected" at most this often
# Near-misses in the grammar soak up sounds that would otherwise be forced onto a real phrase.
DECOYS = ["hey", "dorm", "dorm room", "door", "doorman", "storm", "dory", "hey dory", "hey there", "hey story",
          "hey sorry", "story", "sorry", "hey you", "okay",
          "happy", "go", "up", "look", "good", "night"]
MIN_CONF_WAKE = 0.60         # on "dorm"; was 0.70 on all three words (owner's attempts, 2026-12-01)
MIN_CONF_NAME_E = 0.45       # on the name's "e" (owner's real attempts scored 0.53-0.54 on it, 0.89-1.0 on "dorm")
MIN_CONF_CMD = 0.60
MIN_CONF_STOP = 0.60
MIN_CONF_RECENT = 0.90       # a bare command or small talk without the name, shortly after an exchange
RECENT_S = 30.0
ALIASES = {"go sleep": "go to sleep", "to sleep": "go to sleep"}     # how Vosk joined the owner's "go to sleep"
# Sentence end for conversation (Vad): level in 20 ms frames against a tracked noise floor.
VAD_FRAME = 320
VAD_VOICE_DB = 12.0          # a frame this far above the floor is speech
VAD_MIN_VOICE = 120.0        # ...and above this RMS (about -49 dBFS), so digital silence or hiss is never speech
CONV_END_SIL_S = 0.75        # this much quiet after speech ends a sentence for the laptop
# 2026-12-01 live test: a question uploaded 10 s / 6 s of audio, i.e. room sound from BEFORE the name. The audio
# sent now starts NAME_LEAD_CHUNKS before the moment the name was first recognised (recognition lags speech by
# ~0.3-0.6 s and "hey dorm e" lasts ~0.8 s), or VOICE_LEAD_CHUNKS before the first speech in a follow-up.
NAME_LEAD_CHUNKS = 18        # 1.8 s
VOICE_LEAD_CHUNKS = 4        # 0.4 s

log = logging.getLogger("dorme-listen")


def grammar():
    tails = [STOP] + list(COMMANDS) + list(TALK)
    phrases = WAKE_FORMS + [f"{w} {t}" for w in WAKE_FORMS for t in tails] + tails + DECOYS + ["[unk]"]
    return list(dict.fromkeys(phrases))


def find_name(tokens):
    """Index of the name ("dorm e", or "dorm me") if it comes first or right after one lead word, else None."""
    for i in (0, 1):
        if tokens[i:i + 2] in NAMES and (i == 0 or tokens[0] in WAKE_LEADS):
            return i
    return None


def after_name(tokens, words, i):
    """The words after the name at i, without a repeated name or a stray "e" the recogniser joined on
    ("dorm e e confused", "dorm e dorm e smile"). Returns (tokens, word dicts)."""
    j = i + 2
    while True:
        if tokens[j:j + 2] in NAMES:
            j += 2
        elif tokens[j:j + 1] == ["e"]:
            j += 1
        else:
            break
    return tokens[j:], words[j:]


def name_ok(words, i):
    """Confidence of the name at i: judged on "dorm" (MIN_CONF_WAKE) and its "e" (MIN_CONF_NAME_E) separately."""
    if len(words) < i + 2:
        return min((w.get("conf", 0.0) for w in words), default=0.0) >= MIN_CONF_WAKE
    return words[i].get("conf", 0.0) >= MIN_CONF_WAKE and words[i + 1].get("conf", 0.0) >= MIN_CONF_NAME_E


def phrase_event(rest):
    """A command or small-talk phrase -> event dict, or None. Talk answers travel in "reply"; on_final takes it out
    before the event goes to the coordinator."""
    rest = ALIASES.get(rest, rest)
    if rest in COMMANDS:
        ev, look, secs = COMMANDS[rest]
        return {"event": ev, "look": look, "seconds": secs, "phrase": rest}
    if rest in TALK:
        key, look = TALK[rest]
        return {"event": "expression", "look": look, "seconds": 3.0, "phrase": rest, "reply": key}
    return None


def decide(result, window_open, now_window_s=WINDOW_S, recent=False):
    """Pure decision on a Vosk final result. Returns (event dict or None, why). recent: an exchange ended less than
    RECENT_S ago (a bare command or small talk then works without the name at MIN_CONF_RECENT)."""
    text = (result.get("text") or "").strip()
    words = result.get("result") or []
    conf = min((w.get("conf", 0.0) for w in words), default=0.0)
    tokens = text.split()
    i = find_name(tokens)
    if i is not None:
        name_good = name_ok(words, i)
        rest_tokens, rest_words = after_name(tokens, words, i)
        rest_conf = min((w.get("conf", 0.0) for w in rest_words), default=1.0)
        rest = " ".join(rest_tokens)
        if rest == STOP:      # 2026-11-30 live test: "Hey Dorm-e, stop" was taken as the name only
            return ({"event": "stop"}, "wake+stop") if rest_conf >= MIN_CONF_STOP else (None, "stop: low confidence")
        ev = phrase_event(rest)
        if ev is not None:
            if not name_good or rest_conf < MIN_CONF_CMD:
                return None, "wake+command: low confidence"
            ev["phrase"] = text
            return ev, "wake+command"
        # 2026-11-30 owner's recording: "Hey Dorm-e" + a short pause + "smile" arrived as ONE result with the command
        # misheard ("hey dorm e wake"). The name alone still opens the window, so the command can simply be repeated.
        if name_good:
            return {"event": "wake", "seconds": now_window_s}, ("wake" if not rest else "wake, rest not a command")
        return None, "wake: low confidence"
    if not text or "[unk]" in tokens:
        return None, "unknown"
    if text == STOP:
        return ({"event": "stop"}, "stop") if conf >= MIN_CONF_STOP else (None, "stop: low confidence")
    ev = phrase_event(text)
    if ev is not None:
        if not window_open:
            if recent and conf >= MIN_CONF_RECENT:
                return ev, "command (recent exchange)"
            return None, "command without wake phrase"
        if conf < MIN_CONF_CMD:
            return {"event": "rejected"}, "command: low confidence"
        return ev, "command"
    return None, "decoy"


def converse_wanted(why, window_open, text, seconds):
    """Send this utterance to the conversation server? Only speech said after the name: the name plus words the grammar
    does not know, in one breath, or unmatched speech while the listening window is open."""
    if seconds < CONVERSE_MIN_S or not (text or "").strip():
        return False
    if why == "wake, rest not a command":
        return True
    return window_open and why in ("unknown", "decoy")


def local_phrase(heard):
    """The laptop's transcript -> a phrase this listener knows ("stop", a command or small talk), or None."""
    import re
    t = re.sub(r"[^a-z' ]", " ", (heard or "").lower())
    t = re.sub(r"\b(dorm ?e|dorm-e|dormie|dormy|dorme|dorm)\b", " ", t)
    words = t.split()
    while words and words[0] in WAKE_LEADS:
        words = words[1:]
    phrase = ALIASES.get(" ".join(words), " ".join(words))
    if phrase == STOP or phrase in COMMANDS or phrase in TALK:
        return phrase
    return None


class Vad:
    """Where speech is, by level only: RMS of 20 ms frames against a noise floor that falls quickly and rises slowly
    (about 0.65 dB/s), so steady fan noise becomes the floor and speech stands above it. Used only to find where a
    sentence for the laptop ends; it never decides a command. Keeps numbers only, never audio."""

    def __init__(self, voice_db=VAD_VOICE_DB, min_voice=VAD_MIN_VOICE):
        self.ratio = 10 ** (voice_db / 20)
        self.min_voice = min_voice
        self.floor = None
        self.t = 0.0                 # stream time (s) at the end of the last frame fed
        self.last_voice = -1e9       # stream time of the end of the last speech frame
        self.peak = 0.0              # loudest frame RMS since reset_peak()

    def feed(self, pcm):
        """Feed S16_LE mono at RATE. Returns True if any frame in it was speech."""
        import array
        a = array.array("h")
        a.frombytes(pcm[: len(pcm) // 2 * 2])
        if sys.byteorder == "big":
            a.byteswap()
        voiced = False
        for s in range(0, len(a), VAD_FRAME):
            fr = a[s:s + VAD_FRAME]
            if not fr:
                break
            rms = (sum(v * v for v in fr) / len(fr)) ** 0.5
            self.t += len(fr) / RATE
            if self.floor is None:
                self.floor = max(rms, 1.0)
            elif rms < self.floor:
                self.floor = max(0.9 * self.floor + 0.1 * rms, 1.0)
            else:
                self.floor *= 1.0015
            if rms > max(self.floor * self.ratio, self.min_voice):
                voiced = True
                self.last_voice = self.t
                self.peak = max(self.peak, rms)
        return voiced

    def quiet_for(self):
        """Seconds since the last speech frame (stream time)."""
        return self.t - self.last_voice

    def reset_peak(self):
        self.peak = 0.0

    @staticmethod
    def db(x):
        import math
        return 20 * math.log10(max(x, 1e-3) / 32768)


AI_SESSION_URL = os.environ.get("DORME_AI_SESSION", "http://127.0.0.1:59790/v1/session")


def ai_session_ping():
    """2026-12-01 (cloud AI): the name was heard -> tell dorme-ai a session is starting, so the camera is warm
    when the question arrives. Fire-and-forget; nothing is sent anywhere but this loopback service, and it does
    nothing if dorme-ai is not installed."""
    def go():
        try:
            req = urllib.request.Request(AI_SESSION_URL, data=b'{"event": "wake"}', method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=0.8).close()
        except (urllib.error.URLError, OSError, ValueError):
            pass
    threading.Thread(target=go, name="ai-session", daemon=True).start()


def pcm16_to_wav(pcm, rate=RATE):
    import io
    import wave
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return b.getvalue()


def find_card(match="USB"):
    try:
        lines = Path("/proc/asound/cards").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if "[" in line and "]" in line and match.lower() in line.lower():
            cid = line.split("[", 1)[1].split("]", 1)[0].strip()
            if not cid.lower().startswith(("vc4hdmi", "headphones")):
                return cid
    return None


class Poster:
    """Sends events to the coordinator from a worker thread so the audio loop never blocks on HTTP."""

    """2026-11-30 (speech): one worker thread and a bounded queue, so events reach the coordinator in order
    (face look, then speech envelope) and a slow coordinator can never pile up threads."""

    def __init__(self, url, maxlen=64):
        self.url = url
        self.q = queue.Queue(maxlen)
        threading.Thread(target=self._worker, name="poster", daemon=True).start()

    def send(self, obj):
        try:
            self.q.put_nowait(obj)
        except queue.Full:
            log.warning("coordinator queue full; dropped %s", obj.get("event"))

    def _worker(self):
        while True:
            obj = self.q.get()
            req = urllib.request.Request(self.url, data=json.dumps(obj).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    r.read()
            except (urllib.error.URLError, OSError) as exc:
                log.warning("coordinator did not take %s: %s", obj.get("event"), exc)


class Listener:
    def __init__(self, model_path, api_url, card_match):
        self.model_path = model_path
        self.poster = Poster(api_url)
        self.card_match = card_match
        self.window_until = 0.0
        self.running = True
        self.proc = None
        self.stats = {"accepted": 0, "rejected": 0, "unknown": 0}
        self.partial_woke = False
        # 2026-12-01 conversation: the current sentence's audio (RAM only) and the conversation state
        import collections
        self.utt = collections.deque(maxlen=int(CONVERSE_MAX_S * RATE * 2 / CHUNK))
        self.conv_busy = False
        self.conv_epoch = 0          # bumped by every stop, so a late answer is dropped
        self.last_no_brain = -1e9
        # 2026-12-01 (later): sentence end by level for conversation; bare commands right after an exchange
        self.vad = Vad()
        self.capture = None          # bytearray: the sentence for the laptop while it is still being said (RAM only)
        self.capture_started = 0.0
        self.utt_voiced = False      # speech (by level) since the last final result
        self.utt_total = 0           # chunks appended since start (numbers the chunks in self.utt)
        self.name_chunk = None       # chunk number when the name was first recognised in this utterance
        self.voice_chunk = None      # chunk number of the first speech (by level) in this utterance
        self.recent_until = 0.0
        self.last_final = time.monotonic()
        # 2026-11-30 (speech): pre-rendered replies and chimes, played in this process so the mic gate is local.
        self.bank = S.SoundBank().load()
        self.settings = S.Settings()
        self.remote = S.RemoteVoice()
        self.player = S.Player(self.bank, self.settings, find_card, card_match,
                               on_speaking=lambda info: self.poster.send({"event": "speaking", **info}),
                               on_status=lambda st: self.poster.send({"event": "audio_status", **st}))
        log.info("sounds: %d effects, %d voice lines (%s), %.1f MB; settings %s",
                 len(self.bank.sfx), sum(len(v) for v in self.bank.lines.values()), self.bank.voice,
                 self.bank.bytes_loaded() / 1e6, self.settings.data)

    def status(self, value, reason=None):
        self.poster.send({"event": "status", "value": value, "reason": reason})

    def say(self, key, kind="reply", look=None, fallback=None):
        if not self.player.play(key, kind, look) and fallback:
            self.player.play(fallback, kind, look)

    def stop(self, *_):
        # Shutdown chime only when the whole system is going down, not on a service restart.
        try:
            sysstate = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True,
                                      timeout=2).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            sysstate = ""
        if sysstate == "stopping" and self.player.thread.is_alive():
            self.player.flush()
            self.say("chime_shutdown", "safety")
            self.say("shutdown", "safety")
            t_end = time.monotonic() + 4.0
            while time.monotonic() < t_end and (self.player.q or self.player.current):
                time.sleep(0.05)
        self.running = False
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def run(self):
        self.player.start()
        try:
            boot_s = float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError):
            boot_s = 1e9
        if boot_s < STARTUP_CHIME_WITHIN_S:
            self.say("chime_startup", "ambient")
            self.say("ready", "ambient")
        threading.Thread(target=self.control_server, name="control", daemon=True).start()
        from vosk import KaldiRecognizer, Model, SetLogLevel
        SetLogLevel(-1)
        t0 = time.monotonic()
        try:
            model = Model(self.model_path)
        except Exception as exc:  # noqa: BLE001 - report, never crash-loop
            log.error("Speech model unavailable: %s", exc)
            self.status("failed", f"Speech model unavailable: {exc}")
            while self.running:
                time.sleep(5)
            return
        missing = sorted({w for p in grammar() if p != "[unk]" for w in p.split() if model.vosk_model_find_word(w) < 0})
        if missing:
            log.error("Grammar words not in the model: %s", missing)
        log.info("Model loaded in %.1f s; grammar has %d phrases", time.monotonic() - t0, len(grammar()))
        backoff = 1.0
        cpu_mark, wall_mark = time.process_time(), time.monotonic()
        while self.running:
            card = find_card(self.card_match)
            if not card:
                self.status("no_microphone", f"No sound card matching '{self.card_match}'.")
                time.sleep(5)
                continue
            dev = f"plughw:CARD={card},DEV=0"
            self.proc = subprocess.Popen(["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            rec = KaldiRecognizer(model, RATE, json.dumps(grammar()))
            rec.SetWords(True)
            log.info("Listening on %s", dev)
            self.status("listening", None)
            started = time.monotonic()
            gated = False
            beat = 0.0
            self.last_final = time.monotonic()
            while self.running:
                buf = self.proc.stdout.read(CHUNK)
                if not buf:
                    break
                now = time.monotonic()
                if now - beat >= HEARTBEAT_S:
                    beat = now
                    self.poster.send({"event": "status", "value": "listening", "reason": None})
                    self.poster.send({"event": "audio_status", **self.player.status()})
                # Mic gate: while the robot plays a sound (and GATE_TAIL_S after), audio is thrown away and the
                # recogniser starts clean afterwards, so it can never hear itself.
                if self.player.gate_closed(now):
                    if not gated:
                        self.stats["gated"] = self.stats.get("gated", 0) + 1
                        if self.capture is not None:      # never expected (nothing plays while a sentence is said)
                            self.finish_capture("gate")
                    gated = True
                    continue
                if gated:
                    gated = False
                    self.utt.clear()
                    # 2026-11-30 stress test: Reset() alone leaked about 150 KB per playback (Vosk keeps the decoding
                    # state); FinalResult() releases it. The audio heard just before the gate is dropped, as before.
                    rec.FinalResult()
                    rec.Reset()
                    self.last_final = now
                    self.partial_woke = False
                    self.utt_voiced = False
                    self.name_chunk = self.voice_chunk = None
                    if self.window_until:
                        self.window_until = max(self.window_until, now + WINDOW_S)
                self.step(rec, buf, now)
                if self.window_until and time.monotonic() > self.window_until:
                    self.window_until = 0.0
                    self.poster.send({"event": "window_closed"})
                if time.monotonic() - wall_mark >= 300:
                    cpu = time.process_time() - cpu_mark
                    log.info("5 min: %.1f %% of one core; mic floor %.0f dBFS; %s; audio %s",
                             100 * cpu / (time.monotonic() - wall_mark), Vad.db(self.vad.floor or 0), self.stats,
                             self.player.status())
                    cpu_mark, wall_mark = time.process_time(), time.monotonic()
            err = self.proc.stderr.read().decode(errors="replace").strip()[-200:] if self.proc.poll() is not None else ""
            if self.proc.poll() is None:
                self.proc.terminate()
            if not self.running:
                break
            backoff = 1.0 if time.monotonic() - started > 30 else min(backoff * 2, 30.0)
            log.warning("Microphone stream ended (%s); retrying in %.0f s", err or "no message", backoff)
            self.status("no_microphone", f"Microphone stream ended: {err or 'unplugged?'}")
            time.sleep(backoff)
        self.status("off", "Voice listener stopped.")
        self.player.stop()

    def step(self, rec, buf, now):
        """One 100 ms chunk of (ungated) microphone audio: level detector, the sentence being captured for the
        laptop, then the recogniser."""
        self.utt.append(buf)
        self.utt_total += 1
        if self.vad.feed(buf):
            self.utt_voiced = True
            if self.voice_chunk is None:
                self.voice_chunk = self.utt_total
        if self.capture is not None:
            if len(self.capture) < CONVERSE_MAX_S * RATE * 2:
                self.capture += buf
            self.check_capture()
        if rec.AcceptWaveform(buf):
            self.on_final(json.loads(rec.Result()), self.utt_audio())
        elif now - self.last_final > MAX_UTTERANCE_S:
            # Constant noise with no pause never ends an utterance, and Vosk's memory grows meanwhile.
            self.on_final(json.loads(rec.FinalResult()), self.utt_audio())
        else:
            partial = json.loads(rec.PartialResult()).get("partial", "")
            self.on_partial(partial)
            # Early end (2026-12-01): a free sentence in the listening window took 2.8 s after it ended to be
            # finalised by the closed grammar. After CONV_END_SIL_S of quiet following speech, finish it now.
            if (partial and self.utt_voiced and self.capture is None and not self.conv_busy
                    and (self.partial_woke or time.monotonic() < self.window_until)
                    and self.vad.quiet_for() >= CONV_END_SIL_S):
                self.stats["early_end"] = self.stats.get("early_end", 0) + 1
                self.on_final(json.loads(rec.FinalResult()), self.utt_audio())
            else:
                return
        self.utt.clear()
        self.partial_woke = False
        self.utt_voiced = False
        self.name_chunk = self.voice_chunk = None
        self.last_final = now
        if self.capture is None:
            self.vad.reset_peak()

    def utt_audio(self):
        """This utterance's audio, starting just before the name (or just before the first speech of a follow-up),
        so nothing said before "Hey Dorm-e" is ever sent."""
        chunks = list(self.utt)
        first = self.utt_total - len(chunks) + 1                 # chunk number of chunks[0]
        if self.name_chunk is not None:
            start = self.name_chunk - NAME_LEAD_CHUNKS
        elif self.voice_chunk is not None:
            start = self.voice_chunk - VOICE_LEAD_CHUNKS
        else:
            start = first
        return b"".join(chunks[max(0, start - first):])

    def begin_capture(self, audio, ev):
        """A sentence for the laptop has begun (the recogniser's result was the name plus unknown words, or unknown
        words in the open window). Keep collecting until the speaker is quiet for CONV_END_SIL_S, because the closed
        grammar often ends a free sentence before it is over."""
        self.stats["conversations"] = self.stats.get("conversations", 0) + 1
        if ev is not None and ev["event"] == "wake":
            self.poster.send(ev)                     # face: listening, then thinking
        self.capture = bytearray(audio)
        self.capture_started = time.monotonic()
        self.window_until = max(self.window_until, time.monotonic() + WINDOW_S)
        self.check_capture()

    def check_capture(self):
        if self.capture is None:
            return
        if self.vad.quiet_for() >= CONV_END_SIL_S:
            self.finish_capture("quiet")
        elif len(self.capture) >= CONVERSE_MAX_S * RATE * 2:
            self.finish_capture("max length")

    def finish_capture(self, why):
        pcm, self.capture = bytes(self.capture), None
        held = time.monotonic() - self.capture_started
        self.start_conversation(pcm, end_s=min(self.vad.quiet_for(), 5.0), held_s=held, why=why)

    def control(self, req):
        """Local control (audioctl, tests): status, volume, mute, replies on/off, play, flush. No motion here."""
        cmd = req.get("cmd")
        if cmd == "status":
            return {"ok": True, "audio": self.player.status(), "listener": dict(self.stats),
                    "voice_server": {"configured": bool(self.remote.conf()), **self.remote.stats},
                    "gate_closed": self.player.gate_closed(), "sounds": sorted(self.bank.sfx) + sorted(self.bank.lines),
                    "problems": self.bank.problems}
        if cmd == "set":
            kw = {k: req[k] for k in ("volume", "max_volume", "muted", "voice_replies") if k in req}
            return {"ok": True, "settings": self.settings.update(**kw)}
        if cmd == "play":
            kind = req.get("kind", "reply")
            if kind not in S.PRIORITY:
                return {"ok": False, "error": "kind"}
            return {"ok": self.player.play(str(req.get("name")), kind, req.get("look"))}
        if cmd == "flush":
            self.player.flush()
            return {"ok": True}
        if cmd == "say":
            return self.say_text(str(req.get("text", "")), str(req.get("emotion", "neutral")), req.get("look"),
                                 req.get("kind", "reply"), bool(req.get("wait", False)))
        return {"ok": False, "error": "unknown command"}

    def say_text(self, text, emotion="neutral", look=None, kind="reply", wait=False):
        """Any sentence in Dorm-e's voice: an installed line if the text matches one, else the voice server (if
        configured), else nothing. Speech only: no motion path exists here. 2026-11-30, for a future conversational AI."""
        text = " ".join(text.split())[:SAY_MAX_CHARS]
        if not text or kind not in S.PRIORITY or emotion not in SAY_EMOTIONS:
            return {"ok": False, "error": "bad text, kind or emotion"}
        look = look if look in REPLIES else None
        clip = self.bank.find_text(text)
        if clip is not None:
            return {"ok": self.player.play_clip(clip, kind, look), "source": "installed"}

        def fetch():
            try:
                data = self.remote.fetch(text, emotion, self.bank.voice or "default")
                c = S.clip_from_wav_bytes("say", data, text=text)
                self.player.play_clip(c, kind, look)
                return {"ok": True, "source": "voice_server", "seconds": round(c.seconds, 2)}
            except Exception as exc:  # noqa: BLE001 - never let a network problem reach the audio loop
                self.remote.stats["errors"] += 1
                self.remote.stats["last_error"] = str(exc)[:120]
                log.warning("say: %s", exc)
                return {"ok": False, "error": str(exc)[:120]}
        if wait:
            return fetch()
        threading.Thread(target=fetch, name="say", daemon=True).start()
        return {"ok": True, "source": "voice_server", "queued": True}

    def control_server(self):
        try:
            CONTROL_SOCK.unlink(missing_ok=True)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(CONTROL_SOCK))
            os.chmod(CONTROL_SOCK, 0o660)
            srv.listen(4)
        except OSError as exc:
            log.warning("no control socket (%s): %s", CONTROL_SOCK, exc)
            return
        while self.running:
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            with conn:
                try:
                    conn.settimeout(2)
                    data = b""
                    while not data.endswith(b"\n") and len(data) < 4096:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    reply = self.control(json.loads(data.decode() or "{}"))
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    reply = {"ok": False, "error": str(exc)}
                try:
                    conn.sendall((json.dumps(reply) + "\n").encode())
                except OSError:
                    pass

    def start_conversation(self, pcm, end_s=0.0, held_s=0.0, why=""):
        """Send one sentence to the laptop and play the answer. Runs in its own thread; the audio loop never waits.
        end_s: how long ago (s) the sentence ended, by level; held_s: how long the capture waited for the end.
        Logs timings and levels only, never words."""
        self.conv_busy = True
        epoch = self.conv_epoch
        self.window_until = time.monotonic() + CONVERSE_HOLD_S
        # 2026-12-01: the new "thinking" face (falls back to puzzled on a coordinator without it)
        self.poster.send({"event": "expression", "look": "thinking", "seconds": 8.0, "phrase": "thinking"})
        self.say("talk_thinking", "ack", None, fallback="ack_wake")
        wav = pcm16_to_wav(pcm)
        levels = f"peak {Vad.db(self.vad.peak):.0f} / floor {Vad.db(self.vad.floor or 0):.0f} dBFS"
        sent_s = len(pcm) / (2 * RATE)

        def work():
            t0 = time.monotonic()
            try:
                res = self.remote.converse(wav)
                t_back = time.monotonic()
                tm = getattr(self.remote, "last_timing", None) or {}
                server = sum(v for v in tm.values() if isinstance(v, (int, float)))
                stages = (f"stt {tm.get('stt', '?')}, brain {tm.get('brain', '?')}, voice {tm.get('voice', '?')}, "
                          f"network+robot {t_back - t0 - server:.2f}") if tm else "no server timing"
                if epoch != self.conv_epoch:
                    log.info("conversation: answer dropped (stop)")
                    return
                if res is None:
                    log.info("conversation: no speech heard (%.1f s)", time.monotonic() - t0)
                    self.window_until = time.monotonic() + WINDOW_S
                    return
                heard, reply, data = res
                phrase = local_phrase(heard)
                if phrase == STOP:
                    log.info("conversation: transcript is 'stop'")
                    self.act({"event": "stop"}, "stop (transcript)")
                    return
                if phrase:
                    log.info("conversation: transcript is the phrase %r; done locally", phrase)
                    self.act(phrase_event(phrase), f"{phrase} (transcript)")
                    return
                clip = S.clip_from_wav_bytes("conversation", data, text=reply or "reply")
                self.player.play_clip(clip, "reply", getattr(self.remote, "last_look", None) or "happy")
                t_play = time.monotonic()
                self.window_until = time.monotonic() + WINDOW_S      # extended again when the mic gate reopens
                self.recent_until = t_play + clip.seconds + RECENT_S
                log.info("conversation: %d words heard (%.1f s sent, %s), %d-word answer (%.1f s); sentence end -> "
                         "sent %.2f s (%s, waited %.2f s), round trip %.2f s (%s), sentence end -> answer %.2f s",
                         len(heard.split()), sent_s, levels, len(reply.split()), clip.seconds, end_s, why or "-",
                         held_s, t_back - t0, stages, end_s + t_play - t0)
            except Exception as exc:  # noqa: BLE001 - the laptop being off must never reach the audio loop
                self.remote.stats["errors"] += 1
                self.remote.stats["last_error"] = str(exc)[:120]
                log.warning("conversation failed after %.1f s: %s", time.monotonic() - t0, str(exc)[:120])
                if epoch == self.conv_epoch and time.monotonic() - self.last_no_brain > NO_BRAIN_EVERY_S:
                    self.last_no_brain = time.monotonic()
                    self.say("talk_no_brain", "reply", "puzzled", fallback="blip_unsure")
                self.window_until = time.monotonic() + WINDOW_S
            finally:
                self.conv_busy = False
        threading.Thread(target=work, name="converse", daemon=True).start()

    def on_partial(self, text):
        """Show "listening" as soon as the name is heard, before the utterance ends (no confidence exists yet, so the
        final result still decides any command). A false start costs only a few seconds of the listening face."""
        if not self.partial_woke and find_name(text.split()) is not None:
            self.partial_woke = True
            self.name_chunk = getattr(self, "utt_total", 0)
            self.window_until = time.monotonic() + WINDOW_S
            log.info("heard the name (partial)")
            self.poster.send({"event": "wake", "seconds": WINDOW_S})
            ai_session_ping()

    def on_final(self, result, audio=b""):
        window_open = time.monotonic() < self.window_until
        ev, why = decide(result, window_open, recent=time.monotonic() < self.recent_until)
        text = (result.get("text") or "").strip()
        if self.capture is not None:
            # mid-sentence: the recogniser's pieces are part of the sentence being captured; only stop counts
            if ev is not None and ev["event"] == "stop":
                self.capture = None
                self.act(ev, text, None, why + " (during a sentence)")
            return
        if (not self.conv_busy and converse_wanted(why, window_open, text, len(audio) / (2 * RATE))
                and self.remote.conf()):
            self.begin_capture(audio, ev)
            return
        if ev is None:
            self.stats["unknown" if why in ("unknown", "decoy") else "rejected"] += 1
            if why not in ("unknown",):
                log.info("ignored %r conf=%s (%s)", text, [round(w.get("conf", 0.0), 2) for w in result.get("result") or []], why)
            return
        conf = [round(w.get("conf", 0.0), 2) for w in result.get("result") or []]
        self.act(ev, text, conf, why)

    def act(self, ev, text, conf=None, why=""):
        """Carry out an accepted event (from the recogniser, or a phrase found in the laptop's transcript)."""
        reply = ev.pop("reply", None)
        if ev["event"] == "rejected":
            self.stats["rejected"] += 1
            log.info("rejected %r conf=%s (%s)", text, conf, why)
            self.poster.send(ev)
            self.say("resp_not_understood", "reply", "puzzled", fallback="blip_unsure")
            return
        self.stats["accepted"] += 1
        log.info("accepted %r conf=%s -> %s%s", text, conf, ev, f" ({why})" if why == "command (recent exchange)" else "")
        if ev["event"] in ("wake", "expression"):
            self.recent_until = time.monotonic() + RECENT_S
        if ev["event"] == "wake":
            self.window_until = time.monotonic() + WINDOW_S
            ai_session_ping()
        elif ev["event"] == "expression":
            # conversation: keep listening after the answer (extended again when the mic gate reopens), except after
            # "go to sleep" / "good night"
            self.window_until = 0.0 if ev["look"] == "sleepy" else time.monotonic() + WINDOW_S
        self.poster.send(ev)       # stop and face look first; the sound follows
        if ev["event"] == "stop":
            self.conv_epoch += 1                         # a conversation answer still on its way is dropped
            self.player.flush()
            # 2026-11-30: a clear tone first, then the voice line. The tone carries the meaning even where the
            # character voice blurs a word (recogniser check: "Okay. Stopping." scored 1/2).
            self.say("blip_stop", "safety")
            self.say("resp_stop", "safety")
        elif ev["event"] == "wake":
            self.say("ack_wake", "ack")
        elif ev["event"] == "expression":
            if reply:
                self.say(reply, "reply", ev["look"], fallback="resp_happy")
            else:
                self.say(REPLIES[ev["look"]], "reply", ev["look"])


def main():
    ap = argparse.ArgumentParser(description="DORM-E Hey Dorm-e listener (face expressions and stop only)")
    ap.add_argument("--model", default=os.environ.get("DORME_VOICE_MODEL", MODEL_DEFAULT))
    ap.add_argument("--api", default=os.environ.get("DORME_VOICE_API", API_DEFAULT))
    ap.add_argument("--card", default=os.environ.get("DORME_AUDIO_CARD", "USB"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s", stream=sys.stdout)
    listener = Listener(args.model, args.api, args.card)
    signal.signal(signal.SIGTERM, listener.stop)
    signal.signal(signal.SIGINT, listener.stop)
    listener.run()


if __name__ == "__main__":
    main()
