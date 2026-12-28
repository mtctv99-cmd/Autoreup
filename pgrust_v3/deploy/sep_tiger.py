#!/usr/bin/env python3
"""CUDA TIGER-DnR adapter for PGRUST_SEP_PRESET=tiger-onnx.

Use audiojs/tiger-dnr revision 65072a210374cac07ea2ac30a85a4a0b7c71a652,
Apache-2.0. Distribute its LICENSE and README.md with tiger.int8.onnx.
The model is by Mohan Xu, Kai Li, Guo Chen and Xiaolin Hu, exported by audiojs.
Requires torch CUDA, onnxruntime-gpu, numpy and soundfile. No downloads at runtime.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import numpy as np
import torch
import onnxruntime as ort
import soundfile as sf

SHA256 = '2189859ac7e89cf4d9d284c6f393e737aaa2b3233ed7ee424ad622012bce7bca'
RATE = 44100
STEP = 4 * RATE
WINDOW = 3 * STEP


def separate(model, source, destination):
    started = time.monotonic()
    if hashlib.sha256(model.read_bytes()).hexdigest() != SHA256:
        raise ValueError('TIGER-DnR checkpoint SHA-256 mismatch')
    device = int(os.environ.get('PGRUST_SEP_DEVICE', '0'))
    if not 0 <= device < torch.cuda.device_count() or 'CUDAExecutionProvider' not in ort.get_available_providers():
        raise RuntimeError('TIGER-DnR requires a CUDA device and onnxruntime-gpu')
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.log_severity_level = 3
    session = ort.InferenceSession(str(model), sess_options=opts, providers=[
        ('CUDAExecutionProvider', {'device_id': device, 'cudnn_conv_algo_search': 'HEURISTIC'})])
    session.disable_fallback()
    if session.get_providers()[0] != 'CUDAExecutionProvider':
        raise RuntimeError('CUDA initialization failed')
    hann = torch.hann_window(2048)
    count = 0
    torch.set_num_threads(2)
    destination.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(source) as src, sf.SoundFile(destination / 'no_vocals.wav', 'w',
            RATE, 2, subtype='FLOAT') as dst:
        if src.samplerate != RATE or src.channels != 2 or not len(src):
            raise ValueError('expected nonempty stereo 44100 Hz WAV')
        # The reference model takes 12 s mono windows, at 4 s intervals.
        # Average exactly three predictions per sample, streaming in bounded RAM.
        mixed = np.zeros((WINDOW, 2), dtype=np.float32)
        added = np.zeros_like(mixed)
        for start in range(-2 * STEP, len(src), STEP):
            mixed[:-STEP] = mixed[STEP:]
            mixed[-STEP:] = src.read(STEP, dtype='float32', fill_value=0)
            for ch in range(2):
                if ch == 1 and np.array_equal(mixed[:, 0], mixed[:, 1]):
                    added[:, ch] += audio
                    continue
                spec = torch.stft(torch.from_numpy(mixed[:, ch]), 2048, 512,
                                  window=hann, return_complex=True)
                x = torch.view_as_real(spec).permute(2, 0, 1).unsqueeze(0).contiguous()
                stems = session.run(['stems_spec'], {'mix_spec': x.numpy()})[0][0]
                count += 1
                bg = torch.from_numpy(stems[2:4] + stems[4:6])
                audio = torch.istft(torch.complex(bg[0], bg[1]), 2048, 512,
                                    window=hann, length=WINDOW).numpy()
                if not np.isfinite(audio).all():
                    raise ValueError('TIGER-DnR produced invalid samples')
                added[:, ch] += audio
            if start >= 0:
                dst.write(added[:min(STEP, len(src) - start)] / 3)
            added[:-STEP] = added[STEP:]
            added[-STEP:] = 0
    print(json.dumps(dict(ok=True, engine='tiger-onnx', gpu=device, inferences=count,
                          elapsed_ms=round((time.monotonic() - started) * 1000))))


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[4] != '--tiger-onnx':
        sys.exit('usage: sep_tiger.py tiger.int8.onnx input.wav outdir --tiger-onnx')
    separate(*map(Path, sys.argv[1:4]))
