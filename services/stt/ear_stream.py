"""The ear's signal processing, on the hub (docs/EAR-AUDIT-2026-11-26.md).

The Station is hardware only: it streams its raw capture here, untouched, over one TCP
connection (app/ear.py). Everything computed from the samples happens here:

    raw 5 x S32 words (7 mics + the amplifier taps, one ADC clock)
      -> the mics mixed (HEAR_MICS), high-pass
      -> WebRTC audio processing (AEC3 with the amplifier tap as the reference,
         noise suppression) - the canceller of Chrome and PipeWire, not our own
      -> Silero VAD -> fragments cut by pauses and length (the rules of the old ear.py)
      -> hear.STATION (in process): text, direction, who, echo, sentences.

Stream: the Station sends one JSON line {"v": 1, "sr", "words", "block"} and then blocks of
1 flag byte + `block` frames of `words` little-endian int32. Flags: 1 music plays, 2 her
voice plays, 4 the test-set recording is on - read on the Station per block, so they are
in step with the sound.

The black box: the last BOX_S seconds as processed (mic, reference, output, VAD) are kept;
POST /hear/box writes them to /log/ear-box/, and the ear writes them itself when its VAD
looks deaf over music.
"""
import collections
import json
import shutil
import os
import re
import socket
import threading
import time
import urllib.request
import wave

import numpy as np
import onnxruntime as ort
from livekit import rtc

import ear_null
import hear

PORT = int(os.environ.get("EAR_PORT", "8912"))
SR = 16000
CHUNK = 512                      # 32 ms, Silero's frame
APM_N = 160                      # 10 ms, WebRTC's frame
VAD_MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "silero_vad.onnx")
BOX_DIR = os.path.join(os.environ.get("STT_LOG_DIR", "/log"), "ear-box")


def _f(name, default):
    return float(os.environ.get("EAR_" + name.upper(), default))


# Capture: 5 words of 32 bits, each = TWO 16-bit TDM slots (mapped 2026-11-23 by muting each
# ADC channel in turn): word k holds ADC(k-1 mod 5), high half = its right channel, low = left.
#   word 0: hi ADC4 R tap   lo ADC4 L tap
#   word 1-3: ADC0-2, both halves mics
#   word 4: hi ADC3 R tap (the speaker amplifier = the canceller's reference)   lo ADC3 L mic
MIC_SLOTS = ((1, "h"), (1, "l"), (2, "h"), (2, "l"), (3, "h"), (3, "l"), (4, "l"))
REF_SLOT = (4, "h")
HEAR_MICS = [0, 2, 4]            # mixed for listening: some capsules have the opposite polarity

# after the canceller: the levels the VAD and STT were tuned on. 32 with the mics' PGA at 20 dB;
# 10 with it at 30 dB (station-mics-init.sh, 2026-11-26: less ADC hiss under quiet speech)
MIC_GAIN = _f("mic_gain", 10.0)
LOUD = _f("loud", 0.3)           # raw peak (full scale 1) counted as "loud" by the stuck-VAD guard
REF_GAIN = _f("ref_gain", 32.0)  # the tap (PGA 0.5 dB) is ~-60 dBFS: up to where AEC3 sees it
REF_ACTIVE = _f("ref_active", 5e-4) * REF_GAIN
# The tap always carries the ADC's own noise (~-61 dBFS after REF_GAIN). Given to AEC3 as it is,
# that noise looked like "the speaker plays" and AEC3 suppressed everything said in the room as
# echo: on 2026-11-26 21:12 the VAD found 3 speech chunks in a minute where its input had 106.
# The reference is zero while the speaker is silent (a 10 ms frame below REF_GATE), kept open
# REF_HOLD frames after the last loud one so her voice's quiet tails still count.
REF_GATE = _f("ref_gate", 0.003)
REF_HOLD = int(_f("ref_hold", 20))
START_P, END_P = _f("start_p", 0.5), _f("end_p", 0.35)
END_SILENCE = _f("end_silence", 0.8)
TAIL_KEEP = _f("tail_keep", 0.3)
SHORT_HEAD, END_SILENCE_SHORT = _f("short_head", 0.9), _f("end_silence_short", 1.1)
MIN_SPEECH = _f("min_speech", 0.35)
SOFT_MAX, DIP = _f("soft_max", 12.0), _f("dip", 0.15)
MAX_SPEECH = _f("max_speech", 20.0)
PREROLL = int(_f("preroll_chunks", 20))
# The VAD often passes START_P some words late: a quiet or far start of a phrase stays at 0.05-0.4, and what was
# said before the pre-roll was lost («мамочка, можешь подать мои шоколадки» came as «мои шоколадки», «я не с тобой
# разговариваю» as «я с тобой разговариваю», 2026-12-13). So the start goes back while the VAD heard any voice at all
# (over BACK_P, pauses up to BACK_GAP), LOOK_BACK chunks at most. Measured on 252 phrases of 60 black boxes against
# the old model's reading with much more sound around: 20 phrases better, 8 worse, 515 -> 496 wrong words; a fixed
# 2 s for everybody 33 / 14 - every phrase then gets 2 s of the room's noise, which the STT reads as words.
LOOK_BACK = max(PREROLL, int(_f("look_back_chunks", 62)))      # ~2 s
BACK_P, BACK_GAP, BACK_PAD = _f("back_p", 0.05), int(_f("back_gap", 25)), 4
PLAYBACK_WINDOW = _f("playback_window", 1.5)
OVERLAP = 19                     # chunks (~0.6 s) shared by consecutive windows over her voice
VAD_STUCK = 3.0                  # s loud with no voice at all: the VAD's state starts over
VAD_LOW_MUSIC = 0.1              # over music: no voice = never above this, however loud (see chunk())
BOX_S = 60
BOX_KEEP = int(_f("box_keep", 60))   # ~19 MB each with the raw mics
# Data for redoing the cut (2026-11-27): with AEC3 removing her own sound, the windows over her
# voice may be needless and the raw mics may read better than the canceller's output. While this
# file exists (touch / rm it on the hub, no restart), a phrase said over her music or voice
# leaves a black box (mic, reference, output, VAD, flags) - at most one per COLLECT_EVERY.
COLLECT_FLAG = os.path.join(BOX_DIR, "COLLECT")
COLLECT_EVERY = _f("collect_every", 300.0)

