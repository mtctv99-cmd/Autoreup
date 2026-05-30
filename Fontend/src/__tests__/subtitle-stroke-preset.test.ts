import { describe, it, expect } from 'vitest';
import {
  STROKE_PRESETS,
  strokePresetPx,
  activeStrokePreset,
} from '../lib/subtitleStrokePresets';

describe('strokePresetPx', () => {
  it('returns 0 for "none" regardless of font_size', () => {
    expect(strokePresetPx('none', 24)).toBe(0);
    expect(strokePresetPx('none', 48)).toBe(0);
    expect(strokePresetPx('none', 96)).toBe(0);
  });

  it('returns round(font_size * 0.05) for "thin"', () => {
    expect(strokePresetPx('thin', 24)).toBe(1);
    expect(strokePresetPx('thin', 36)).toBe(2);
    expect(strokePresetPx('thin', 48)).toBe(2);
  });

  it('returns round(font_size * 0.10) for "medium"', () => {
    expect(strokePresetPx('medium', 24)).toBe(2);
    expect(strokePresetPx('medium', 36)).toBe(4);
    expect(strokePresetPx('medium', 48)).toBe(5);
  });

  it('returns round(font_size * 0.15) for "thick"', () => {
    expect(strokePresetPx('thick', 24)).toBe(4);
    expect(strokePresetPx('thick', 36)).toBe(5);
    expect(strokePresetPx('thick', 48)).toBe(7);
  });
});

describe('activeStrokePreset', () => {
  it('returns "none" when outline_width is 0', () => {
    expect(activeStrokePreset(0, 24)).toBe('none');
    expect(activeStrokePreset(0, 48)).toBe('none');
  });

  it('returns matching preset when within ±1 px', () => {
    expect(activeStrokePreset(1, 24)).toBe('thin');
    expect(activeStrokePreset(2, 24)).toBe('medium');
    expect(activeStrokePreset(4, 24)).toBe('thick');
    expect(activeStrokePreset(7, 48)).toBe('thick');
  });

  it('tolerates ±1 px rounding noise', () => {
    expect(activeStrokePreset(3, 24)).toBe('thick');
    expect(activeStrokePreset(5, 48)).toBe('medium');
  });

  it('returns null when no preset matches within ±1 px', () => {
    expect(activeStrokePreset(10, 24)).toBeNull();
    expect(activeStrokePreset(15, 36)).toBeNull();
  });

  it('returns null for negative outline_width', () => {
    expect(activeStrokePreset(-1, 24)).toBeNull();
  });
});

describe('STROKE_PRESETS metadata', () => {
  it('exposes 4 preset keys in display order', () => {
    expect(STROKE_PRESETS.map((p) => p.id)).toEqual([
      'none',
      'thin',
      'medium',
      'thick',
    ]);
  });
});
