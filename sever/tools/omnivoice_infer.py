from __future__ import annotations

import argparse
import logging
import time

import soundfile as sf
import torch

from omnivoice.models.omnivoice import OmniVoice


def _best_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def main() -> None:
    parser = argparse.ArgumentParser(description="Sever OmniVoice inference runner")
    parser.add_argument("--model", default="k2-fsa/OmniVoice")
    parser.add_argument("--text", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--ref_audio", required=True)
    parser.add_argument("--ref_text", required=True)
    parser.add_argument("--language", default=None)
    parser.add_argument("--device", default=None)
    parser.add_argument("--num_step", type=int, default=16)
    parser.add_argument("--guidance_scale", type=float, default=2.0)
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    start = time.perf_counter()
    device = args.device or _best_device()
    logging.info("omnivoice_infer: loading %s on %s", args.model, device)
    model = OmniVoice.from_pretrained(args.model, device_map=device, dtype=torch.float16)
    load_done = time.perf_counter()
    audios = model.generate(
        text=args.text,
        language=args.language,
        ref_audio=args.ref_audio,
        ref_text=args.ref_text,
        num_step=args.num_step,
        guidance_scale=args.guidance_scale,
        speed=args.speed,
        denoise=True,
        postprocess_output=True,
    )
    infer_done = time.perf_counter()
    audio = audios[0].detach().cpu()
    if audio.ndim == 2:
        audio = audio.squeeze(0)
    sf.write(args.output, audio.numpy(), int(model.sampling_rate))
    logging.info(
        "omnivoice_infer: wrote %s in %.2fs (load %.2fs, infer %.2fs)",
        args.output,
        time.perf_counter() - start,
        load_done - start,
        infer_done - load_done,
    )


if __name__ == "__main__":
    main()
