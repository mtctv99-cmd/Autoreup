/**
 * Extract single frame from video file (browser-side, no upload).
 */

export type ExtractVideoFrameResult = {
  dataUrl: string;
  durationSec: number;
  videoWidth: number;
  videoHeight: number;
};

export async function extractVideoFrameFromFile(
  file: File,
  timeSeconds: number
): Promise<ExtractVideoFrameResult> {
  const objectUrl = URL.createObjectURL(file);
  const video = document.createElement('video');
  video.muted = true;
  video.playsInline = true;
  video.setAttribute('playsinline', '');
  video.setAttribute('webkit-playsinline', '');
  video.preload = 'auto';
  video.src = objectUrl;

  const cleanup = () => {
    URL.revokeObjectURL(objectUrl);
    video.removeAttribute('src');
    video.load();
  };

  try {
    await new Promise<void>((resolve, reject) => {
      const onErr = () => reject(new Error('Cannot read video file (codec or format not supported).'));
      video.onerror = onErr;
      video.onloadedmetadata = () => resolve();
    });

    const rawDur = video.duration;
    const dur = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : 0;
    const target =
      dur > 0
        ? Math.min(Math.max(0, timeSeconds), Math.max(0.04, dur - 0.04))
        : Math.min(Math.max(0, timeSeconds), 60);

    await new Promise<void>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        video.removeEventListener('seeked', onSeeked);
        reject(new Error('Timeout when seeking video -- try shorter file or MP4 (H.264).'));
      }, 20000);

      const onSeeked = () => {
        window.clearTimeout(timer);
        video.removeEventListener('seeked', onSeeked);
        resolve();
      };

      video.addEventListener('seeked', onSeeked);
      video.currentTime = target;
    });

    const w = video.videoWidth;
    const h = video.videoHeight;
    if (!w || !h) {
      throw new Error('Video has no valid dimensions.');
    }

    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      throw new Error('Browser does not support Canvas.');
    }
    ctx.drawImage(video, 0, 0);
    const dataUrl = canvas.toDataURL('image/jpeg', 0.88);

    return {
      dataUrl,
      durationSec: dur,
      videoWidth: w,
      videoHeight: h,
    };
  } finally {
    cleanup();
  }
}
