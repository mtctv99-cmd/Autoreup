"""Bounded diagnostic raw audio independent of ephemeral job folders."""
from pathlib import Path
import hashlib
import json
from sever.config.static import get_raw_audio_directory
import time


def preserve_raw_audio(audio_path: str, *, root=None, max_bytes=512 * 1024 * 1024,
                       max_age_seconds=7 * 86400) -> str:
    source = Path(audio_path)
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    store = Path(root) if root is not None else get_raw_audio_directory()
    store.mkdir(parents=True, exist_ok=True)
    raw = store / (digest + '.mp3')
    # Exclusive creation prevents overwriting an existing diagnostic capture.
    try:
        with raw.open('xb') as out:
            out.write(data)
    except FileExistsError:
        if hashlib.sha256(raw.read_bytes()).hexdigest() != digest:
            raise RuntimeError('raw audio integrity mismatch')
    # Refresh retention when identical bytes are captured again.
    raw.touch()
    source.with_suffix('.provenance.json').write_text(json.dumps({
        'raw_path': str(raw), 'raw_sha256': digest, 'processed_path': str(source),
        'head_trim_ms': 0, 'tail_trim_ms': 0, 'policy': 'preserve_onset_v1'
    }), encoding='utf-8')
    cleanup_raw_audio(store, active_paths={raw}, max_bytes=max_bytes,
                      max_age_seconds=max_age_seconds)
    return str(raw)


def cleanup_raw_audio(root, *, active_paths=(), max_bytes=512 * 1024 * 1024,
                      max_age_seconds=7 * 86400):
    protected = {Path(p).resolve() for p in active_paths}
    now = time.time()
    entries = sorted(((p.stat().st_mtime, p.stat().st_size, p)
                      for p in Path(root).glob('*.mp3') if p.is_file()), key=lambda x: x[0])
    total = sum(size for _, size, _ in entries)
    for modified, size, path in entries:
        # Recent captures may still be in QC in another worker/process.
        review = path.with_suffix('.review.json')
        review_protected = review.exists() and now - review.stat().st_mtime < max_age_seconds
        if path.resolve() in protected or now - modified < 3600 or review_protected:
            continue
        if now - modified > max_age_seconds or total > max_bytes:
            try:
                path.unlink()
                review.unlink(missing_ok=True)
                total -= size
            except FileNotFoundError:
                pass


def retain_failed_audio(raw_path: str, reason: str) -> None:
    """Keep review evidence for the normal seven-day diagnostic retention window.

    Protected review captures make the byte budget soft during that window.
    Cleanup expires them on subsequent captures after the retention window.
    """
    raw = Path(raw_path)
    if raw.is_file():
        raw.with_suffix('.review.json').write_text(json.dumps({"reason": str(reason),
            "raw_sha256": raw.stem, "retention_seconds": 7 * 86400}), encoding='utf-8')
