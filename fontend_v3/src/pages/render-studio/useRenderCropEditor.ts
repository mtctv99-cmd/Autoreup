import { useState, useCallback } from "react";

interface CropRegion {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface CropHandlers {
  onCropStart: (e: React.PointerEvent) => void;
  onCropMove: (e: React.PointerEvent) => void;
  onCropEnd: (e: React.PointerEvent) => void;
}

function useRenderCropEditor(): { crop: CropRegion | null; handlers: CropHandlers } {
  const [crop] = useState<CropRegion | null>(null);

  const onCropStart = useCallback((_e: React.PointerEvent) => {
    // placeholder
  }, []);

  const onCropMove = useCallback((_e: React.PointerEvent) => {
    // placeholder
  }, []);

  const onCropEnd = useCallback((_e: React.PointerEvent) => {
    // placeholder
  }, []);

  return {
    crop,
    handlers: { onCropStart, onCropMove, onCropEnd },
  };
}

export { useRenderCropEditor };
export type { CropRegion, CropHandlers };