# Her name over a video on the TV (2026-12-05 13:00): the presenter talks without a pause, so his
# «Ева, пауза» was cut 12-20 s later glued to the presenter's words, taken for the TV's (its place is
# muted) and his voice was not known. While a video plays the newest SPOT_WIN s of the speech are read
# every SPOT_EVERY s; her name there -> a "name" event (the brain ducks the TV's sound) and the phrase is
# cut at the name: what came before goes as the TV's, his words start a phrase of their own, ended by
# NAME_TAIL_MAX at the latest (the ducked TV still talks under it, so no pause may come).
TV_URL = os.environ.get("EAR_TV_URL", "http://host.docker.internal:8904/dlna/state")
# one recogniser for all: a 2 s window every 0.5 s kept it busy all the time (240 ms per second of sound)
# and the phrases waited for it (2026-12-05 13:12)
SPOT_WIN = _f("spot_win", 1.6)
SPOT_EVERY = _f("spot_every", 1.0)
NAME_PAD = _f("name_pad", 0.35)          # the letters come a little after their sound
NAME_TAIL_MAX = _f("name_tail_max", 6.0)
NAME_END_SILENCE = _f("name_end_silence", 0.5)
# the TV's speech in pieces of TV_MAX s at most while a video plays, never held and glued: a 16 s piece
# glued with the next was recognised again for 7 s, and his «ева стоп» waited behind it - 9 s (13:12:58)
TV_MAX = _f("tv_max", 8.0)
NAME_RX = re.compile(r"(ева|эва|евочка|евушка)")
# Her name alone, then a pause, then the request - the habit from the old assistant: say the name, wait
# for the ring, then speak (user, 2026-12-10). The phrase ends only after END_SILENCE_SHORT (1.1 s) and
# its STT, so the ring lit ~1.5 s late, or never when the lone «Ева» was lost (2026-12-09 23:33). A short
# voiced head followed by CALL_PAUSE of silence is read at once (~35 ms, the raw mics too: the canceller
# made «я его» of «ева»); her name alone -> a "name" event with call=true, the brain decides it is a call
# (the ring, the call window). The segment goes on as before; its meta gets "call" for the brain.
CALL_PAUSE = _f("call_pause", 0.35)
CALL_MIN, CALL_MAX = _f("call_min", 0.15), _f("call_max", 1.2)      # s of voice before the pause
# After the call the request may come later (user, 2026-12-10: "it knew the call - the wait may be longer"):
# the phrase is held open CALL_HOLD s of silence instead of 1.1, so «Ева … переключи аватар» comes as one
# phrase with her name in front. The request's own end is cut as before - no added delay.
CALL_HOLD = _f("call_hold", 5.0)
CALL_RX = re.compile(r"^\W*(?:эй\W+|слушай\W+)?(?:ева\w{0,3}|эва\w{0,2}|евочка|евушка)\W*$")
TV = {"on": False, "at": 0.0}


def _tv_watch():
    """Whether a video plays on the TV (the music service; YouTube or a film of the media library)."""
    while True:
        try:
            with urllib.request.urlopen(TV_URL, timeout=3) as r:
                st = json.loads(r.read())
            on = st.get("state") == "playing"
        except (OSError, ValueError):
            on = False
        if on != TV["on"]:
            log(f"a video on the TV: {'plays' if on else 'no'} - her name {'spotted' if on else 'not spotted'} in the speech")
        TV.update(on=on, at=time.time())
        time.sleep(2)


STATE = {"connected": False, "peer": None, "since": None, "minute": None}

# Phrases read aloud for a test / training set (admin page /read): kept, never taken as said to her. The page
# renews it every few seconds (POST /hear/testset), so a closed page or a sleeping phone gives her back her ears.
TESTSET = {"until": 0.0}


def testset(flags):
    return bool(flags & 4) or time.time() < TESTSET["until"]       # flag 4: the Station's own file, as on 2026-11-23


def log(*a):
    print(time.strftime("%H:%M:%S"), "ear:", *a, flush=True)


def unpack(raw):
    """-> (mics: n x 7 int16, ref: n int16)."""
    w = np.frombuffer(raw, dtype="<i4").reshape(-1, 5)
    hi = (w >> 16).astype(np.int16)
    lo = (w & 0xFFFF).astype(np.uint16).view(np.int16)
    half = {"h": hi, "l": lo}
    mics = np.stack([half[h][:, k] for k, h in MIC_SLOTS], axis=1)
    return mics, half[REF_SLOT[1]][:, REF_SLOT[0]]


class HighPass:
    """4th-order Butterworth high-pass at 120 Hz (two biquads, continuous across chunks)
    against a 46-49 Hz rumble of a machine in the room (2026-11-23)."""
    SOS = ((0.9402805365982765, -1.880561073196553, 0.9402805365982765, -1.9144610905921862, 0.9165887437442231),
           (1.0, -2.0, 1.0, -1.9624037752498193, 0.9645847099256387))

    def __init__(self):
        self.z = [[0.0, 0.0] for _ in self.SOS]

    def __call__(self, v):
        out = np.asarray(v, dtype=np.float64).tolist()
        for (b0, b1, b2, a1, a2), z in zip(self.SOS, self.z):
            z1, z2 = z
            res = []
            append = res.append
            for x in out:
                y = b0 * x + z1
                z1 = b1 * x - a1 * y + z2
                z2 = b2 * x - a2 * y
                append(y)
            z[0], z[1] = z1, z2
            out = res
        return np.array(out)


