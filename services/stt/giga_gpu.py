"""GigaAM v3 RNNT: the encoder on the GPU, the prediction network + joint in numpy on the CPU.

Measured 2026-12-05 on 41 phrases of the day (median 3 s) and on docs/stt-test (47 phrases with truth):
  sherpa-onnx CPU, int8 encoder (what ran)    ~330 ms    WER 17.1 %
  sherpa-onnx CUDA, int8 encoder              1480 ms    (the quantized ops bounce between CPU and GPU)
  sherpa-onnx CUDA / CPU, fp32 encoder         248 ms    WER 17.5 % (its own overhead, not the model)
  this module                                  see below WER 15.4 % = GigaAM's own torch model
sherpa-onnx's GigaAM v3 front end differs from the model's: its text matched GigaAM's torch output
in 24 of 41 phrases, this module in 37 (the rest tiny). The features here are GigaAM's own
FeatureExtractor in numpy (log-mel 64, window 320, hop 160, center=False; max diff 4e-4 to torch).

Speed: the encoder takes 22-35 ms on the GPU (vs 230 ms on 8 CPU threads for 3 s), but onnxruntime's
CUDA session re-plans whenever the input shape differs from the call before (150 ms vs 27 ms), so
every phrase is padded to one shape (PAD_FRAMES) with the true length masking the pad - the text
is the same. The greedy search runs on numpy weights (tools/export_giga_encoder.py writes them
from the same checkpoint as the encoder, GigaAM v3_rnnt be62a7bc...): one matmul projects all the
encoder frames, a step is then a 320x34 product - an ONNX joiner call per frame cost ~0.3 ms.

Recognizer mimics the part of sherpa_onnx.OfflineRecognizer that stt_server uses (create_stream,
decode_stream(s), result.text / tokens / timestamps), so the call sites do not change. Any GPU
failure (no device, out of memory while photolib indexes) decodes that call on the CPU recognizer
instead - the ear never goes deaf for the GPU.
"""
import time

import numpy as np


def log(msg):
    print(time.strftime("%H:%M:%S"), "stt:", msg, flush=True)


SR = 16000
N_FFT = WIN = 320
HOP = 160
N_MELS = 64
FRAME_S = 0.04          # the encoder's frame: 10 ms features subsampled by 4
MAX_SYMBOLS = 10        # per encoder frame, as GigaAM's RNNTGreedyDecoding
PAD_FRAMES = 1500       # 15 s of features: every phrase up to that runs in one shape (24 ms; 2000 = 35 ms)
PAD_STEP = 500          # longer ones: whole 5 s steps
PAD_VALUE = float(np.log(1e-9))


def _mel_fbank():
    """torchaudio.functional.melscale_fbanks(161, 0, 8000, 64, 16000, norm=None, mel_scale="htk")."""
    freqs = np.linspace(0, SR / 2, N_FFT // 2 + 1)
    mel = lambda f: 2595.0 * np.log10(1.0 + f / 700.0)
    m = np.linspace(mel(0.0), mel(SR / 2), N_MELS + 2)
    f = 700.0 * (10 ** (m / 2595.0) - 1.0)
    diff = f[1:] - f[:-1]
    slopes = f[None, :] - freqs[:, None]
    down = -slopes[:, :-2] / diff[:-1]
    up = slopes[:, 2:] / diff[1:]
    return np.maximum(0.0, np.minimum(down, up)).astype(np.float32)        # (161, 64)


_FB = _mel_fbank()
_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(WIN) / WIN)).astype(np.float32)   # torch.hann_window (periodic)


def features(audio):
    """GigaAM's FeatureExtractor: log-mel, power 2, center=False -> (64, frames) float32."""
    a = np.asarray(audio, np.float32)
    if len(a) < WIN:
        a = np.pad(a, (0, WIN - len(a)))
    n = (len(a) - WIN) // HOP + 1
    idx = np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]
    spec = np.abs(np.fft.rfft(a[idx] * _WINDOW, n=N_FFT)) ** 2
    return np.log(np.clip(spec.astype(np.float32) @ _FB, 1e-9, 1e9)).T.copy()


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-x))


class Result:
    def __init__(self, text="", tokens=(), timestamps=()):
        self.text, self.tokens, self.timestamps = text, list(tokens), list(timestamps)


class Stream:
    def __init__(self):
        self.audio = np.zeros(0, np.float32)
        self.result = Result()

    def accept_waveform(self, sr, samples):
        a = np.asarray(samples, np.float32)
        if sr != SR:
            a = np.interp(np.linspace(0, len(a) - 1, int(len(a) * SR / sr)), np.arange(len(a)), a).astype(np.float32)
        self.audio = np.concatenate([self.audio, a])

    def input_finished(self):
        pass


