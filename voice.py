#!/usr/bin/env python3
"""Always-on voice listener: wake word ("hello Titan") -> record -> whisper.cpp -> Titan server.

Runs in .venv (openwakeword + onnxruntime + numpy). The mic is read through the echo-cancelled
native helper (native/titan-mic, built by scripts/setup.sh) or, failing that, ffmpeg (avfoundation).
macOS asks for microphone permission for the host process once. Settings: .env.example (Voice section).
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np
from openwakeword.model import Model

from titan import config

SERVER = f"http://127.0.0.1:{config.PORT}"
WHISPER = os.environ.get("WHISPER_CLI") or shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli"
WHISPER_MODEL = str(config.path_env("WHISPER_MODEL", "models/ggml-small.en.bin"))
FFMPEG = os.environ.get("FFMPEG") or shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
LOG_DIR = config.LOG_DIR
THRESH = float(os.environ.get("TITAN_WAKE_THRESHOLD", "0.5"))
RATE, FRAME = 16000, 1280  # 80 ms
HERE = Path(__file__).parent
MIC_BIN = HERE / "native" / "titan-mic"  # echo-cancelled mic (macOS voice processing); lets you interrupt Titan
USE_VPIO = MIC_BIN.exists() and os.environ.get("TITAN_MIC", "vpio") != "ffmpeg"
MIN_THR = 150.0 if USE_VPIO else 450.0  # echo-cancelled signal is quieter than the raw mic
# Talking over Titan. Titan's own voice leaks into the built-in mic (worse at high speaker volume), and the old
# trigger (rms 300 after a 0.8 s calibration) mistook that echo for the user and cut Titan off right after "hello".
# So: ignore the mic for a grace period, require a much louder and longer burst, and let all three be tuned by env.
# Nov 28: 2.5 s / 2500 / 8 frames was so strict that ordinary talking over Titan never fired; loosened (echo-cancelled
# speech from the user peaks ~1000-7500). Short "stop" / "wait" are caught separately by StopWatch (transcribed).
BARGE_GRACE = float(os.environ.get("TITAN_BARGE_GRACE_S", "1.2"))  # seconds after Titan starts talking
BARGE_FLOOR = float(os.environ.get("TITAN_BARGE_FLOOR", "1800"))  # min rms that can count as interrupting
BARGE_FRAMES = int(os.environ.get("TITAN_BARGE_FRAMES", "6"))  # consecutive loud 80 ms frames (~0.5 s)
VPIO_RETRY_S = float(os.environ.get("TITAN_VPIO_RETRY_S", "60"))  # on the plain mic: retry the echo-cancelled one
BARGE_IN = os.environ.get("TITAN_BARGE_IN", "1") != "0"  # 0 = never interrupt by voice

frames: "queue.Queue[np.ndarray]" = queue.Queue()


def post(path, obj):
    req = urllib.request.Request(SERVER + path, json.dumps(obj).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


_level = {"v": 0.0}
_srv = {"mode": "idle", "at": 0.0}


def level_sender():
    """Push the latest mic level to the dashboard ~12x/s (never blocks audio)."""
    last = -1.0
    while True:
        time.sleep(0.08)
        v = 0.0 if (STANDBY["on"] or _srv.get("muted")) else round(_level["v"], 3)
        # Refresh Titan's mode on EVERY tick. This used to sit below the "level unchanged" shortcut, so once standby set the
        # level to 0 the mode was never refreshed again; if it was last read as "speaking" (a race when "stop" is heard) the
        # main loop thought Titan was still talking, ignored all audio, and "engage" / "hello Titan" could never wake it.
        if time.time() - _srv["at"] > 0.4:  # is Titan talking? (mute wake detection then)
            try:
                _m = json.load(urllib.request.urlopen(SERVER + "/api/mode", timeout=1))
                _srv["mode"], _srv["followup"], _srv["muted"] = (
                    _m["mode"],
                    bool(_m.get("followup")),
                    bool(_m.get("muted")),
                )
            except Exception:
                pass
            _srv["at"] = time.time()
        if v == last == 0.0:
            continue
        last = v
        try:
            req = urllib.request.Request(
                SERVER + "/api/level", json.dumps({"v": v}).encode(), {"Content-Type": "application/json"}
            )
            urllib.request.urlopen(req, timeout=1).read()
        except Exception:
            pass


def _kill_stale_mics():
    """A previous listener's mic process (left behind by a watchdog restart) can hold the input, so the new echo-cancelled
    mic gets nothing. single_instance() guarantees no other live listener owns these."""
    for pat in (str(MIC_BIN), f"{FFMPEG} -loglevel error -f avfoundation -i :default"):
        subprocess.run(["/usr/bin/pkill", "-f", pat], capture_output=True)


def _retry_vpio_later(proc):
    """On the plain mic (no echo cancellation, so no talking over Titan): every VPIO_RETRY_S, while Titan is idle and no
    conversation is on, end the ffmpeg stream so reader() tries the echo-cancelled mic again. It used to stay on ffmpeg for
    the life of the process after a single hiccup, which silently disabled interrupting for days."""
    global USE_VPIO
    while proc.poll() is None:
        time.sleep(VPIO_RETRY_S)
        if proc.poll() is not None:
            return
        if _srv.get("mode") == "idle" and PROGRESS.get("conv_until", 0) < time.time():
            print("retrying the echo-cancelled mic", flush=True)
            USE_VPIO = True
            proc.kill()
            return


def reader():
    global USE_VPIO, MIN_THR
    vpio_fails = 0
    _kill_stale_mics()
    while True:
        if USE_VPIO:
            MIN_THR = 150.0
            p = subprocess.Popen([str(MIC_BIN)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            stats = {"n": 0, "peak": 0.0}

            def watchdog(proc=p, st=stats):
                time.sleep(8)
                if st["n"] == 0 or st["peak"] == 0.0:  # no data / digital silence = no mic permission
                    print("echo-cancelled mic gave nothing; falling back to ffmpeg", flush=True)
                    proc.kill()

            threading.Thread(target=watchdog, daemon=True).start()
            print("mic: echo-cancelled (voice processing)", flush=True)
        else:
            MIN_THR = 450.0
            p = subprocess.Popen(
                [
                    FFMPEG,
                    "-loglevel",
                    "error",
                    "-f",
                    "avfoundation",
                    "-i",
                    ":default",
                    "-ac",
                    "1",
                    "-ar",
                    str(RATE),
                    "-f",
                    "s16le",
                    "-",
                ],
                stdout=subprocess.PIPE,
            )
            stats = None
            print("mic: ffmpeg (no echo cancellation; only a spoken stop/wait interrupts)", flush=True)
            if MIC_BIN.exists() and os.environ.get("TITAN_MIC", "vpio") != "ffmpeg":
                threading.Thread(target=_retry_vpio_later, args=(p,), daemon=True).start()
        while True:
            buf = p.stdout.read(FRAME * 2)
            if len(buf) < FRAME * 2:
                break
            fr = np.frombuffer(buf, dtype=np.int16)
            r = float(np.sqrt(np.mean(fr.astype(np.float32) ** 2)))
            if stats is not None:
                stats["n"] += 1
                stats["peak"] = max(stats["peak"], r)
            _level["v"] = min(1.0, r / (5000.0 if USE_VPIO else 9000.0))
            frames.put(fr)
        if stats is not None and (stats["n"] == 0 or stats["peak"] == 0.0):
            vpio_fails += 1
            if vpio_fails >= 3:  # three tries in a row: use the plain mic for now (retried later when idle)
                USE_VPIO, MIN_THR, vpio_fails = False, 450.0, 0
            else:
                _kill_stale_mics()
        elif stats is not None:
            vpio_fails = 0
        print("mic stream ended, restarting in 3s (check microphone permission)", flush=True)
        time.sleep(3)


def drain():
    while not frames.empty():
        frames.get_nowait()


def record_utterance(max_s=20, wait_s=6, seed=None):
    """Energy VAD: wait up to wait_s for speech, stop after 1.2 s of silence.
    seed = frames already captured (speech that started while Titan was talking)."""
    if seed:
        chunks, started, silent = list(seed), True, 0
    else:
        drain()
        chunks, started, silent = [], False, 0
    t0, noise = time.time(), None
    while time.time() - t0 < max_s:
        f = frames.get()
        rms = float(np.sqrt(np.mean(f.astype(np.float32) ** 2)))
        noise = rms if noise is None else min(noise * 1.01, rms) if not started else noise
        loud = rms > max(MIN_THR * 0.8, (noise or 0) * 3)
        if loud:
            started, silent = True, 0
        elif started:
            silent += 1
        if started:
            chunks.append(f)
            if silent > 15:  # ~1.2 s
                break
        elif time.time() - t0 > wait_s:
            return None
    return np.concatenate(chunks) if chunks else None


GREET = ("hello", "hey", "hi", "hallo", "yo", "okay", "ok", "hay", "he", "hell")


def rehear(audio, heard):
    """whisper writes "Titan" as "Dark John", "Tighten and gauge"... Short speech that opens with a greeting or sounds like a command gets a
    second pass biased toward the wake words. The bias alone invents "Titan" out of silence/noise, so it is only trusted on real speech."""
    import re

    words = _norm(heard).split()
    if not words or heard.strip().startswith(("[", "(")) or len(words) > 6:
        return heard
    if not (
        words[0] in GREET or len(words) <= 3 or re.search(r"engage|gauge|listen|wake|resume|back", " ".join(words))
    ):
        return heard
    try:
        h = transcribe(audio, hint=True)
    except Exception:
        return heard
    if not h or h.startswith(("[", "(")) or h.lower().count(WAKE_WORD) > 2:
        return heard  # silence/noise hallucination ("Titan. Titan. Titan.")
    return h


def transcribe(pcm, hint=False):
    peak = float(np.max(np.abs(pcm))) if len(pcm) else 0.0
    if 0 < peak < 12000:  # quiet (echo-cancelled) mic: bring speech up to a level whisper likes
        pcm = np.clip(pcm.astype(np.float32) * min(20.0, 16000.0 / peak), -32768, 32767).astype(np.int16)
    with tempfile.TemporaryDirectory() as d:
        wav = os.path.join(d, "u.wav")
        with wave.open(wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm.tobytes())
        out = subprocess.run(
            [WHISPER, "-m", WHISPER_MODEL, "-f", wav, "-nt", "-np"]
            + (
                [
                    "--prompt",
                    f"Hello {WAKE_WORD.title()}. Hey {WAKE_WORD.title()}. {WAKE_WORD.title()} engage. {WAKE_WORD.title()} disengage. {WAKE_WORD.title()} listen.",
                ]
                if hint
                else []
            ),
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout
    return " ".join(out.split()).strip()


MAX_SEG = int(os.environ.get("TITAN_MAX_SEGMENT_FRAMES", "40"))  # 80 ms frames
# Real speech into the mic peaks around 2,500-7,000 rms. Quiet room sounds (251, 431, 781 seen) were being turned into
# "Titan." by the wake-word-biased second pass and waking Titan, so anything quieter than these is not treated as you.
WAKE_MIN_PEAK = float(os.environ.get("TITAN_WAKE_MIN_PEAK", "1800"))  # to wake or engage
CONV_MIN_PEAK = float(os.environ.get("TITAN_CONV_MIN_PEAK", "1200"))  # to be answered once a conversation is open


def clip_peak(pcm):
    n = len(pcm) // FRAME
    return max(
        (float(np.sqrt(np.mean(pcm[i * FRAME : (i + 1) * FRAME].astype(np.float32) ** 2))) for i in range(n)),
        default=0.0,
    )


def _greeted(h):
    words = _norm(h).split()
    return len(words) >= 2 and words[0] in ("hello", "hey", "hi", "hallo", "yo", "okay", "ok") and has_name(h)


WAKE_PROBE = os.environ.get("TITAN_WAKE_PROBE", "1") != "0"  # 0 = turn the noisy-room wake probe off


def wake_probe(audio):
    """Second reading of a short window biased toward the wake words. Returns it only when it is a short, real-looking wake or
    engage phrase, so background speech and the bias inventing "Titan" out of noise are both ignored."""
    # Scan overlapping ~2 s slices (1 s hop): a short phrase is found far more reliably when the window is about its size
    # than when it sits inside several seconds of room noise.
    win, hop = 2 * RATE, RATE
    starts = [0] if len(audio) <= win + hop // 2 else list(range(0, len(audio) - win + 1, hop))
    if len(audio) > win and starts[-1] + win < len(audio):
        starts.append(len(audio) - win)
    for s in starts:
        try:
            h = transcribe(audio[s : s + win], hint=True)
        except Exception:
            continue
        if not h or h.startswith(("[", "(")) or len(h.split()) > 4 or h.lower().count(WAKE_WORD) > 1:
            continue
        words = _norm(h).split()
        greeted = len(words) >= 2 and words[0] in ("hello", "hey", "hi", "hallo", "yo", "okay", "ok") and has_name(h)
        # Only "hello/hey/hi Titan" is accepted from this biased pass. The bias happily invents a bare "Titan" and
        # "Titan engage" out of background speech (3 of 13 noise-only windows in testing), so those are not trusted here.
        if greeted:
            return h
    return ""


END_PATTERNS = [
    r"that'?s? all",
    r"that will be all",
    r"that'?ll be all",
    r"that'?ll be (off|it|enough)( for now)?",
    r"that will be (off|it|enough)( for now)?",
    r"that'?s it",
    r"that is it",
    r"we'?re (done|good)",
    r"i'?m done",
    r"thank(s| you)( so much| very much| a lot)?",
    r"goodbye",
    r"good ?night",
    r"bye",
    r"see you",
    r"talk (to you )?later",
    r"never ?mind",
    r"stop listening",
    r"go to sleep",
    r"dismiss",
    r"you can go",
    r"that'?ll do",
    r"cheers",
    r"i'?m good",
    r"all good",
]


STANDBY = {"on": False}  # "Titan, disengage": ignore everything except an explicit engage/hello


def _norm(text):
    return " ".join("".join(c if c.isalnum() or c in "' " else " " for c in text.lower()).split())


def is_disengage(text):
    import re

    low = _norm(text)
    return len(low.split()) <= 6 and bool(
        re.search(r"\b(dis ?engage[ds]?|this engage|stand ?down|go silent)\b", low)
    )  # "mute" removed: background chatter says it


def is_engage(text):
    import re

    low = _norm(text)
    return len(low.split()) <= 5 and bool(
        re.search(
            r"(?<!dis)(?<!dis )(?<!this )\bengage[ds]?\b|\blisten( up| to me)?\b|\bwake up\b|\bresume\b|\bi'?m back\b|\bstart( again| listening| over)?\b|\bcome back\b|\bcarry on\b|\bgo ahead\b",
            low,
        )
    )


def is_end(text):
    """Short sign-off phrases end the conversation; long utterances never do."""
    import re

    low = " ".join("".join(c if c.isalnum() or c in "' " else " " for c in text.lower()).split())
    if len(low.split()) > 9:
        return False
    return any(re.search(rf"\b{p}\b", low) for p in END_PATTERNS)


# Standby is a big switch, so only unmistakable "stop" phrases count. "wait", "hold on", "pause", "cancel", "quiet" are
# ordinary words in background chatter and were silently putting Titan into standby.
STOP_RE = r"^(stop|enough|be quiet|stop talking|stop it|okay stop|ok stop|shut up|silence|hush|that'?s enough|stop right there)\b"


# Over Titan's voice (and as a whole reply), these just make it stop talking and listen; no standby.
HUSH_RE = r"^(wait|wait wait|hold on|hold up|hang on|pause|one sec(ond)?|one moment|just a (sec(ond)?|moment)|sorry|no no|no wait|okay wait|ok wait)\b"


def is_hush(text):
    import re

    low = " ".join("".join(c if c.isalnum() or c == " " else " " for c in text.lower()).split())
    return len(low.split()) <= 4 and bool(re.search(HUSH_RE, low))


def is_stop(text):
    import re

    low = " ".join("".join(c if c.isalnum() or c == " " else " " for c in text.lower()).split())
    return len(low.split()) <= 4 and bool(re.search(STOP_RE, low))


class StopWatch:
    """Catches a short spoken "stop" over Titan's own voice. A quick "stop" is far too brief for the strict talk-over rule
    (~0.6 s of loud speech, added to stop Titan's echo cutting itself off), so short bursts are checked by transcribing them:
    Titan's own echo comes out as sentences, a real "stop" comes out as "stop"."""

    def __init__(self):
        from collections import deque

        self.t0, self.noise, self.n, self.next = time.time(), None, 0, 0.0
        self.recent = deque(maxlen=12)  # ~1 s, so the burst's start is included
        self.heard = ""

    def feed(self, f, r):
        """Call with every mic frame while Titan speaks. Returns the audio when a stop phrase was heard, else None."""
        now = time.time()
        self.recent.append(f)
        if now - self.t0 < 0.8:  # let the echo canceller settle
            self.noise = r if self.noise is None else self.noise * 0.9 + r * 0.1
            return None
        thr = min(max(MIN_THR * 4, (self.noise or 0) * 3), 2000)
        if r > thr:
            self.n += 1
            if self.n >= 15:  # ~1.2 s of sound: check it now
                self.n = 0
                return self._probe()
            return None
        self.noise = (self.noise or r) * 0.97 + r * 0.03
        ended, self.n = self.n >= 3, 0  # a burst of >= 0.25 s just ended
        return self._probe() if ended else None

    def _probe(self):
        if time.time() < self.next:  # at most one check per 2 s while Titan talks
            return None
        self.next = time.time() + 2.0
        audio = np.concatenate(list(self.recent))
        try:
            heard = transcribe(audio)
        except Exception:
            return None
        if is_stop(heard) or is_hush(heard):
            print(f"stop heard over Titan: {heard!r}", flush=True)
            self.heard = heard
            return audio
        return None


def listen_during_reply(t):
    """Watch the echo-cancelled mic while Titan answers. If the user talks over it, stop Titan
    and return what he said (audio); None if the reply finished without interruption."""
    from collections import deque

    if not BARGE_IN:
        t.join(timeout=240)
        return None
    drain()
    recent, noise, loud_n, t0 = deque(maxlen=10), None, 0, time.time()
    sw = StopWatch()
    while t.is_alive():
        try:
            f = frames.get(timeout=0.2)
        except queue.Empty:
            continue
        r = float(np.sqrt(np.mean(f.astype(np.float32) ** 2)))
        recent.append(f)
        stopped = sw.feed(f, r)
        if stopped is not None:  # "stop": silence Titan now and hand the audio on, so the conversation enters standby
            try:
                post("/api/interrupt", {})
            except Exception:
                pass
            return stopped
        if not USE_VPIO:  # plain mic: Titan's echo is too loud for the loudness rule; only stop/wait count
            continue
        if time.time() - t0 < BARGE_GRACE:  # Titan is just starting to talk: its own echo is not an interruption
            noise = r if noise is None else noise * 0.9 + r * 0.1
            continue
        thr = max(BARGE_FLOOR, (noise or 0) * 4)
        if r > thr:
            loud_n += 1
        else:
            loud_n = 0
            noise = (noise or r) * 0.97 + r * 0.03
        if loud_n >= BARGE_FRAMES:  # ~0.6 s of real speech over Titan
            print(f"interrupted (rms={r:.0f} thr={thr:.0f})", flush=True)
            try:
                post("/api/interrupt", {})
            except Exception:
                pass
            return record_utterance(seed=list(recent))
    return None


def wake_remainder(heard):
    """ "Hey Titan, what's pending?" -> "what's pending?". Empty when it was only a greeting."""
    import re

    m = re.match(r"^\W*(hello|hey|hi|hallo|okay|ok|yo)\b[\W]+(\w+)[\W]+(.*)$", heard.strip(), re.I | re.S)
    if not m:
        return ""  # no "hey Titan, ..." shape: just wake up and listen, never guess a question
    rest = m.group(3).strip()
    return rest if len(rest.split()) >= 3 else ""


PROGRESS = {"t": time.time(), "conv_until": 0.0}
ACT = {"t": 0.0}  # last time Titan was speaking/thinking


def watchdog():
    """If the main loop stops consuming audio, or a conversation outlives its deadline, exit: launchd restarts us in seconds."""
    while True:
        time.sleep(10)
        now = time.time()
        if PROGRESS["conv_until"] and now > PROGRESS["conv_until"]:
            print("watchdog: conversation stuck, restarting", flush=True)
            os._exit(3)
        if not PROGRESS["conv_until"] and now - PROGRESS["t"] > 45:
            print("watchdog: audio loop stalled, restarting", flush=True)
            os._exit(3)


def conversation(first=""):
    PROGRESS["conv_until"] = time.time() + 420
    try:
        _conversation(first)
    finally:
        PROGRESS["conv_until"] = 0.0
        PROGRESS["t"] = time.time()


WAKE_CHIME = os.environ.get("TITAN_WAKE_CHIME", "/System/Library/Sounds/Tink.aiff")  # "" = silent wake
LISTEN_S = float(os.environ.get("TITAN_LISTEN_S", "15"))  # how long an open conversation waits for real speech


def chime():
    """A soft sound so the user knows Titan heard "hello Titan" (it never speaks a greeting). Dec 6: a silent wake plus two
    background blips closed the conversation within seconds, and it looked like Titan wasn't responding at all."""
    if WAKE_CHIME and os.path.exists(WAKE_CHIME):
        subprocess.Popen(
            ["/usr/bin/afplay", "-v", "0.6", WAKE_CHIME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )


def _conversation(first=""):
    r = post("/api/wake", {"brief": not first})  # no spoken greeting; but updates held while he was away are told now
    if not first and not r.get("speaking"):
        chime()
    misses, pending = 0, None
    heard_at = time.time()  # last real speech (or Titan's reply); quiet blips no longer count as misses
    if r.get("speaking"):

        def _till_quiet():
            t0 = time.time()
            while time.time() - t0 < 90:
                time.sleep(0.3)
                try:
                    if json.load(urllib.request.urlopen(SERVER + "/api/mode", timeout=2)).get("mode") != "speaking":
                        return
                except Exception:
                    return

        wt = threading.Thread(target=_till_quiet, daemon=True)
        wt.start()
        pending = listen_during_reply(wt)  # he can talk over it or say stop
    if first:
        pending_text = first
    else:
        pending_text = None
    while misses < 2:
        if _srv.get("muted"):
            return
        if pending_text:
            text, pending_text, pcm = pending_text, None, True
        elif pending is None:
            post("/api/mode", {"mode": "listening"})
            pcm = record_utterance()
        else:
            pcm, pending = pending, None
        if pcm is None:
            misses += 1
            continue
        if pcm is not True and clip_peak(pcm) < CONV_MIN_PEAK:
            print(f"ignored quiet sound in conversation (peak {clip_peak(pcm):.0f})", flush=True)
            if time.time() - heard_at > LISTEN_S:  # a background blip is not the user; keep waiting up to LISTEN_S
                misses += 1
            continue
        alt = ""
        if pcm is not True:
            post("/api/mode", {"mode": "thinking"})
            text = transcribe(pcm)
            if 0 < len(text.split()) <= 3 and not text.startswith(("[", "(")):
                # Short phrases are where whisper guesses worst ("Hello Titan" -> "Data done"). Take a second reading
                # biased toward our wake words; if it disagrees, a greeting is recovered and anything else is flagged
                # as unsure so Titan asks instead of acting on a guess.
                alt = rehear(pcm, text)
                if _norm(alt) == _norm(text):
                    alt = ""
                elif alt and has_name(alt) and not wake_remainder(alt) and len(alt.split()) <= 3:
                    print(f"misheard {text!r}, recovered as {alt!r}", flush=True)
                    text, alt = alt, ""
                elif alt:
                    print(f"unsure: heard {text!r}, second reading {alt!r}", flush=True)
        if len(text) < 2 or text.startswith("[") or text.startswith("("):
            misses += 1
            continue
        misses, heard_at = 0, time.time()
        if is_disengage(text):
            STANDBY["on"] = True
            post("/api/standby", {})
            return
        if is_end(text):
            post("/api/bye", {})
            return
        if is_hush(text):  # "wait" / "hold on": Titan has stopped talking; say nothing and keep listening
            print(f"hush: {text!r}", flush=True)
            continue
        if is_stop(text):
            STANDBY["on"] = True  # "stop" means stop: silent standby until "start again" / "engage" / "hello Titan"
            post("/api/standby", {})
            return
        PROGRESS["conv_until"] = time.time() + 420
        t = threading.Thread(target=lambda tx=text, al=alt: post("/api/ask", {"text": tx, "alt": al}), daemon=True)
        t.start()
        heard = listen_during_reply(t)  # returns audio if the user interrupted
        t.join(timeout=15)
        heard_at = time.time()
        if heard is not None:
            pending = heard
    post("/api/mode", {"mode": "idle"})


WAKE_WORD = (os.environ.get("TITAN_WAKE_WORD") or config.NAME).lower()
USE_OWW = (
    WAKE_WORD == "jarvis"
)  # the pretrained openWakeWord model only knows "hey jarvis"; other names use whisper name-spotting
CANDIDATE = float(os.environ.get("TITAN_CANDIDATE_THRESHOLD", "0.12"))


def has_name(text):
    """Tolerant match: whisper may write Jarvis, Jervis, Jarvus... After a greeting
    ("hello/hey/hi X", short phrase) a looser match is accepted, e.g. "Hello, Chris"."""
    import difflib

    words = "".join(c if c.isalpha() else " " for c in text.lower()).split()

    def ratio(w):
        return difflib.SequenceMatcher(None, w, WAKE_WORD).ratio()

    if any(w == WAKE_WORD or (ratio(w) >= 0.8 and w != WAKE_WORD + "s") for w in words):
        return True
    # after a greeting, whisper's usual mishearings of "Titan" count too ("Hello data", "Hey tighten"...)
    ALIASES = (
        {
            "data",
            "tighten",
            "tyson",
            "titans",
            "tighter",
            "tidal",
            "title",
            "tight",
            "tighton",
            "tyton",
            "taitan",
            "tiden",
            "tyten",
            "teton",
            "tiding",
            "tidan",
            "titin",
            "titian",
        }
        if WAKE_WORD == "titan"
        else set()
    )
    return (
        2 <= len(words) <= 3
        and words[0] in ("hello", "hey", "hi", "hallo", "yo", "okay", "ok")
        and (ratio(words[-1]) >= 0.6 or words[-1] in ALIASES)
    )


def rms_of(f):
    return float(np.sqrt(np.mean(f.astype(np.float32) ** 2)))


def single_instance():
    """Refuse to run twice: two listeners double every wake, greeting and answer."""
    import fcntl

    global _lock
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _lock = open(LOG_DIR / "voice.lock", "w")
    try:
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another voice listener is already running; exiting", flush=True)
        sys.exit(0)


def main():
    from collections import deque

    single_instance()

    threading.Thread(target=reader, daemon=True).start()
    threading.Thread(target=level_sender, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    print(f"listening for 'hey/hello {WAKE_WORD}'", flush=True)
    pre = deque(maxlen=6)  # ~0.5 s pre-roll
    seg, loud_n, quiet_n, noise = [], 0, 0, MIN_THR / 2
    last, peak_rms, peak_score, heard = time.time(), 0.0, 0.0, ""
    cooldown = 0.0
    sp = {"t0": None, "noise": 0.0, "n": 0}
    while True:
        f = frames.get()
        PROGRESS["t"] = time.time()
        if _srv.get("muted"):  # the Mute button: Titan is deaf until it is pressed again (not even "hello Titan" works)
            seg, loud_n = [], 0
            pre.clear()
            continue
        r = rms_of(f)
        score = model.predict(f).get("hey_jarvis", 0.0) if USE_OWW else 0.0
        peak_rms, peak_score = max(peak_rms, r), max(peak_score, score)
        if time.time() - last > 5:
            print(
                f"heartbeat rms_peak={peak_rms:.0f} noise={noise:.0f} wake_peak={peak_score:.2f} last_heard={heard!r}",
                flush=True,
            )
            last, peak_rms, peak_score = time.time(), 0.0, 0.0
        if _srv["mode"] in ("speaking", "thinking") and not seg:
            ACT["t"] = time.time()
            pre.clear()
            loud_n = 0  # ignore our own voice...
            if BARGE_IN:  # ...unless the user says stop/wait (speaking or thinking) or clearly talks over it (speaking)
                if sp["t0"] is None:
                    sp["t0"], sp["noise"], sp["n"], sp["sw"] = time.time(), r, 0, StopWatch()
                if sp["sw"].feed(f, r) is not None:  # "stop" / "wait" while Titan announces something on its own
                    standby = is_stop(sp["sw"].heard)  # "wait" only silences it; "stop" also means standby
                    STANDBY["on"] = STANDBY["on"] or standby
                    try:
                        post("/api/interrupt", {})
                        if standby:
                            post("/api/standby", {})
                    except Exception:
                        pass
                    sp["t0"], sp["n"] = None, 0
                    continue
                if not USE_VPIO or _srv["mode"] != "speaking":  # plain mic / thinking: only a spoken stop/wait counts
                    continue
                if time.time() - sp["t0"] < BARGE_GRACE:
                    sp["noise"] = sp["noise"] * 0.9 + r * 0.1
                elif r > max(BARGE_FLOOR, sp["noise"] * 4):
                    sp["n"] += 1
                    if sp["n"] >= BARGE_FRAMES:
                        print(f"barge-in while speaking (rms={r:.0f})", flush=True)
                        try:
                            post("/api/interrupt", {})
                        except Exception:
                            pass
                        sp["t0"], sp["n"] = None, 0
                else:
                    sp["n"] = 0
            continue
        sp["t0"] = None
        thr = max(MIN_THR, noise * 2.5)
        loud = r > thr
        woke = score > THRESH and time.time() > cooldown
        if not seg:
            pre.append(f)
            if not loud:
                noise = noise * 0.98 + r * 0.02
            loud_n = loud_n + 1 if loud else 0
            if loud_n >= 2:
                seg, quiet_n = list(pre), 0
        else:
            seg.append(f)
            quiet_n = 0 if loud else quiet_n + 1
            done = (
                quiet_n >= 10 or len(seg) > MAX_SEG
            )  # ~0.8 s silence or ~3 s (shorter chunks keep "Hello Titan" from drowning in room noise)
            if done and time.time() > cooldown:
                if len(seg) < 12:
                    print(f"short segment dropped frames={len(seg)}", flush=True)
                if len(seg) >= 12:
                    audio = np.concatenate(seg)
                    try:
                        with wave.open(str(LOG_DIR / "last_segment.wav"), "wb") as w:
                            w.setnchannels(1)
                            w.setsampwidth(2)
                            w.setframerate(RATE)
                            w.writeframes(audio.tobytes())
                    except Exception:
                        pass
                    plain = transcribe(audio)
                    heard = rehear(audio, plain)
                    if has_name(heard) and not has_name(plain) and not _greeted(heard):
                        heard = plain  # only the wake-word bias produced "Titan" (not what was said): don't trust it
                    if WAKE_PROBE and len(audio) / RATE <= 4.0 and not (has_name(heard) or is_engage(heard)):
                        probe = wake_probe(
                            audio
                        )  # in a noisy room the plain pass writes the background, not "Hello Titan"
                        if probe:
                            print(f"wake probe heard {probe!r} (plain pass: {heard!r})", flush=True)
                            heard = probe
                    seg_peak = clip_peak(audio)
                    if seg_peak < WAKE_MIN_PEAK and (has_name(heard) or is_engage(heard)):
                        print(f"ignored {heard!r}: too quiet to be you (peak {seg_peak:.0f})", flush=True)
                        heard = plain if not (has_name(plain) or is_engage(plain)) else ""
                    print(
                        f"segment frames={len(seg)} peak={max(rms_of(x) for x in seg):.0f} qsize={frames.qsize()} -> {heard!r}",
                        flush=True,
                    )
                    if _srv.get("mode") == "standby":
                        STANDBY["on"] = True  # server is the source of truth (survives a listener restart)
                    if STANDBY["on"]:
                        # standby: only "engage" or a proper "hello Titan" brings it back
                        woke = is_engage(heard) or (
                            has_name(heard)
                            and (
                                len(heard.split()) <= 4
                                or heard.lower()
                                .lstrip(" .,!")
                                .startswith(("hello", "hey", "hi", "hallo", "okay", "ok", "wake"))
                            )
                        )
                        if woke:
                            STANDBY["on"] = False
                    elif is_disengage(heard) or (is_stop(heard) and time.time() - ACT["t"] < 8):
                        STANDBY["on"] = True
                        post("/api/standby", {})
                    else:
                        woke = woke or has_name(heard)
                seg, loud_n = [], 0
            elif done:
                seg, loud_n = [], 0
        if not woke and _srv.get("followup") and not seg and not STANDBY["on"] and _srv["mode"] == "idle":
            _srv["followup"] = (
                False  # Titan just spoke up (new roles, news...): listen for the user's answer without a wake word
            )
            try:
                post("/api/followup_ack", {})
            except Exception:
                pass
            woke, heard = True, ""
        if woke:
            print(f"wake (score={score:.2f} heard={heard!r})", flush=True)
            try:
                conversation(wake_remainder(heard) if has_name(heard) else "")
            except Exception as exc:
                print("conversation error:", exc, flush=True)
            model.reset()
            drain()
            seg, loud_n, quiet_n, heard = [], 0, 0, ""
            pre.clear()
            cooldown = time.time() + 2


if __name__ == "__main__":
    main()
