#!/usr/bin/env python3
"""Export GigaAM v3 RNNT for services/stt/giga_gpu.py: the encoder in fp32 ONNX (it runs on the GPU)
and the prediction network + joint as plain numpy weights (they run on the CPU, a step in microseconds).

Run once in a throwaway container with torch (CPU) and GigaAM, then copy both files next to the
k2-fsa model (decoder.onnx / joiner.onnx / tokens.txt stay there for the CPU fallback):

    pip install torch --index-url https://download.pytorch.org/whl/cpu
    pip install onnx "git+https://github.com/salute-developers/GigaAM.git@main"
    python export_giga_encoder.py        # -> encoder.fp32.onnx, rnnt_head.npz

Based on k2-fsa sherpa-onnx scripts/nemo/GigaAM/export-onnx-rnnt-v3.py (its int8 step skipped:
the quantized encoder runs slower on CUDA than on the CPU, 2026-12-05).
"""
import gigaam
import numpy as np
import onnx
from gigaam.utils import onnx_converter

META = {"vocab_size": 33, "pred_rnn_layers": 1, "pred_hidden": 320, "normalize_type": "",
        "subsampling_factor": 4, "model_type": "EncDecRNNTBPEModel", "version": "3",
        "model_author": "https://github.com/salute-developers/GigaAM",
        "license": "https://github.com/salute-developers/GigaAM/blob/main/LICENSE",
        "language": "Russian", "comment": "v3", "is_giga_am": 1}

m = gigaam.load_model("v3_rnnt", device="cpu")
print("checkpoint", m.cfg.get("hashes"))        # k2-fsa's int8 came from be62a7bc46de1311ec288d3bf8ee2818

onnx_converter(model_name="v3_rnnt_encoder", out_dir=".", module=m.encoder, dynamic_axes=m.encoder.dynamic_axes())
model = onnx.load("v3_rnnt_encoder.onnx")
del model.metadata_props[:]
for k, v in META.items():
    p = model.metadata_props.add()
    p.key, p.value = k, str(v)
onnx.save(model, "encoder.fp32.onnx")

dec, joint = m.head.decoder, m.head.joint
assert dec.lstm.num_layers == 1
w = lambda t: t.detach().cpu().numpy().astype(np.float32)
np.savez("rnnt_head.npz",
         embed=w(dec.embed.weight), blank=np.int64(dec.blank_id),
         w_ih=w(dec.lstm.weight_ih_l0), w_hh=w(dec.lstm.weight_hh_l0),
         b=w(dec.lstm.bias_ih_l0 + dec.lstm.bias_hh_l0),
         enc_w=w(joint.enc.weight), enc_b=w(joint.enc.bias),
         pred_w=w(joint.pred.weight), pred_b=w(joint.pred.bias),
         out_w=w(joint.joint_net[1].weight), out_b=w(joint.joint_net[1].bias),
         vocab=np.array(m.cfg["decoding"]["vocabulary"]))
print("saved encoder.fp32.onnx, rnnt_head.npz")