class Model:
    """The encoder on CUDA (raises if CUDA is not there), the head in numpy."""

    def __init__(self, model_dir, encoder="encoder.fp32.onnx", head="rnnt_head.npz", device_id=0):
        import onnxruntime as ort
        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()      # CUDA / cuDNN from the nvidia-* pip wheels of onnxruntime-gpu[cuda,cudnn]
        o = ort.SessionOptions()
        o.log_severity_level = 3
        # kSameAsRequested: the arena does not double itself - the card is shared with photolib and the router
        cuda = ("CUDAExecutionProvider", {"device_id": device_id, "arena_extend_strategy": "kSameAsRequested"})
        self.enc = ort.InferenceSession(f"{model_dir}/{encoder}", o, providers=[cuda, "CPUExecutionProvider"])
        if self.enc.get_providers()[0] != "CUDAExecutionProvider":
            raise RuntimeError(f"no CUDA for the encoder: {self.enc.get_providers()}")
        h = np.load(f"{model_dir}/{head}")
        self.embed, self.blank = h["embed"], int(h["blank"])
        self.w_ih, self.w_hh, self.b = h["w_ih"], h["w_hh"], h["b"]
        self.enc_w, self.enc_b = h["enc_w"], h["enc_b"]
        self.pred_w, self.pred_b = h["pred_w"], h["pred_b"]
        self.out_w, self.out_b = h["out_w"], h["out_b"]
        self.vocab = [str(v) for v in h["vocab"]]
        self.hidden = self.w_hh.shape[1]

    def _step(self, token, h, c):
        """One LSTM step (torch gate order i, f, g, o) -> the joint's projection of its output, h, c."""
        z = self.w_ih @ self.embed[token] + self.w_hh @ h + self.b
        i, f, g, o = np.split(z, 4)
        c = _sigmoid(f) * c + _sigmoid(i) * np.tanh(g)
        h = _sigmoid(o) * np.tanh(c)
        return self.pred_w @ h + self.pred_b, h, c

    def decode(self, audio):
        x = features(audio)
        n = x.shape[1]
        size = PAD_FRAMES if n <= PAD_FRAMES else -(-n // PAD_STEP) * PAD_STEP
        x = np.pad(x, ((0, 0), (0, size - n)), constant_values=PAD_VALUE)[None]
        enc, enc_len = self.enc.run(None, {"audio_signal": x, "length": np.array([n], np.int64)})
        proj = enc[0, :, :int(enc_len[0])].T @ self.enc_w.T + self.enc_b           # (frames, 320)
        h = c = np.zeros(self.hidden, np.float32)
        p, h, c = self._step(self.blank, h, c)          # blank's embedding is zero: GigaAM starts with zeros
        tokens, times = [], []
        for t in range(proj.shape[0]):
            for _ in range(MAX_SYMBOLS):
                y = int(np.argmax(self.out_w @ np.maximum(proj[t] + p, 0.0) + self.out_b))
                if y == self.blank:
                    break
                tokens.append(y)
                times.append(round(t * FRAME_S, 2))
                p, h, c = self._step(y, h, c)
        letters = [self.vocab[i] for i in tokens]
        return Result("".join(letters).strip(), letters, times)


class Recognizer:
    """GPU first; a failed call goes to the CPU recognizer (made on the first failure, kept)."""

    def __init__(self, model_dir, make_cpu, encoder="encoder.fp32.onnx"):
        self.make_cpu = make_cpu
        self.cpu = None
        self.gpu = None
        self.last_err = 0.0
        try:
            self.gpu = Model(model_dir, encoder)
            self.gpu.decode(np.zeros(SR, np.float32))   # load the kernels and plan the shape now, not on a phrase
            log(f"GigaAM encoder on the GPU ({encoder})")
        except Exception as e:
            log(f"GPU encoder unavailable, CPU only: {e}")
            self.gpu = None

    def create_stream(self):
        return Stream()

    def _cpu(self):
        if self.cpu is None:
            self.cpu = self.make_cpu()
        return self.cpu

    def decode_streams(self, streams):
        if self.gpu is not None:
            try:
                for s in streams:
                    s.result = self.gpu.decode(s.audio)
                return
            except Exception as e:
                if time.time() - self.last_err > 60:
                    log(f"GPU decode failed, this call on the CPU: {e}")
                self.last_err = time.time()
        rec = self._cpu()
        cs = []
        for s in streams:
            c = rec.create_stream()
            c.accept_waveform(SR, s.audio)
            cs.append(c)
        rec.decode_streams(cs)
        for s, c in zip(streams, cs):
            r = c.result
            s.result = Result(r.text, r.tokens, r.timestamps)

    def decode_stream(self, s):
        self.decode_streams([s])