def phrase_start(heard):
    """Where the phrase begins in the sound kept before the VAD's start. heard: [(p, the speaker plays)] oldest
    first, the last one is the chunk that passed START_P. -> index of the first chunk to take."""
    usual = first = max(0, len(heard) - PREROLL)
    gap = 0
    for j in range(usual - 1, -1, -1):
        p, plays = heard[j]
        if plays:
            break                            # her own voice, the music: not a start of somebody's words
        if p > BACK_P:
            first, gap = j, 0
        else:
            gap += 1
            if gap > BACK_GAP:
                break
    return max(0, first - BACK_PAD) if first < usual else usual


class Vad:
    def __init__(self):
        o = ort.SessionOptions()
        o.intra_op_num_threads = 1
        o.inter_op_num_threads = 1
        # CPU named: the image has onnxruntime-gpu since 2026-12-05 (the STT encoder), and Silero's
        # 32 ms chunks would only pay the copies on the GPU
        self.s = ort.InferenceSession(VAD_MODEL, sess_options=o, providers=["CPUExecutionProvider"])
        self.reset()
        self.sr = np.array(SR, dtype=np.int64)
        self.resets = 0

    def reset(self):
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.ctx = np.zeros((1, 64), dtype=np.float32)

    def __call__(self, chunk):
        x = np.concatenate([self.ctx, chunk[None, :].astype(np.float32)], axis=1)
        p, state = self.s.run(None, {"input": x, "state": self.state, "sr": self.sr})
        p = float(p[0][0])
        if not np.isfinite(p) or not np.isfinite(state).all():
            self.reset()
            self.resets += 1
            return 0.0
        self.state = state
        self.ctx = x[:, -64:]
        return p


LIN_GAIN = _f("lin_gain", 4.0)        # the mic into SpeexDSP: int16 there, +12 dB off the ADC's level
LIN_TAPS = int(_f("lin_taps", 1024))  # 64 ms of echo path (4096 read the same on 2026-11-27)


class Linear:
    """A linear echo canceller only (SpeexDSP's MDF, libspeexdsp through ctypes): the speaker's sound
    is modelled from the reference and subtracted, nothing else is touched. Over music AEC3 gated the
    room to -74 dB between words and the VAD stayed at 0.00 while the family said «Ева, стоп»; on
    the same recording this read every «ева стоп» with the VAD at 0.96-1.00, the music only ~6 dB
    down (2026-11-27 14:11). The ear cuts and recognises from it while music plays."""

    def __init__(self):
        import ctypes
        self.c = ctypes
        self.lib = ctypes.CDLL("libspeexdsp.so.1")
        self.lib.speex_echo_state_init.restype = ctypes.c_void_p
        self.lib.speex_echo_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        self.lib.speex_echo_cancellation.argtypes = [ctypes.c_void_p] * 4
        self.lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        self.st = self.lib.speex_echo_state_init(APM_N, LIN_TAPS)
        sr = ctypes.c_int(SR)
        self.lib.speex_echo_ctl(self.st, 24, ctypes.byref(sr))      # SPEEX_ECHO_SET_SAMPLING_RATE
        self.out = np.zeros(APM_N, np.int16)

    def __call__(self, mic, ref):
        """mic, ref: one 10 ms frame, int16 -> int16."""
        m = np.ascontiguousarray(np.clip(mic.astype(np.int32) * int(LIN_GAIN), -32767, 32767).astype(np.int16))
        r = np.ascontiguousarray(ref)
        self.lib.speex_echo_cancellation(self.st, m.ctypes.data, r.ctypes.data, self.out.ctypes.data)
        return self.out.copy()


class Front:
    """Mic + reference in, the echo-cancelled, denoised mic out (WebRTC APM, 10 ms frames), and the
    linear-only cancelled mic beside it (Linear) for the music."""

    def __init__(self):
        try:
            self.lin = Linear()
        except OSError as e:               # no libspeexdsp: AEC3 alone, as before
            log(f"ear: no linear canceller ({e})")
            self.lin = None
        self.apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True,
                                             high_pass_filter=True, auto_gain_control=False)
        self.apm.set_stream_delay_ms(0)        # the taps are on the mics' own TDM bus
        self.hp = HighPass()
        self.mic = np.zeros(0, dtype=np.int16)
        self.ref = np.zeros(0, dtype=np.int16)
        self.hold = 0
        self.silent = np.zeros(APM_N, dtype=np.int16)

    def process(self, mic, ref):
        """mic, ref: int16 at the ADC's level. -> (AEC3's mic, the linear one at LIN_GAIN or None),
        int16, any length."""
        self.mic = np.concatenate([self.mic, np.clip(self.hp(mic), -32768, 32767).astype(np.int16)])
        self.ref = np.concatenate([self.ref, np.clip(ref.astype(np.float64) * REF_GAIN, -32768, 32767).astype(np.int16)])
        out, lin = [], []
        while len(self.mic) >= APM_N:
            rf = self.ref[:APM_N]
            if self.lin is not None:
                lin.append(self.lin(self.mic[:APM_N], rf))     # the reference as it is, not gated
            if float(np.sqrt(np.mean((rf.astype(np.float64) / 32768) ** 2))) > REF_GATE:
                self.hold = REF_HOLD
            elif self.hold > 0:
                self.hold -= 1
            r = rtc.AudioFrame((rf if self.hold > 0 else self.silent).tobytes(), SR, 1, APM_N)
            self.apm.process_reverse_stream(r)
            f = rtc.AudioFrame(self.mic[:APM_N].tobytes(), SR, 1, APM_N)
            self.apm.process_stream(f)
            out.append(np.frombuffer(bytes(f.data), dtype=np.int16))
            self.mic, self.ref = self.mic[APM_N:], self.ref[APM_N:]
        e = np.concatenate(out) if out else np.zeros(0, dtype=np.int16)
        if self.lin is None:
            return e, None
        return e, (np.concatenate(lin) if lin else np.zeros(0, dtype=np.int16))


