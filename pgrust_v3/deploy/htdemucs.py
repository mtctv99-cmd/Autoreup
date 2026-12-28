#!/usr/bin/env python3
"""Offline HTDemucs adapter for PgRust's stereo PCM separation contract."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import wave

CHECKPOINT = '8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4'


def separate(checkpoint, source, output):
    import torch
    from demucs.apply import apply_model
    from demucs.states import load_model

    # The official checkpoint contains a pickled class. Authenticate the exact
    # bytes before deserialization, even when a local file was substituted.
    with checkpoint.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != CHECKPOINT:
            raise ValueError('expected the official HTDemucs 955717e8 checkpoint')
        stream.seek(0)
        model = load_model(torch.load(stream, map_location='cpu', weights_only=False)).eval()
    device = os.environ.get('PGRUST_SEP_DEVICE', 'cpu')
    torch.set_num_threads(4)
    rate = model.samplerate
    keep = [i for i, name in enumerate(model.sources) if name != 'vocals']
    if rate != 44100 or len(keep) != len(model.sources) - 1:
        raise ValueError('unexpected separation model')
    output.mkdir(parents=True, exist_ok=True)
    with wave.open(str(source), 'rb') as reader, torch.inference_mode():
        if (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()) != (2, 2, rate):
            raise ValueError('expected stereo 44100 Hz signed PCM16')
        with wave.open(str(output / 'no_vocals.wav'), 'wb') as writer:
            writer.setparams(reader.getparams())
            # Bound memory for long programs. Supply two seconds of context at
            # block boundaries, trimming it before writing each section.
            for start in range(0, reader.getnframes(), rate * 60):
                left = min(start, rate * 2)
                reader.setpos(start - left)
                raw = bytearray(reader.readframes(left + rate * 62))
                mix = torch.frombuffer(raw, dtype=torch.int16).view(-1, 2).T.float() / 32768
                ref = mix.mean(0)
                mean, std = ref.mean(), ref.std(unbiased=False).clamp_min(1e-6)
                stems = apply_model(model, ((mix - mean) / std)[None], device=device,
                                    shifts=0, overlap=0.25, progress=False)[0]
                background = stems[keep].sum(0) * std + mean
                chunk = background[:, left:left + rate * 60].T
                pcm = (chunk * 32768).round().clamp(-32768, 32767).short()
                writer.writeframesraw(pcm.contiguous().cpu().numpy().tobytes())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkpoint', type=Path)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--htdemucs', action='store_true', required=True)
    args = parser.parse_args()
    separate(args.checkpoint, args.source, args.output)
    print(json.dumps({'ok': True, 'backend': 'htdemucs', 'model_sha256': CHECKPOINT}))
