#!/usr/bin/env python3
"""Export GigaAM v4 RNNT for services/stt/giga_gpu.py: the encoder in fp16 ONNX (it runs on the GPU) and
the raw head's prediction network + joint as plain numpy weights (they run on the CPU, a step in microseconds).

Run once in a venv with torch (CPU); the model's folder is a download of huggingface.co/ai-sage/GigaAM-v4,
revision rnnt (9fe3ebf50c9e0cce5eed60d546938632238b6a96), or a fine-tuned copy of it:

    pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
    pip install "transformers<5" onnx onnxruntime hydra-core omegaconf sentencepiece soundfile tqdm
    python export_giga_encoder.py <model dir> <out dir>     # -> encoder.fp16.onnx, rnnt_head.npz

The files go to the hub's models/giga4-rnnt. The model's own fp16 export does not run on a CPU; onnxruntime's
converter does it, with the normalisations kept in fp32 (the text equals fp32's in 115 of 116 phrases, 2026-12-13).
v3's export (encoder.fp32.onnx, letters, enc_w / enc_b in the head) is in git before that date.
"""
import os
import sys
import tempfile

import numpy as np
import onnx
from onnxruntime.transformers.float16 import convert_float_to_float16
from transformers import AutoModel

src, out = sys.argv[1:3]
os.makedirs(out, exist_ok=True)
hf = AutoModel.from_pretrained(src, trust_remote_code=True).eval().float()
m = hf.model
with tempfile.TemporaryDirectory() as tmp:
    hf.to_onnx(tmp)         # rnnt_encoder.onnx: its output head_outputs = the joint's projection, per head
    enc = onnx.load(f"{tmp}/rnnt_encoder.onnx")
enc = convert_float_to_float16(enc, keep_io_types=True, op_block_list=[
    "Range", "Cos", "Sin", "ReduceSum", "ReduceMean", "Pow", "Sqrt", "Reciprocal", "Div", "Log", "Exp"])
onnx.save(enc, f"{out}/encoder.fp16.onnx")

head = m.heads["raw"]
dec, joint, tok = head.decoder, head.joint, m.decodings["raw"].tokenizer
assert dec.lstm.num_layers == 1
w = lambda t: t.detach().cpu().numpy().astype(np.float32)
blank, embed = int(dec.blank_id), w(dec.embed.weight)
if len(embed) <= blank:
    embed = np.vstack([embed, np.zeros((blank + 1 - len(embed), embed.shape[1]), np.float32)])
embed[blank] = 0            # GigaAM starts the prediction network with zeros
np.savez(f"{out}/rnnt_head.npz", head=np.int64(list(m.heads).index("raw")),
         embed=embed, blank=np.int64(blank),
         w_ih=w(dec.lstm.weight_ih_l0), w_hh=w(dec.lstm.weight_hh_l0), b=w(dec.lstm.bias_ih_l0 + dec.lstm.bias_hh_l0),
         pred_w=w(joint.pred.weight), pred_b=w(joint.pred.bias),
         out_w=w(joint.joint_net[1].weight), out_b=w(joint.joint_net[1].bias),
         vocab=np.array([tok.id_to_str(i) for i in range(len(tok))]))
print("saved", os.listdir(out))