class Ear:
    """One Station's stream: the processing, then the cutting (the old ear.py's rules)."""

    def __init__(self):
        self.front = Front()
        self.vad = Vad()
        # the null toward the muted places (ear_null.py): 256 samples late, so the reference and
        # the raw mics wait as long - the canceller needs them in step with the mono
        self.null = ear_null.STATE["null"] = ear_null.Null()
        self.d_raw = np.zeros((ear_null.HOP, 7), np.int16)
        self.d_ref = np.zeros(ear_null.HOP, np.int16)
        self.box = collections.deque(maxlen=int(BOX_S * SR / CHUNK))
        self.collect_at = 0.0
        self.music_since = time.time()
        self.music_at = 0.0                     # when the music flag was last on
        self.seq = 0
        # samples waiting for a whole VAD chunk: processed mic, its input, raw mics, ref, flags
        self.q_e, self.q_y = np.zeros(0, np.float32), np.zeros(0, np.float32)
        self.q_l = np.zeros(0, np.float32)        # the linear canceller's mic (Linear)
        self.q_raw, self.q_ref = np.zeros((0, 7), np.int16), np.zeros(0, np.int16)
        self.pending_raw = collections.deque()
        self.flags = 0
        self.pre = collections.deque(maxlen=LOOK_BACK)
        self.seg, self.seg_ref, self.seg_raw = [], [], []
        self.speaking, self.silence, self.playing_until = False, 0.0, 0.0
        self.n_pre, self.t_start, self.t_speech = 0, 0.0, 0.0
        self.stuck_n = 0
        self.stats_t, self.stats = time.time(), collections.Counter()
        self.sent = 0
        self.nchunk = 0                       # chunks seen: the spotter's clock
        self.spot_busy, self.spot_at, self.cut_at, self.name_tail = False, 0.0, None, False
        self.call_checked, self.call, self.call_voiced = False, False, 0.0
        hear.STATION.clock(time.time())      # one clock now: the hub's

    # -- out --
    def ui(self, state):
        hear.EVENTS.publish({"type": "ui", "state": state})

    def started(self, t):
        hear.STATION.started(t)
        hear.EVENTS.publish({"type": "hearing", "on": True, "source": "station"})

    def send(self, seg, raw7, meta):
        self.seq += 1
        meta = dict(meta, seq=self.seq, record=testset(self.flags) or None, now=time.time())
        if seg is not None and (meta.get("playback") or meta.get("music")) \
                and meta["now"] - self.collect_at > COLLECT_EVERY and os.path.exists(COLLECT_FLAG):
            # a few seconds later: the box then holds the phrase's end and what followed it
            self.collect_at = meta["now"]
            why = "over-music" if meta.get("music") else "over-her"
            threading.Timer(4.0, self.dump, args=(why,)).start()
        if not meta.get("window"):
            hear.EVENTS.publish({"type": "hearing", "on": False, "source": "station"})
        if seg is None:
            a, mics = np.zeros(0, np.float32), None
        else:
            # the same quantisation the HTTP path had: int16 mono and mics
            a = (np.clip(seg * 32767, -32767, 32767).astype(np.int16).astype(np.float32) / 32768.0)
            mics = raw7
        hear.STATION.submit(a, mics, meta)
        self.sent += 1

    # -- in --
    def feed(self, flags, raw):
        mics, ref = unpack(raw)
        self.flags = flags
        # the mics -> one mono with the muted places (the TV) taken out; with no muted place it is
        # the plain mean of HEAR_MICS, as before
        mono = self.null.process(mics.astype(np.float64))
        self.d_raw = np.concatenate([self.d_raw, mics])
        self.d_ref = np.concatenate([self.d_ref, ref])
        k = len(mono)
        mics, ref = self.d_raw[:k], self.d_ref[:k]
        self.d_raw, self.d_ref = self.d_raw[k:], self.d_ref[k:]
        e, lin = self.front.process(mono, ref)
        # the raw side, delayed with the processed one (APM holds up to 10 ms)
        self.q_y = np.concatenate([self.q_y, (mono * MIC_GAIN / 32768.0).astype(np.float32)])
        self.q_raw = np.concatenate([self.q_raw, mics])
        self.q_ref = np.concatenate([self.q_ref, ref])
        self.q_e = np.concatenate([self.q_e, (e.astype(np.float32) * MIC_GAIN / 32768.0)])
        if lin is not None:      # the same scale as AEC3's output (it went in LIN_GAIN louder)
            self.q_l = np.concatenate([self.q_l, (lin.astype(np.float32) * (MIC_GAIN / LIN_GAIN) / 32768.0)])
        while len(self.q_e) >= CHUNK and len(self.q_y) >= CHUNK:
            ce, cy = self.q_e[:CHUNK], self.q_y[:CHUNK]
            craw, cref = self.q_raw[:CHUNK], self.q_ref[:CHUNK]
            cl = self.q_l[:CHUNK] if len(self.q_l) >= CHUNK else None
            self.q_e, self.q_y = self.q_e[CHUNK:], self.q_y[CHUNK:]
            self.q_raw, self.q_ref, self.q_l = self.q_raw[CHUNK:], self.q_ref[CHUNK:], self.q_l[CHUNK:]
            self.chunk(ce, cy, craw, cref, cl)

    # -- her name over the TV --
    def spot(self, now):
        n = int(SPOT_WIN * SR / CHUNK)
        win = self.seg[-n:]
        self.spot_busy, self.spot_at = True, now
        threading.Thread(target=self._spot, args=(np.concatenate(win), self.nchunk, len(win)), daemon=True).start()

    def _spot(self, win, end_n, length):
        try:
            peak = float(np.abs(win).max()) or 1.0
            text, letters = hear.S().decode((win / peak * 0.9).astype(np.float32))
            words, start = [], None                  # (first letter's time, word)
            cur = ""
            for ch, ts in letters + [(" ", 0.0)]:
                if ch.isspace():
                    if cur:
                        words.append((start, cur.lower()))
                    cur = ""
                else:
                    start = ts if not cur else start
                    cur += ch
            t = next((ts for ts, w in words if NAME_RX.fullmatch(w)), None)
            if t is not None:
                self.cut_at = end_n - length + 1 + int(max(0.0, t - NAME_PAD) * SR / CHUNK)
                hear.EVENTS.publish({"type": "name", "source": "station", "tv": True, "text": text})
                log(f"her name over the TV: {text!r}")
        except Exception as e:
            log(f"spot: {e!r}")
        finally:
            self.spot_busy = False

    def _call(self, seg, raw, tv):
        """A short head and a pause: her name alone? -> the brain is told at once (CALL_PAUSE)."""
        try:
            for x in (seg, raw.mean(axis=1)):
                text = hear.S().decode((x / (float(np.abs(x).max()) or 1.0) * 0.9).astype(np.float32))[0]
                if CALL_RX.match(text.lower().replace("ё", "е")):
                    self.call = True
                    hear.EVENTS.publish({"type": "name", "source": "station", "call": True, "tv": tv, "text": text})
                    log(f"called at the pause: {text!r}")
                    return
        except Exception as e:
            log(f"call: {e!r}")

    def tv_cut(self, cut_n, now):
        """Her name was heard at chunk cut_n: the phrase before it goes now (the TV's), his words
        go on as a new one. -> True if it was cut."""
        self.name_tail = True
        idx = cut_n - (self.nchunk - len(self.seg) + 1)
        if idx < int(0.8 * SR / CHUNK) or idx >= len(self.seg) - 2:
            return False                              # the name opens the phrase: nothing before it
        head, head_ref, head_raw = self.seg[:idx], self.seg_ref[:idx], self.seg_raw[:idx]
        self.seg, self.seg_ref, self.seg_raw = self.seg[idx:], self.seg_ref[idx:], self.seg_raw[idx:]
        played = [(i, o) for r, i, o in head_ref if r]
        t_cut = now - len(self.seg) * CHUNK / SR
        meta = {"dur": round(len(head) * CHUNK / SR, 2), "start": self.t_start, "speech_start": self.t_speech,
                "end": t_cut, "playback": round(len(played) / len(head_ref), 3),
                "residual": round(sum(o for _, o in played) / (sum(i for i, _ in played) + 1e-12), 3) if played else 1.0,
                "chained": False, "tv_cut": True, "src": "aec3"}
        raw7 = np.clip(np.concatenate(head_raw) * 32768, -32768, 32767).astype(np.int16)
        self.send(np.concatenate(head), raw7, meta)
        self.n_pre = 0
        self.t_start = self.t_speech = t_cut
        hear.EVENTS.publish({"type": "hearing", "on": True, "source": "station"})
        log(f"cut at her name: {meta['dur']} s before it sent as the TV's")
        return True

    def chunk(self, e, y, raw, ref, lin=None):
        now = time.time()
        self.nchunk += 1
        music, her_flag = bool(self.flags & 1), bool(self.flags & 2)
        x = ref.astype(np.float64) * REF_GAIN / 32768.0
        ref_on = float(np.sqrt(np.mean(x * x))) > REF_ACTIVE
        if ref_on:
            self.playing_until = now + 0.3
        play_now = ref_on or now < self.playing_until or her_flag or music
        # HER voice (not music): what counts as her echo; music counted too once and every
        # command said over it was thrown away as her echo (2026-11-23)
        # the music's own tail after the player stops (~0.3 s still in the speaker) is not her voice: it
        # showed as «говорит она» at every stop and counted as her echo (2026-11-27 14:12:33)
        if music:
            self.music_at = now
        her_now = her_flag or (now < self.playing_until and not music and now - self.music_at > 1.0)
        en_in, en_out = float(np.mean(y.astype(np.float64) ** 2)), float(np.mean(e.astype(np.float64) ** 2))
        st = self.stats
        st["mic_peak"] = max(st["mic_peak"], float(np.abs(raw).max()) / 32768.0)
        # the ADC at full scale while the speaker plays: the canceller cannot model a clipped echo -
        # the check on the mics' PGA (30 dB: her echo peaked ~-6 dBFS at the usual volumes)
        if play_now:
            st["raw_clip"] += int(np.count_nonzero(np.abs(raw) >= 32000))
            st["play_peak"] = max(st["play_peak"], float(np.abs(raw).max()) / 32768.0)
        if play_now:
            st["aec_in"] += en_in
            st["aec_out"] += en_out
            st["play_n"] += 1
        st["clip"] += int(np.count_nonzero(np.abs(e) >= 1.0))
        # the phrase itself keeps its peaks: MIC_GAIN took a loud voice over full scale and the clip cut it
        # before STT (104 of 1173 minutes of 2026-12-10..13), though hear.py scales every phrase by its own peak
        full = e
        e3 = e = np.clip(e, -1.0, 1.0)
        full_lin = lin
        lin = np.clip(lin, -1.0, 1.0) if lin is not None else None
        # while music plays (and not her voice) the cut and the STT take the linear canceller's mic:
        # AEC3 erases the room under a song (Linear's docstring). Her own voice stays with AEC3 -
        # linear subtraction leaves too much of it, and that echo is what the windows guard against.
        if music and not her_now and lin is not None:
            e, full = lin, full_lin
            st["lin"] += 1
        p = self.vad(e)
        # the 7 raw mics too, as they came (int16): the user listens to them himself - the mono mix
        # alone could not say whether his «стоп» was on the mics over the music (2026-11-27)
        self.box.append((y.astype(np.float16), x.astype(np.float16), e3.astype(np.float16), p,
                         1 * music + 2 * her_now + 4 * ref_on, raw.astype(np.int16)))
        if REC.on:
            REC.write(raw, x, e3, lin, 1 * music + 2 * her_now + 4 * ref_on, now)
        if music and now - self.collect_at > COLLECT_EVERY and now - self.music_since > BOX_S - 5 \
                and os.path.exists(COLLECT_FLAG):
            # over loud music the ear cuts no phrase at all (AEC3 gates the room to -73 dB, the VAD
            # stays at 0.00 for a whole song, 2026-11-27 13:48): a phrase cannot be the trigger
            self.collect_at = now
            threading.Thread(target=self.dump, args=("music",), daemon=True).start()
        if not music:
            self.music_since = now
        # a stuck VAD: loud in the room, no voice for VAD_STUCK s, not over her own voice. Over music
        # the loudness is not asked: it was wanted in every chunk of the 3 s, a song dips under it all
        # the time, so the guard never fired and the VAD stayed at 0.00 for whole songs - the family
        # could not stop the music (2026-12-30 21:18; on that evening's boxes the same sound with a
        # reset every 3 s reads up to 0.98). 0.1: the stuck state drifts up to ~0.08
        loud = float(np.abs(raw).max()) / 32768.0 > LOUD
        if not her_now and (p < VAD_LOW_MUSIC if music else loud and p < (0.01 if play_now else 0.05)):
            self.stuck_n += 1
            if self.stuck_n * CHUNK / SR >= VAD_STUCK:
                self.vad.reset()
                self.vad.resets += 1
                self.stuck_n = 0
                if not music:                 # over music it is routine: the minute's line counts them
                    log("vad: loud but no voice for 3 s - its state reset")
        else:
            self.stuck_n = 0
        st["vad_max"] = max(st["vad_max"], p)
        st["chunks"] += 1
        st["speech"] += p > START_P
        st["play"] += now < self.playing_until
        raw_f = raw.astype(np.float32) / 32768.0
        if not self.speaking:
            self.pre.append((full, her_now, en_in, en_out, raw_f, p, play_now))
            if p > START_P:
                self.speaking, self.silence = True, 0.0
                self.call_checked, self.call = False, False
                at = phrase_start([(c[5], c[6]) for c in self.pre])
                pre = list(self.pre)[at:]
                self.pre.clear()
                self.seg = [c[0] for c in pre]
                self.seg_ref = [c[1:4] for c in pre]
                self.seg_raw = [c[4] for c in pre]
                self.n_pre = min(len(pre), PREROLL)            # what was found further back counts as voice
                back = len(pre) - self.n_pre
                st["back"] += back > 0
                self.t_start = now - len(self.seg) * CHUNK / SR
                self.t_speech = now - CHUNK / SR if not back else self.t_start + BACK_PAD * CHUNK / SR
                self.started(now)
                if not play_now:
                    self.ui("on")
        else:
            self.seg.append(full)
            self.seg_ref.append((her_now, en_in, en_out))
            self.seg_raw.append(raw_f)
            self.silence = self.silence + CHUNK / SR if p < END_P else 0.0
            dur = len(self.seg) * CHUNK / SR
            # windows only while HER voice plays (its echo keeps the VAD on): a «стоп» over her
            if her_now and dur >= PLAYBACK_WINDOW and self.silence < END_SILENCE:
                meta = {"dur": round(dur, 2), "start": self.t_start, "speech_start": self.t_speech, "end": now,
                        "playback": 1.0, "residual": None, "window": True}
                self.send(np.concatenate(self.seg), None, meta)
                self.seg, self.seg_ref, self.seg_raw = self.seg[-OVERLAP:], self.seg_ref[-OVERLAP:], self.seg_raw[-OVERLAP:]
                self.n_pre = 0
                self.t_start = self.t_speech = now - len(self.seg) * CHUNK / SR
                return
            if self.cut_at is not None:
                cut, self.cut_at = self.cut_at, None
                if self.tv_cut(cut, now):
                    return
            if TV["on"] and not testset(self.flags) and not her_now and not music and not self.name_tail and not self.spot_busy                     and dur >= 1.0 and now - self.spot_at >= SPOT_EVERY:
                self.spot(now)
            voiced = (len(self.seg) - self.n_pre) * CHUNK / SR - self.silence
            if not self.call_checked and not her_now and not testset(self.flags) and self.silence >= CALL_PAUSE and CALL_MIN <= voiced <= CALL_MAX:
                self.call_checked, self.call_voiced = True, voiced
                threading.Thread(target=self._call, args=(np.concatenate(self.seg), np.concatenate(self.seg_raw), TV["on"]),
                                 daemon=True).start()
            end_silence = END_SILENCE_SHORT if voiced < SHORT_HEAD and not play_now else END_SILENCE
            if self.call and voiced <= self.call_voiced + 0.1:
                end_silence = CALL_HOLD                  # only the name so far: the request is awaited
            paused = self.silence >= end_silence
            tv = TV["on"] and not self.name_tail
            if paused or dur >= MAX_SPEECH or (dur >= SOFT_MAX and self.silence >= DIP) or (tv and dur >= TV_MAX)                     or (self.name_tail and (dur >= NAME_TAIL_MAX or self.silence >= NAME_END_SILENCE)):
                name_tail = self.name_tail
                self.speaking, self.name_tail, self.cut_at = False, False, None
                speech = dur - self.silence
                played = [(i, o) for r, i, o in self.seg_ref if r]
                playback = len(played) / len(self.seg_ref)
                residual = (sum(o for _, o in played) / (sum(i for i, _ in played) + 1e-12)) if played else 1.0
                meta = {"dur": round(speech, 2), "start": self.t_start, "speech_start": self.t_speech, "end": now,
                        "playback": round(playback, 3), "residual": round(residual, 3), "chained": not paused,
                        "music": bool(self.flags & 1) or None,      # hear.py recognises the raw mics too
                        "call": self.call or None,                  # her name alone was read at its pause (_call)
                        # cut from the linear canceller (music, not her voice) or from AEC3's output
                        "src": "lin" if self.flags & 1 and not self.flags & 2 and self.front.lin is not None else "aec3"}
                if name_tail:
                    meta["name_tail"] = True          # his words after her name: recognised first (hear.submit)
                elif tv:
                    meta.update(tv_cut=True, chained=False)
                if speech < MIN_SPEECH:
                    self.send(None, None, meta)          # a click: the hub only learns it ended
                    self.ui("none")
                else:
                    keep_n = int(len(self.seg) * CHUNK - max(0.0, self.silence - TAIL_KEEP) * SR)
                    seg = np.concatenate(self.seg)[:keep_n]
                    raw7 = np.clip(np.concatenate(self.seg_raw)[:keep_n] * 32768, -32768, 32767).astype(np.int16)
                    self.send(seg, raw7, meta)
                    if playback < 0.5:
                        self.ui("stt")
        if now - self.stats_t > 60:
            self.minute(now)

    def minute(self, now):
        st = self.stats
        line = (f"level: speech {st['speech']}/{st['chunks']} chunks, playback {st['play']}, vad resets {self.vad.resets}, "
                f"mic peak {20 * np.log10(st['mic_peak'] + 1e-12):.0f} dBFS, vad max {st['vad_max']:.2f}, sent {self.sent}")
        if st["play_n"]:
            line += (f", aec out/in {10 * np.log10((st['aec_out'] + 1e-12) / (st['aec_in'] + 1e-12)):+.1f} dB"
                     f", peak while playing {20 * np.log10(st['play_peak'] + 1e-12):.0f} dBFS")
            if st["raw_clip"]:
                line += f", ADC CLIPPED while playing {st['raw_clip']}"
        if st["clip"]:
            line += f", clipped {st['clip']}"
        if st["back"]:
            line += f", starts taken further back {st['back']}"
        if st["lin"]:
            line += f", linear canceller over music {st['lin'] * CHUNK / SR:.0f} s"
        log(line)
        STATE["minute"] = line
        self.stats_t, self.stats, self.sent = now, collections.Counter(), 0

    def dump(self, reason):
        for _ in range(3):
            try:
                items = list(self.box)        # the stream appends meanwhile (a dump from a timer)
                break
            except RuntimeError:
                time.sleep(0.01)
        else:
            return None
        if not items:
            return None
        os.makedirs(BOX_DIR, exist_ok=True)
        path = os.path.join(BOX_DIR, time.strftime("%Y%m%d-%H%M%S") + f"-{reason}.npz")
        np.savez(path, y=np.concatenate([i[0] for i in items]), x=np.concatenate([i[1] for i in items]),
                 e=np.concatenate([i[2] for i in items]), p=np.array([i[3] for i in items], dtype=np.float32),
                 flags=np.array([i[4] for i in items], dtype=np.uint8), sr=SR, chunk=CHUNK, end=time.time(),
                 raw7=np.concatenate([i[5] for i in items]))
        for f in sorted(f for f in os.listdir(BOX_DIR) if f.endswith(".npz"))[:-BOX_KEEP]:
            os.remove(os.path.join(BOX_DIR, f))
        log(f"black box: {path} ({len(items) * CHUNK / SR:.0f} s)")
        return path


