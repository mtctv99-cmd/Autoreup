/**
 * Trích một khung hình từ file video (chạy trong trình duyệt, không upload server).
 */

export type ExtractVideoFrameResult = {
  dataUrl: string;
  durationSec: number;
  videoWidth: number;
  videoHeight: number;
};

/**
 * @param timeSeconds - Thời điểm (giây) để cắt frame; tự clamp trong [0, duration).
 */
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
      const onErr = () => reject(new Error('Không đọc được file video (codec hoặc định dạng không hỗ trợ).'));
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
        reject(new Error('Timeout khi tua video — thử file ngắn hơn hoặc định dạng MP4 (H.264).'));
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
      throw new Error('Video không có kích thước hợp lệ.');
    }

    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      throw new Error('Trình duyệt không hỗ trợ Canvas.');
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
