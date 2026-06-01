import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { RenderProfile } from '../../lib/renderStudio';

type PreviewVideoMeta = {
  durationSec: number;
  fileName: string;
  w: number;
  h: number;
} | null;

type OutputPx = { w: number; h: number; label: string; aspect: string };

type CropEditorArgs = {
  editingRenderProfile: RenderProfile | null;
  setEditingRenderProfile: React.Dispatch<React.SetStateAction<RenderProfile | null>>;
  previewVideoMeta: PreviewVideoMeta;
  previewOutputPx: OutputPx;
  loading: boolean;
};

/*
  Encapsulates the interactive crop-region editor: geometry math, pointer-drag
  handling, and derived preview styles. Extracted from RenderStudioEditorPage to
  keep that component focused on layout/orchestration.
*/
export function useRenderCropEditor({
  editingRenderProfile,
  setEditingRenderProfile,
  previewVideoMeta,
  previewOutputPx,
  loading,
}: CropEditorArgs) {
  const previewFrameRef = useRef<HTMLDivElement>(null);
  const [previewBox, setPreviewBox] = useState({ w: 320, h: 180 });

  const cropPreviewInfo = useMemo(() => {
    if (!editingRenderProfile) {
      return { enabled: false, label: 'Crop preview: auto', note: 'Overlays use full output scale' };
    }
    const { crop_w, crop_h, crop_x, crop_y } = editingRenderProfile.video;
    const enabled = Boolean(crop_w && crop_h && crop_w > 0 && crop_h > 0);
    if (!enabled) {
      return { enabled: false, label: 'Crop preview: auto', note: 'Overlays use full output scale' };
    }
    return {
      enabled: true,
      label: `Crop preview: ${crop_w}×${crop_h} @ ${crop_x ?? 0},${crop_y ?? 0}`,
      note: 'Overlays use post-crop output scale',
    };
  }, [editingRenderProfile]);

  const previewFrameImageStyle = useMemo((): React.CSSProperties => {
    if (!editingRenderProfile || !previewVideoMeta || !cropPreviewInfo.enabled) {
      return { height: '100%', left: '50%', objectFit: 'contain', top: '50%', transform: 'translate(-50%, -50%)', width: '100%' };
    }
    const { crop_w, crop_h, crop_x, crop_y } = editingRenderProfile.video;
    const sw = previewVideoMeta.w;
    const sh = previewVideoMeta.h;
    if (!crop_w || !crop_h || sw <= 0 || sh <= 0) {
      return { height: '100%', left: '50%', objectFit: 'contain', top: '50%', transform: 'translate(-50%, -50%)', width: '100%' };
    }
    return {
      height: `${(sh / crop_h) * 100}%`,
      left: `${-(((crop_x ?? 0) / sw) * (sw / crop_w) * 100)}%`,
      maxWidth: 'none',
      objectFit: 'fill',
      top: `${-(((crop_y ?? 0) / sh) * (sh / crop_h) * 100)}%`,
      width: `${(sw / crop_w) * 100}%`,
    };
  }, [cropPreviewInfo.enabled, editingRenderProfile, previewVideoMeta]);

  const clampCropRect = useCallback((rect: { x: number; y: number; w: number; h: number }, sourceW: number, sourceH: number) => {
    const minSize = 24;
    const w = Math.max(minSize, Math.min(Math.round(rect.w), sourceW));
    const h = Math.max(minSize, Math.min(Math.round(rect.h), sourceH));
    const x = Math.max(0, Math.min(Math.round(rect.x), sourceW - w));
    const y = Math.max(0, Math.min(Math.round(rect.y), sourceH - h));
    return { x, y, w, h };
  }, []);

  const updateCropRect = useCallback((rect: { x: number; y: number; w: number; h: number }, sourceW: number, sourceH: number) => {
    const next = clampCropRect(rect, sourceW, sourceH);
    setEditingRenderProfile((current) => current ? {
      ...current,
      video: {
        ...current.video,
        crop_w: next.w,
        crop_h: next.h,
        crop_x: next.x,
        crop_y: next.y,
      },
    } : current);
  }, [clampCropRect, setEditingRenderProfile]);

  const cropEditorGeometry = useMemo(() => {
    if (!editingRenderProfile) {
      return null;
    }
    const sourceW = previewVideoMeta?.w || editingRenderProfile.video.crop_w || previewOutputPx.w;
    const sourceH = previewVideoMeta?.h || editingRenderProfile.video.crop_h || previewOutputPx.h;
    if (sourceW <= 0 || sourceH <= 0) {
      return null;
    }
    const cropW = editingRenderProfile.video.crop_w || sourceW;
    const cropH = editingRenderProfile.video.crop_h || sourceH;
    const cropX = editingRenderProfile.video.crop_x ?? Math.max(0, Math.round((sourceW - cropW) / 2));
    const cropY = editingRenderProfile.video.crop_y ?? Math.max(0, Math.round((sourceH - cropH) / 2));
    const crop = clampCropRect({ x: cropX, y: cropY, w: cropW, h: cropH }, sourceW, sourceH);
    return {
      sourceW,
      sourceH,
      crop,
      boxStyle: {
        left: `${(crop.x / sourceW) * 100}%`,
        top: `${(crop.y / sourceH) * 100}%`,
        width: `${(crop.w / sourceW) * 100}%`,
        height: `${(crop.h / sourceH) * 100}%`,
      } satisfies React.CSSProperties,
    };
  }, [clampCropRect, editingRenderProfile, previewOutputPx.h, previewOutputPx.w, previewVideoMeta]);

  const getCropEditorImageRect = useCallback((frameRect: DOMRect, sourceW: number, sourceH: number) => {
    const frameAspect = frameRect.width / frameRect.height;
    const sourceAspect = sourceW / sourceH;
    if (sourceAspect > frameAspect) {
      const imageH = frameRect.width / sourceAspect;
      return { left: frameRect.left, top: frameRect.top + (frameRect.height - imageH) / 2, width: frameRect.width, height: imageH };
    }
    const imageW = frameRect.height * sourceAspect;
    return { left: frameRect.left + (frameRect.width - imageW) / 2, top: frameRect.top, width: imageW, height: frameRect.height };
  }, []);

  const cropEditorImageStyle = useMemo((): React.CSSProperties => {
    if (!cropEditorGeometry) {
      return {};
    }
    const frameAspect = previewBox.w / previewBox.h;
    const sourceAspect = cropEditorGeometry.sourceW / cropEditorGeometry.sourceH;
    if (sourceAspect > frameAspect) {
      const height = (frameAspect / sourceAspect) * 100;
      return { height: `${height}%`, left: 0, top: `${(100 - height) / 2}%`, width: '100%' };
    }
    const width = (sourceAspect / frameAspect) * 100;
    return { height: '100%', left: `${(100 - width) / 2}%`, top: 0, width: `${width}%` };
  }, [cropEditorGeometry, previewBox.h, previewBox.w]);

  const cropEditorBoxStyle = useMemo((): React.CSSProperties => {
    if (!cropEditorGeometry) {
      return {};
    }
    return {
      ...cropEditorImageStyle,
      overflow: 'visible',
      pointerEvents: 'none',
    };
  }, [cropEditorGeometry, cropEditorImageStyle]);

  const cropEditorFrameRef = useRef<HTMLDivElement | null>(null);
  const cropDragRef = useRef<null | {
    mode: 'move' | 'tl' | 'tr' | 'bl' | 'br';
    startX: number;
    startY: number;
    startCrop: { x: number; y: number; w: number; h: number };
  }>(null);

  const getCropEditorPoint = useCallback((clientX: number, clientY: number) => {
    const frameRect = cropEditorFrameRef.current?.getBoundingClientRect();
    if (!frameRect || !cropEditorGeometry) {
      return null;
    }
    const imageRect = getCropEditorImageRect(frameRect, cropEditorGeometry.sourceW, cropEditorGeometry.sourceH);
    return {
      x: Math.max(0, Math.min(cropEditorGeometry.sourceW, ((clientX - imageRect.left) / imageRect.width) * cropEditorGeometry.sourceW)),
      y: Math.max(0, Math.min(cropEditorGeometry.sourceH, ((clientY - imageRect.top) / imageRect.height) * cropEditorGeometry.sourceH)),
    };
  }, [cropEditorGeometry, getCropEditorImageRect]);

  const moveCropDragTo = useCallback((clientX: number, clientY: number) => {
    const drag = cropDragRef.current;
    if (!drag || !cropEditorGeometry) {
      return;
    }
    const point = getCropEditorPoint(clientX, clientY);
    if (!point) {
      return;
    }
    const dx = point.x - drag.startX;
    const dy = point.y - drag.startY;
    const c = drag.startCrop;
    const minSize = 24;
    const right = c.x + c.w;
    const bottom = c.y + c.h;
    const next = drag.mode === 'move'
      ? { ...c, x: c.x + dx, y: c.y + dy }
      : drag.mode === 'tl'
        ? (() => {
            const x = Math.min(Math.max(0, c.x + dx), right - minSize);
            const y = Math.min(Math.max(0, c.y + dy), bottom - minSize);
            return { x, y, w: right - x, h: bottom - y };
          })()
        : drag.mode === 'tr'
          ? (() => {
              const x2 = Math.max(Math.min(cropEditorGeometry.sourceW, right + dx), c.x + minSize);
              const y = Math.min(Math.max(0, c.y + dy), bottom - minSize);
              return { x: c.x, y, w: x2 - c.x, h: bottom - y };
            })()
          : drag.mode === 'bl'
            ? (() => {
                const x = Math.min(Math.max(0, c.x + dx), right - minSize);
                const y2 = Math.max(Math.min(cropEditorGeometry.sourceH, bottom + dy), c.y + minSize);
                return { x, y: c.y, w: right - x, h: y2 - c.y };
              })()
            : (() => {
                const x2 = Math.max(Math.min(cropEditorGeometry.sourceW, right + dx), c.x + minSize);
                const y2 = Math.max(Math.min(cropEditorGeometry.sourceH, bottom + dy), c.y + minSize);
                return { x: c.x, y: c.y, w: x2 - c.x, h: y2 - c.y };
              })();
    updateCropRect(next, cropEditorGeometry.sourceW, cropEditorGeometry.sourceH);
  }, [cropEditorGeometry, getCropEditorPoint, updateCropRect]);

  const stopCropDrag = useCallback(() => {
    cropDragRef.current = null;
  }, []);

  useEffect(() => {
    const handleMove = (event: PointerEvent) => {
      if (!cropDragRef.current) {
        return;
      }
      event.preventDefault();
      moveCropDragTo(event.clientX, event.clientY);
    };
    const handleStop = () => stopCropDrag();
    window.addEventListener('pointermove', handleMove);
    window.addEventListener('pointerup', handleStop);
    window.addEventListener('pointercancel', handleStop);
    return () => {
      window.removeEventListener('pointermove', handleMove);
      window.removeEventListener('pointerup', handleStop);
      window.removeEventListener('pointercancel', handleStop);
    };
  }, [moveCropDragTo, stopCropDrag]);

  const startCropDrag = useCallback((mode: 'move' | 'tl' | 'tr' | 'bl' | 'br') => (event: React.PointerEvent<HTMLElement>) => {
    if (!cropEditorGeometry) {
      return;
    }
    const point = getCropEditorPoint(event.clientX, event.clientY);
    if (!point) {
      return;
    }
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    cropDragRef.current = { mode, startX: point.x, startY: point.y, startCrop: cropEditorGeometry.crop };
  }, [cropEditorGeometry, getCropEditorPoint]);

  const moveCropDrag = useCallback((event: React.PointerEvent<HTMLElement>) => {
    moveCropDragTo(event.clientX, event.clientY);
  }, [moveCropDragTo]);

  const previewExpanded = false;

  useEffect(() => {
    const el = previewFrameRef.current;
    if (!el) {
      return;
    }
    const ro = new ResizeObserver((entries) => {
      const cr = entries[0]?.contentRect;
      if (cr && cr.width > 0 && cr.height > 0) {
        setPreviewBox({ w: cr.width, h: cr.height });
      }
    });
    ro.observe(el);
    setPreviewBox({ w: el.clientWidth, h: el.clientHeight });
    return () => ro.disconnect();
  }, [loading, previewExpanded]);

  return {
    previewFrameRef,
    previewBox,
    cropPreviewInfo,
    previewFrameImageStyle,
    updateCropRect,
    cropEditorGeometry,
    cropEditorImageStyle,
    cropEditorBoxStyle,
    cropEditorFrameRef,
    startCropDrag,
    moveCropDrag,
    stopCropDrag,
  };
}