REC_DIR = os.path.join(os.environ.get("STT_LOG_DIR", "/log"), "ear-rec")
REC_MAX = _f("rec_max", 3600.0)          # s: a recording left on stops by itself
REC_MIN_FREE = _f("rec_min_free", 3e9)   # bytes free on the log's disk, else it stops
TRACKS = ["mic1", "mic2", "mic3", "mic4", "mic5", "mic6", "mic7", "ref", "aec", "lin"]


class Recorder:
    """The black box page's recording (admin «Чёрный ящик», 2026-11-27): everything the ear gets and
    makes, for as long as it is on - the 7 raw mics as they came, the speaker reference as AEC3
    sees it, AEC3's output - one 9-channel wav per minute in ear-rec/<start>/, the music / her
    voice flags in its json. The 60 s box could not hold a whole try at «стоп» over a song."""

    def __init__(self):
        self.lock = threading.Lock()
        self.on, self.dir, self.since, self.w, self.w_t0 = False, None, 0.0, None, 0.0
        self.frames, self.flags, self.last_flag, self.why = 0, [], None, None

    def start(self):
        with self.lock:
            if self.on:
                return self.status()
            self.since = time.time()
            self.dir = os.path.join(REC_DIR, time.strftime("%Y%m%d-%H%M%S", time.localtime(self.since)))
            os.makedirs(self.dir, exist_ok=True)
            self.frames, self.flags, self.last_flag, self.why = 0, [], None, None
            self.on = True
            self._meta()
            log(f"recording: {self.dir}")
            return self.status()

    def stop(self, why="asked"):
        with self.lock:
            if self.on:
                self.on, self.why = False, why
                self._close()
                self._meta()
                log(f"recording stopped ({why}): {self.frames / SR:.0f} s in {self.dir}")
            return self.status()

    def status(self):
        return {"on": self.on, "dir": os.path.basename(self.dir) if self.dir else None, "since": self.since,
                "seconds": round(self.frames / SR, 1), "stopped": self.why}

    def write(self, raw, x, e, lin, flags, now):
        with self.lock:
            if not self.on:
                return
            if now - self.since > REC_MAX:
                self.on, self.why = False, "time limit"
            elif self.frames % (SR * 10) < len(e) and shutil.disk_usage(REC_DIR).free < REC_MIN_FREE:
                self.on, self.why = False, "disk almost full"
            if not self.on:
                self._close()
                self._meta()
                log(f"recording stopped ({self.why})")
                return
            if self.w is None or now - self.w_t0 >= 60:
                self._close()
                self.w_t0 = now
                self.w = wave.open(os.path.join(self.dir, time.strftime("%H%M%S", time.localtime(now)) + ".wav"), "wb")
                self.w.setnchannels(len(TRACKS))
                self.w.setsampwidth(2)
                self.w.setframerate(SR)
            if flags != self.last_flag:
                self.flags.append([round(self.frames / SR, 2), int(flags)])
                self.last_flag = flags
            side = np.clip(np.stack([x, e, lin if lin is not None else np.zeros_like(e)], axis=1) * 32767,
                           -32767, 32767).astype(np.int16)
            self.w.writeframes(np.ascontiguousarray(np.concatenate([raw.astype(np.int16), side], axis=1)).tobytes())
            self.frames += len(e)

    def _close(self):
        if self.w is not None:
            self.w.close()
            self.w = None

    def _meta(self):
        with open(os.path.join(self.dir, "rec.json"), "w") as f:
            json.dump({"start": self.since, "seconds": round(self.frames / SR, 1), "on": self.on, "stopped": self.why,
                       "sr": SR, "tracks": TRACKS, "flags": self.flags,
                       "flag_bits": {"1": "music", "2": "her voice", "4": "speaker signal"}}, f)


