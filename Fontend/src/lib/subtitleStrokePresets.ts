export type StrokePresetId = 'none' | 'thin' | 'medium' | 'thick';

type PresetSpec = {
  id: StrokePresetId;
  label: string;
  ratio: number;
};

export const STROKE_PRESETS: readonly PresetSpec[] = [
  { id: 'none', label: 'None', ratio: 0 },
  { id: 'thin', label: 'Thin', ratio: 0.05 },
  { id: 'medium', label: 'Medium', ratio: 0.1 },
  { id: 'thick', label: 'Thick', ratio: 0.15 },
] as const;

export function strokePresetPx(preset: StrokePresetId, fontSize: number): number {
  if (preset === 'none') return 0;
  const spec = STROKE_PRESETS.find((p) => p.id === preset);
  if (!spec) return 0;
  return Math.round(fontSize * spec.ratio);
}

export function activeStrokePreset(
  outlineWidth: number,
  fontSize: number,
): StrokePresetId | null {
  if (outlineWidth < 0) return null;
  if (outlineWidth === 0) return 'none';
  // Pick preset whose target px is closest to outlineWidth.
  // Iterate from largest ratio to smallest so ties prefer the heavier preset.
  let best: { id: StrokePresetId; dist: number } | null = null;
  for (let i = STROKE_PRESETS.length - 1; i >= 0; i--) {
    const preset = STROKE_PRESETS[i];
    if (preset.id === 'none') continue;
    const target = strokePresetPx(preset.id, fontSize);
    const dist = Math.abs(outlineWidth - target);
    if (best === null || dist < best.dist) {
      best = { id: preset.id, dist };
    }
  }
  if (best && best.dist <= 1) return best.id;
  return null;
}
