/**
 * Frontend API Client Tests
 * Tests for api.ts utility functions
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { toVietnamTime, statusTone, statusClassName, getApiKey, setApiKey, normalizeWorkerItem, extractWorkerItems } from '../lib/api';
import { ensureRenderProfile } from '../lib/renderStudio';

describe('render profile normalization', () => {
  it('flattens persisted config fields for the editor', () => {
    const profile = ensureRenderProfile({
      id: 'shorts',
      name: 'Shorts',
      enabled: true,
      config: {
        final_speed: 1.25,
        video: {
          output_scale: 1080,
          orientation: 'vertical',
          zoom: 1.4,
          flip: true,
        },
        sync: {
          max_additional_speed: 1.3,
        },
        subtitle: {
          enabled: true,
          font_family: 'Arial',
        },
        logo: {
          enabled: false,
        },
        lip_sync: {
          enabled: false,
        },
        tts: {
          voice_id: 'vi_female',
        },
        translation: {
          target_lang: 'vi',
          tiers: [],
        },
      },
    } as never);

    expect(profile.final_speed).toBe(1.25);
    expect(profile.video.output_scale).toBe(1080);
    expect(profile.video.orientation).toBe('vertical');
    expect(profile.video.zoom).toBe(1.4);
    expect(profile.video.flip).toBe(true);
    expect(profile.sync.max_additional_speed).toBe(1.3);
    expect(profile.tts.voice_id).toBe('vi_female');
  });
});

describe('API Client', () => {
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    vi.unstubAllEnvs();
  });

  afterEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    vi.unstubAllEnvs();
  });

  describe('toVietnamTime', () => {
    it('returns N/A for null/undefined', () => {
      expect(toVietnamTime(null)).toBe('N/A');
      expect(toVietnamTime(undefined)).toBe('N/A');
    });

    it('returns original value for invalid date', () => {
      expect(toVietnamTime('invalid-date')).toBe('invalid-date');
    });

    it('formats valid ISO date', () => {
      const result = toVietnamTime('2024-01-15T10:30:00');
      expect(result).toBeTruthy();
      expect(typeof result).toBe('string');
    });
  });

  describe('extractWorkerItems', () => {
    it('reads unwrapped API v2 worker items', () => {
      const items = [{ name: 'watcher' }];

      expect(extractWorkerItems({ items })).toBe(items);
    });

    it('reads enveloped API v2 worker items', () => {
      const items = [{ name: 'observer' }];

      expect(extractWorkerItems({ data: { items } })).toBe(items);
    });
  });

  describe('normalizeWorkerItem', () => {
    it('normalizes new worker runtime shape', () => {
      const result = normalizeWorkerItem({
        name: 'tts',
        status: 'running',
        activity_status: 'busy',
        running: 2,
        instances: 3,
        expected: 4,
        queue_size: 5,
        processed: 6,
        stale_instances: 1,
      });

      expect(result.name).toBe('tts');
      expect(result.running).toBe(2);
      expect(result.instances).toBe(3);
      expect(result.activity_status).toBe('busy');
      expect(result.stale_instances).toBe(1);
    });

    it('normalizes legacy boolean running shape', () => {
      const result = normalizeWorkerItem({
        name: 'watcher',
        running: true,
        queue_size: 2,
      });

      expect(result.status).toBe('running');
      expect(result.running).toBe(1);
      expect(result.instances).toBe(1);
      expect(result.expected).toBe(1);
    });

    it('normalizes API v2 worker summary shape', () => {
      const result = normalizeWorkerItem({
        name: 'observer',
        actual_scale: 1,
        desired_scale: 1,
        desired_state: 'running',
        instances: [
          {
            worker_key: 'worker:observer-12345678',
            runtime_status: 'busy',
          },
          {
            worker_key: 'worker:observer-stale',
            runtime_status: 'busy',
          },
        ],
      });

      expect(result.name).toBe('observer');
      expect(result.status).toBe('running');
      expect(result.activity_status).toBe('busy');
      expect(result.running).toBe(1);
      expect(result.instances).toBe(1);
      expect(result.expected).toBe(1);
      expect(result.active_instances).toBe(1);
    });
  });

  describe('statusTone', () => {
    it('returns emerald for completed statuses', () => {
      expect(statusTone('completed')).toBe('emerald');
      expect(statusTone('done')).toBe('emerald');
      expect(statusTone('success')).toBe('emerald');
      expect(statusTone('published')).toBe('emerald');
      expect(statusTone('active')).toBe('emerald');
      expect(statusTone('running')).toBe('emerald');
    });

    it('returns blue for processing statuses', () => {
      expect(statusTone('processing')).toBe('blue');
      expect(statusTone('uploading')).toBe('blue');
      expect(statusTone('downloading')).toBe('blue');
      expect(statusTone('preparing')).toBe('blue');
    });

    it('returns amber for pending statuses', () => {
      expect(statusTone('pending')).toBe('amber');
      expect(statusTone('paused')).toBe('amber');
      expect(statusTone('idle')).toBe('amber');
      expect(statusTone('stale')).toBe('amber');
    });

    it('returns rose for failed statuses', () => {
      expect(statusTone('failed')).toBe('rose');
      expect(statusTone('error')).toBe('rose');
      expect(statusTone('cancelled')).toBe('rose');
      expect(statusTone('stopped')).toBe('rose');
      expect(statusTone('stopping')).toBe('rose');
    });

    it('returns slate for unknown statuses', () => {
      expect(statusTone('unknown')).toBe('slate');
      expect(statusTone('')).toBe('slate');
      expect(statusTone(null)).toBe('slate');
    });

    it('handles case insensitivity', () => {
      expect(statusTone('COMPLETED')).toBe('emerald');
      expect(statusTone('Failed')).toBe('rose');
    });
  });

  describe('statusClassName', () => {
    it('returns emerald classes for emerald status', () => {
      const result = statusClassName('completed');
      expect(result).toContain('emerald');
      expect(result).toContain('border-emerald-100');
    });

    it('returns blue classes for blue status', () => {
      const result = statusClassName('processing');
      expect(result).toContain('blue');
      expect(result).toContain('border-blue-100');
    });

    it('returns amber classes for amber status', () => {
      const result = statusClassName('pending');
      expect(result).toContain('amber');
      expect(result).toContain('border-amber-100');
    });

    it('returns rose classes for rose status', () => {
      const result = statusClassName('failed');
      expect(result).toContain('rose');
      expect(result).toContain('border-rose-100');
    });

    it('returns slate classes for unknown status', () => {
      const result = statusClassName('unknown');
      expect(result).toContain('slate');
    });
  });

  describe('getApiKey', () => {
    it('returns env key when present', () => {
      vi.stubEnv('VITE_API_KEY', 'env-key');
      sessionStorage.setItem('admin_api_key_session', 'session-key');

      expect(getApiKey()).toBe('env-key');
    });

    it('reads from sessionStorage when env is absent', () => {
      sessionStorage.setItem('admin_api_key_session', 'session-key');

      expect(getApiKey()).toBe('session-key');
    });

    it('does not read legacy localStorage key', () => {
      localStorage.setItem('admin_api_key', 'legacy-key');

      expect(getApiKey()).toBeNull();
    });
  });

  describe('setApiKey', () => {
    it('stores key in sessionStorage only', () => {
      setApiKey('test-key');

      expect(sessionStorage.getItem('admin_api_key_session')).toBe('test-key');
      expect(localStorage.getItem('admin_api_key_session')).toBeNull();
      expect(localStorage.getItem('admin_api_key')).toBeNull();
    });

    it('clears sessionStorage key when null', () => {
      sessionStorage.setItem('admin_api_key_session', 'test-key');

      setApiKey(null);

      expect(sessionStorage.getItem('admin_api_key_session')).toBeNull();
    });
  });
});