REC = Recorder()

EAR = {"ear": None}


def _read(conn, n):
    buf = bytearray()
    while len(buf) < n:
        b = conn.recv(n - len(buf))
        if not b:
            raise ConnectionError("closed")
        buf += b
    return bytes(buf)


class SlotGuard:
    """Re-frames the stream when the capture started on the wrong TDM slot.

    The mic board's DMA does not always start on slot 0: after the Station's boot of 2026-12-02 21:24
    every frame came one 32-bit word late (and on 2026-11-26 13:00-19:00 too). Then the mics are
    permuted (the direction flipped 180 degrees from block to block and cut one reader's phrases
    into pieces), two "mics" were the silent amplifier taps (zeros in the mono for the STT) and the
    canceller's reference was a silent tap - five days of a half-deaf ear, blamed on the GPU STT.
    The data are all there, just shifted: while the speaker is silent the three taps (word 0 both
    halves, word 4 high = halves 0, 1, 9 in memory order) are digital silence and the 7 mics never
    are, so the quiet run's place tells the shift; dropping that many bytes once restores the frames.
    A quiet set that is not one run of 3 (a dead mic, an unflagged sound) is only reported."""
    WIN = 4.0               # s of samples with the speaker silent (flags 1 / 2 off) per verdict
    QUIET = 3.0             # LSB rms: the taps idle at ~0.9 (-92 dBFS), the mics at 10+ (-70 dBFS)
    HOME = 9                # where the run of three quiet halves starts in a right frame (9, 0, 1)

    def __init__(self, words):
        self.frame = words * 4
        self.halves = words * 2
        self.carry = b""
        self.drop = 0                  # bytes still to drop (a shift found)
        self.sq = np.zeros(self.halves)
        self.n = 0
        self.last = None               # the previous verdict: two in a row before acting
        self.warned = 0.0

    def __call__(self, flags, raw):
        data = self.carry + raw
        if self.drop:
            k = min(self.drop, len(data))
            data, self.drop = data[k:], self.drop - k
        m = len(data) // self.frame * self.frame
        out, self.carry = data[:m], data[m:]
        if out and not flags & 3:
            self.watch(out)
        return out

    def watch(self, out):
        h = np.frombuffer(out, "<i2").reshape(-1, self.halves).astype(np.float64)
        self.sq += (h * h).sum(0)
        self.n += len(h)
        if self.n < self.WIN * SR:
            return
        rms = np.sqrt(self.sq / self.n)
        self.sq[:], self.n = 0, 0
        quiet = {int(i) for i in np.where(rms < self.QUIET)[0]}
        run = [q for q in quiet if {(q + 1) % self.halves, (q + 2) % self.halves} <= quiet]
        if len(quiet) != 3 or len(run) != 1:
            self.last = None
            if quiet and time.time() - self.warned > 600:
                self.warned = time.time()
                log(f"slots: unexpected quiet halves {sorted(quiet)} (rms {np.round(rms, 1).tolist()}) - a mic dead?")
            return
        shift = (run[0] - self.HOME) % self.halves
        if shift == 0:
            self.last = 0
            return
        if self.last == shift:
            self.drop = shift * 2
            self.last = None
            STATE["reframed"] = STATE.get("reframed", 0) + 1
            log(f"slots: the capture is {shift} halves off (quiet {sorted(quiet)}) - re-framed, {shift * 2} bytes dropped")
        else:
            self.last = shift


