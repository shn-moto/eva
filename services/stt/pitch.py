"""How high a voice is, Hz (2026-12-30, the user: a man in a YouTube video was signed as one of the women). A voice print
does not know it: 56 of the 63 phrases of one video went to her. The pitch does: all 63 were under 160 Hz, none of her
40 corrected phrases under 150. voices.py keeps how low each voice goes (VoiceBase.lowest).

A comb over the log spectrum: the harmonics of a pitch against the gaps between them. The plain autocorrelation jumped an
octave up on far speech (246 Hz for that man). ~2 ms a phrase."""
import collections
import os
import wave

import numpy as np

SR, N, NF = 16000, 1024, 8192
_W = np.hanning(N)
_F = np.arange(75, 420, 3.0)
_H = np.arange(1, 9)
_ON = np.rint(_H[None] * _F[:, None] * NF / SR).astype(int)
_OFF = np.rint((_H[None] - 0.5) * _F[:, None] * NF / SR).astype(int)
CLEAR = 0.9                          # the comb's contrast under which the sound has no pitch to speak of (noise, a whisper)
_cache = collections.OrderedDict()   # clip -> Hz or None


def pitch(x):
    """x: 16 kHz sound -> the median pitch, or None: too short, or none to hear."""
    x = np.asarray(x, dtype=np.float32)
    if len(x) < SR // 2:
        return None
    fr = np.lib.stride_tricks.sliding_window_view(x, N)[::480]
    fr = fr[np.sqrt((fr ** 2).mean(1)) >= 0.5 * x.std()]
    if len(fr) < 8:
        return None
    S = np.log(np.abs(np.fft.rfft(fr * _W, NF)) + 1e-6)
    C = (S[:, _ON] - S[:, _OFF]).mean(2)
    top = C.max(1)
    mid = float(np.median(top))
    if mid < CLEAR:
        return None
    return float(np.median(_F[C.argmax(1)[top >= mid]]))        # the clearer half of the frames


def of_clip(audio):
    """The pitch of a logged clip ("<date>/<time>[#t=from[,to]]"), kept in memory; None - no sound any more."""
    if audio in _cache:
        return _cache[audio]
    path, _, span = str(audio or "").partition("#t=")
    out = None
    for root in (os.environ.get("STT_LOG_DIR", "/log"), "/keep"):
        full = os.path.realpath(os.path.join(root, path + ".wav"))
        if not path or not full.startswith(os.path.realpath(root) + os.sep) or not os.path.exists(full):
            continue
        try:
            with wave.open(full, "rb") as w:
                x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
            if span:
                p = [float(v) for v in span.split(",")]
                x = x[int(p[0] * SR): int(p[1] * SR) if len(p) > 1 else None]
            out = pitch(x)
        except (OSError, ValueError, wave.Error, EOFError):
            pass
        break
    _cache[audio] = out
    while len(_cache) > 20000:
        _cache.popitem(last=False)
    return out