def _serve(conn, peer):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.settimeout(10)
    line = b""
    while not line.endswith(b"\n"):
        line += _read(conn, 1)
        if len(line) > 1000:
            raise ValueError("no header")
    h = json.loads(line)
    words, block = int(h.get("words", 5)), int(h.get("block", 256))
    n = 1 + block * words * 4
    ear = EAR["ear"] = Ear()
    STATE.update(connected=True, peer=peer[0], since=time.time())
    log(f"the Station streams from {peer[0]}: {h}")
    guard = SlotGuard(words)
    while True:
        b = _read(conn, n)
        raw = guard(b[0], b[1:])
        if raw:
            ear.feed(b[0], raw)


def server():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", PORT))
    s.listen(2)
    log(f"waiting for the Station on :{PORT}")
    while True:
        conn, peer = s.accept()
        # one Station: a new connection replaces the old one (it reconnected)
        def run(c=conn, p=peer):
            try:
                _serve(c, p)
            except Exception as e:
                log(f"stream from {p[0]} ended: {e}")
            finally:
                STATE["connected"] = False
                try:
                    c.close()
                except OSError:
                    pass
        threading.Thread(target=run, daemon=True).start()


def null_watch():
    """The «Места» page: the sound null's switch and its places -> the weights in the running ear
    (the saved ones if they fit, else made again from the STT log)."""
    last, ear = None, None
    time.sleep(15)                          # the voice base loads first
    while True:
        try:
            places = [(n, round(a)) for n, a in hear.null_places()]
            null = ear_null.STATE["null"]
            if null is not None and (places != last or null is not ear):
                if not places:
                    ear_null.plain()
                    if last:
                        log("the sound null is off: the plain mono")
                elif not null.load(places):
                    vb = hear.V()
                    family = list(vb.profiles) if vb is not None else []
                    log(f"sound null for {places}: making it")
                    want = list(places)
                    ear_null.recalibrate(places, family,
                                         wanted=lambda: [(n, round(a)) for n, a in hear.null_places()] == want,
                                         since=hear.turn_since())
                last, ear = places, null
        except Exception as e:
            log("null watch:", e)
        time.sleep(5)


def start():
    threading.Thread(target=server, daemon=True).start()
    threading.Thread(target=null_watch, daemon=True).start()
    threading.Thread(target=_tv_watch, daemon=True).start()
