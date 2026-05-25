import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

class ResizeObserverMock {
  observe = vi.fn();
  disconnect = vi.fn();
}

globalThis.ResizeObserver = ResizeObserverMock as unknown as typeof ResizeObserver;

import { AppLayout } from '../components/layout/AppLayout';
import { Sidebar } from '../components/layout/Sidebar';
import { DashboardPage } from '../pages/DashboardPage';
import { PlaylistsPage } from '../pages/PlaylistsPage';
import { RenderStudioEditorPage, RenderStudioListPage } from '../pages/RenderStudioPage';
import { UploadQueuePage } from '../pages/UploadQueuePage';
import { BrowserIdentitiesPage, BrowserIdentityEditorPage } from '../pages/BrowserIdentitiesPage';
import { LogsPage } from '../pages/LogsPage';
import { SettingsPage } from '../pages/SettingsPage';
import App from '../App';
import { apiRequest } from '../lib/api';
import { QueryProvider } from '../lib/query';
import { createEmptyRenderProfile } from '../lib/renderStudio';

vi.mock('../lib/api', async () => {
  const actual = await vi.importActual<typeof import('../lib/api')>('../lib/api');
  return {
    ...actual,
    apiRequest: vi.fn(),
    getLogs: vi.fn().mockResolvedValue([]),
    clearLogs: vi.fn().mockResolvedValue({ deleted_keys: 0 }),
    searchLogs: vi.fn().mockResolvedValue([]),
    getJobLogs: vi.fn().mockResolvedValue([]),
  };
});

const mockedApiRequest = vi.mocked(apiRequest);

function renderWithRouter(ui: React.ReactElement, route = '/') {
  return render(
    <QueryProvider>
      <MemoryRouter initialEntries={[route]}>{ui}</MemoryRouter>
    </QueryProvider>
  );
}

function renderAppAt(route: string) {
  window.history.pushState({}, '', route);
  return render(
    <QueryProvider>
      <App />
    </QueryProvider>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedApiRequest.mockImplementation(async (path) => {
    const url = String(path);
    if (url.includes('/api/v2/workers')) return { workers: [] };
    if (url.includes('/api/render-profiles')) return { profiles: [] };
    if (url.includes('/api/profiles/voices')) return { voices: [] };
    if (url.includes('/api/profiles/browser')) return { upload_profiles: [], system_profiles: [] };
    if (url.includes('/api/v2/playlists')) return { playlists: [], videos: [] };
    if (url.includes('/api/upload-queue/stats')) return { totals: {} };
    if (url.includes('/api/upload-queue/entries')) return { entries: [] };
    if (url.includes('/api/v2/jobs')) return { items: [] };
    return {};
  });
});

describe('approved UX cleanup copy', () => {
  it('keeps destructive backend controls out of the sidebar and groups navigation by workflow', () => {
    renderWithRouter(<Sidebar isOpen onClose={() => undefined} />);

    expect(screen.getByText('Operations')).toBeTruthy();
    expect(screen.getByText('Configuration')).toBeTruthy();
    expect(screen.getByText('Observability')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Browser Identities' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Render Studio' })).toBeNull();
    expect(screen.queryByRole('button', { name: /start/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /restart/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /stop/i })).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Antigravity' })).toBeNull();
  });

  it('keeps the mobile sidebar open after tapping the menu button', async () => {
    renderWithRouter(<AppLayout />);

    fireEvent.click(screen.getByRole('button', { name: 'Open navigation menu' }));

    await waitFor(() => {
      expect(screen.getByLabelText('Primary navigation').className).not.toContain('-translate-x-full');
    });
  });

  it('shows dashboard readiness and blocks job creation until a render profile exists', async () => {
    renderWithRouter(<DashboardPage />);

    await waitFor(() => expect(screen.getByText('System readiness')).toBeTruthy());
    expect(screen.getByText('Create Render Profile')).toBeTruthy();
    expect(screen.getByRole('button', { name: /start processing job/i })).toHaveProperty('disabled', true);
  });

  it('shows API v2 workers immediately in the dashboard worker panel', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) {
        return {
          items: [
            {
              name: 'translate',
              desired_state: 'running',
              actual_scale: 3,
              desired_scale: 3,
              queue_size: 2,
              processed: 8,
              instances: [
                { worker_key: 'worker:translate-1', runtime_status: 'busy' },
                { worker_key: 'worker:translate-2', runtime_status: 'idle' },
                { worker_key: 'worker:translate-3', runtime_status: 'idle' },
              ],
            },
            {
              name: 'tts',
              desired_state: 'running',
              actual_scale: 3,
              desired_scale: 3,
              queue_size: 0,
              processed: 4,
              instances: [
                { worker_key: 'worker:tts-1', runtime_status: 'idle' },
                { worker_key: 'worker:tts-2', runtime_status: 'idle' },
                { worker_key: 'worker:tts-3', runtime_status: 'idle' },
              ],
            },
          ],
        };
      }
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'render-main', name: 'Main Render' }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [] };
      return {};
    });

    renderWithRouter(<DashboardPage />);

    await waitFor(() => expect(screen.getByText('Worker Status (2/2 running, 1 busy)')).toBeTruthy());
    expect(screen.getByText('translate')).toBeTruthy();
    expect(screen.getByText('tts')).toBeTruthy();
  });

  it('does not recreate Google Translate when shared tiers are empty', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/v2/settings')) return { settings: { workers: { SHARED_TIER_CONFIGS: [] } } };
      if (url.includes('/api/profiles/browser')) return { system_profiles: [] };
      if (url.includes('/api/providers')) return [];
      return {};
    });

    renderWithRouter(<SettingsPage />, '/settings?section=tiers');

    await waitFor(() => expect(screen.getByText('Translation Tiers')).toBeTruthy());
    expect(screen.queryByText('Google Translate')).toBeNull();
    expect(screen.queryByText(/Google Translate luôn/)).toBeNull();
  });

  it('saves web-added shared tiers into canonical worker settings', async () => {
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/v2/settings/activate')) {
        const body = options?.body as { settings?: unknown } | undefined;
        return { settings: body?.settings ?? {} };
      }
      if (url.includes('/api/v2/settings')) return { settings: { workers: { SHARED_TIER_CONFIGS: [] } } };
      if (url.includes('/api/profiles/browser')) return { system_profiles: [] };
      if (url.includes('/api/providers')) {
        return [
          {
            id: 2,
            name: 'Ollama (Local)',
            provider_type: 'ollama',
            base_url: 'http://localhost:11434',
            cached_models: ['gemma4:e2b'],
          },
        ];
      }
      return {};
    });

    renderWithRouter(<SettingsPage />, '/settings?section=tiers');

    fireEvent.click(await screen.findByRole('button', { name: /add tier/i }));
    const tierSelects = screen.getAllByRole('combobox');
    fireEvent.change(tierSelects[0], { target: { value: '2' } });
    fireEvent.change(tierSelects[1], { target: { value: 'gemma4:e2b' } });
    fireEvent.click(screen.getByRole('button', { name: /save tiers/i }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/v2/settings/activate',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            settings: {
              workers: {
                SHARED_TIER_CONFIGS: [
                  expect.objectContaining({
                    provider: 'ollama_cloud',
                    model: 'gemma4:e2b',
                    provider_id: 2,
                  }),
                ],
              },
            },
          }),
        })
      );
    });
  });

  it('shows backend TTS voices with their voice id and language on the dashboard', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'render-main', name: 'Main Render' }] };
      if (url.includes('/api/profiles/voices')) {
        return {
          voices: [{ id: 1, voice_id: 'vi-VN-NamMinhNeural', name: 'Nam Minh', language: 'vi-VN' }],
        };
      }
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [] };
      return {};
    });

    renderWithRouter(<DashboardPage />);

    await waitFor(() => expect(screen.getByText('Nam Minh (vi-VN)')).toBeTruthy());
    expect(screen.getByRole('option', { name: 'Nam Minh (vi-VN)' })).toHaveProperty('value', 'vi-VN-NamMinhNeural');
  });

  it('omits a job voice override so TTS can inherit the render profile default', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'render-main', name: 'Main Render' }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [] };
      if (url.includes('/api/v2/jobs')) return { job_id: 'job-1' };
      return {};
    });

    renderWithRouter(<DashboardPage />);

    fireEvent.change(await screen.findByLabelText('Source URL'), { target: { value: 'https://example.com/video' } });
    fireEvent.submit(screen.getByRole('button', { name: /start processing job/i }).closest('form')!);

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/v2/jobs',
        expect.objectContaining({
          method: 'POST',
          body: expect.not.objectContaining({ voice_id: expect.anything() }),
        })
      );
    });
  });

  it('explains the first playlist action when no playlist source exists', async () => {
    renderWithRouter(<PlaylistsPage />);

    await waitFor(() => expect(screen.getAllByText('Chưa có playlist nào').length).toBeGreaterThan(0));
    expect(screen.getByRole('button', { name: /add playlist source/i })).toBeTruthy();
  });

  it('submits new playlist links with the selected render profile id', async () => {
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'shorts', name: 'Shorts' }] };
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [{ id: 'upload-main', name: 'Upload Main' }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url === '/api/v2/playlists' && options?.method === 'POST') return { id: 'bili-video-1' };
      if (url === '/api/v2/playlists') return { playlists: [] };
      return {};
    });

    renderWithRouter(<PlaylistsPage />);

    fireEvent.click(await screen.findByRole('button', { name: /add playlist source/i }));
    fireEvent.change(screen.getByPlaceholderText('https://space.bilibili.com/.../seriesdetail?sid=...'), {
      target: { value: 'https://www.bilibili.com/video/BV1s1421o7a1/' },
    });
    fireEvent.submit(screen.getByRole('button', { name: /thêm playlist/i }).closest('form')!);

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/v2/playlists',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            profile_id: 'shorts',
            target_channels: ['upload-main'],
          }),
        })
      );
    });
  });

  it('normalizes playlist counts and shows pipeline stage status', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'shorts', name: 'Shorts' }] };
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url === '/api/v2/playlists') {
        return {
          playlists: [
            {
              id: 'bili-series-1',
              url: 'https://www.bilibili.com/video/BV123',
              active: true,
              video_count: '688',
              pending_count: '344',
              last_scan: '2026-05-01T14:26:00.000000+00:00',
            },
          ],
        };
      }
      if (url.includes('/api/v2/playlists/bili-series-1/videos')) {
        return {
          videos: [
            {
              id: 'video-1',
              title: 'Episode 1',
              status: 'running',
              download_state: 'retry_scheduled',
              audio_chunk_state: 'pending',
              stt_state: 'pending',
              created_at: '2026-05-01T10:54:48.000000+00:00',
            },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<PlaylistsPage />);

    await waitFor(() => expect(screen.getByText('688')).toBeTruthy());
    expect(screen.getByText('344')).toBeTruthy();
    expect(screen.queryByText('0688')).toBeNull();
    expect(screen.queryByText('0344')).toBeNull();
    await waitFor(() => expect(screen.getByText('download: retry_scheduled')).toBeTruthy());
    expect(mockedApiRequest).toHaveBeenCalledWith('/api/v2/playlists/bili-series-1/videos?limit=1000');
  });

  it('shows render profile presets when render studio is empty', async () => {
    renderWithRouter(<RenderStudioListPage />);

    await waitFor(() => expect(screen.getByText('Chưa có render profile')).toBeTruthy());
    expect(screen.getByText('Create TikTok 9:16 Profile')).toBeTruthy();
    expect(screen.getByText('Create YouTube 16:9 Profile')).toBeTruthy();
  });

  it('opens settings-backed render profiles without legacy translation fields', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) {
        return {
          profiles: [
            {
              id: 'shorts',
              name: 'Shorts Profile',
              enabled: true,
              config: { output_scale: 720, orientation: 'vertical' },
            },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<RenderStudioListPage />);

    await waitFor(() => expect(screen.getByText('Shorts Profile')).toBeTruthy());
    expect(screen.queryByText(/tier_configs/)).toBeNull();
  });

  it('lets render profiles choose a default voice from the backend voice list', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) {
        return {
          profiles: [
            {
              id: 'shorts',
              name: 'Shorts Profile',
              enabled: true,
              config: { tts: { voice_id: 'auto' } },
            },
          ],
        };
      }
      if (url.includes('/api/profiles/voices')) {
        return { voices: [{ id: 1, voice_id: 'vi-VN-HoaiMyNeural', name: 'Hoài My', language: 'vi-VN' }] };
      }
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="shorts" />);

    await waitFor(() => expect(screen.getByText('Audio & Sync')).toBeTruthy());
    expect(await screen.findByRole('option', { name: 'Hoài My (vi-VN)' })).toHaveProperty('value', 'vi-VN-HoaiMyNeural');
  });

  it('shows render profile editor as split settings and preview workspace', async () => {
    const profile = { ...createEmptyRenderProfile(), id: 'split-main', name: 'Split Main' };
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [profile] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url.includes('/api/v2/workers')) return { workers: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="split-main" />);

    await waitFor(() => expect(screen.getByText('Settings')).toBeTruthy());
    expect(screen.getByText('Live Preview')).toBeTruthy();
    expect(screen.getByText('Output & Crop')).toBeTruthy();
    expect(screen.getByText('Blur zones')).toBeTruthy();
    expect(screen.getByText('Applied settings')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Visual' })).toBeNull();
  });

  it('labels crop preview as post-crop output for overlays', async () => {
    const profile = createEmptyRenderProfile();
    profile.video.crop_w = 720;
    profile.video.crop_h = 1280;
    profile.video.crop_x = 120;
    profile.video.crop_y = 40;
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'crop-main', name: 'Crop Main', enabled: true, config: profile }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="crop-main" />);

    await waitFor(() => expect(screen.getByText('Crop preview: 720×1280 @ 120,40')).toBeTruthy());
    expect(screen.getByText('Overlays use post-crop output scale')).toBeTruthy();
  });

  it('offers an edit crop mode with draggable crop handles', async () => {
    const profile = createEmptyRenderProfile();
    profile.video.crop_w = 720;
    profile.video.crop_h = 1280;
    profile.video.crop_x = 120;
    profile.video.crop_y = 40;
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'crop-main', name: 'Crop Main', enabled: true, config: profile }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="crop-main" />);

    await waitFor(() => expect(screen.getByText('Crop preview: 720×1280 @ 120,40')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Edit crop' }));

    expect(screen.getByText('Crop edit mode')).toBeTruthy();
    expect(screen.getByLabelText('Drag crop box')).toBeTruthy();
    expect(screen.getByLabelText('Resize crop top left')).toBeTruthy();
    expect(screen.getByLabelText('Resize crop top right')).toBeTruthy();
    expect(screen.getByLabelText('Resize crop bottom left')).toBeTruthy();
    expect(screen.getByLabelText('Resize crop bottom right')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Review output' })).toBeTruthy();
  });

  it('maps manual overlays through post-output coordinates', async () => {
    const profile = createEmptyRenderProfile();
    profile.video.crop_w = 720;
    profile.video.crop_h = 1280;
    profile.video.crop_x = 120;
    profile.video.crop_y = 40;
    profile.logo.enabled = true;
    profile.logo.position = 'manual';
    profile.logo.x = 640;
    profile.logo.y = 360;
    profile.subtitle.position = 'manual';
    profile.subtitle.x = 640;
    profile.subtitle.y = 360;
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'crop-main', name: 'Crop Main', enabled: true, config: profile }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="crop-main" />);

    await waitFor(() => expect(screen.getByText('Crop preview: 720×1280 @ 120,40')).toBeTruthy());
    expect(screen.getAllByText('Logo')[1].parentElement?.style.left).toBe('50%');
    expect(screen.getByText('Đây là dòng phụ đề mẫu — kiểm tra độ dài và độ tương phản trên nền video.').style.left).toBe('50%');
  });

  it('offers a shortfilm subtitle outline preset', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) {
        return { profiles: [{ id: 'shorts', name: 'Shorts', enabled: true, config: createEmptyRenderProfile() }] };
      }
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="shorts" />);

    await waitFor(() => expect(screen.getByText('Subtitle')).toBeTruthy());
    expect(screen.getByText('Shortfilm bold outline')).toBeTruthy();
    fireEvent.click(screen.getByText('Shortfilm bold outline'));
    expect(screen.getByDisplayValue('56')).toBeTruthy();
    expect(screen.getByDisplayValue('5')).toBeTruthy();
  });

  it('defaults new render profiles to the TTS dubbed workflow', () => {
    expect(createEmptyRenderProfile().workflow.mode).toBe('tts_dubbed');
  });

  it('explains subtitle-only render workflow and disables TTS controls', async () => {
    const profile = createEmptyRenderProfile();
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'subtitle-only', name: 'Subtitle Only', enabled: true, config: profile }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="subtitle-only" />);

    await waitFor(() => expect(screen.getByText('Audio & Sync')).toBeTruthy());
    fireEvent.change(screen.getByLabelText('Workflow'), { target: { value: 'subtitle_only' } });

    expect(screen.getByText('Workflow Chỉ phụ đề sẽ bỏ qua TTS/QC, giữ âm thanh gốc của clip và chỉ burn phụ đề dịch vào video.')).toBeTruthy();
    expect(screen.getByLabelText('TTS Engine')).toHaveProperty('disabled', true);
    expect(screen.getByLabelText('Default Voice')).toHaveProperty('disabled', true);
    expect(screen.getByLabelText('Rate')).toHaveProperty('disabled', true);
    expect(screen.getByLabelText('Volume')).toHaveProperty('disabled', true);
  });

  it('saves existing render profiles through the active settings API contract', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/render-profiles')) {
        return {
          profiles: [
            {
              id: 'shorts',
              name: 'Shorts Profile',
              enabled: true,
              config: { output_scale: 720, orientation: 'vertical' },
            },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<RenderStudioEditorPage profileId="shorts" />);

    await waitFor(() => expect(screen.getByRole('button', { name: /^save$/i })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /^save$/i }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/render-profiles/shorts',
        expect.objectContaining({
          method: 'PATCH',
          body: expect.objectContaining({
            name: 'Shorts Profile',
            config: expect.objectContaining({
              video: expect.objectContaining({ output_scale: 720, crop_offset_x: 0, crop_offset_y: 0 }),
            }),
          }),
        })
      );
    });
  });

  it('uses operator wording for upload queue requeue states', async () => {
    renderWithRouter(<UploadQueuePage />);

    await waitFor(() => expect(screen.getAllByText('Sẵn sàng tạo lượt upload').length).toBeGreaterThan(0));
    expect(screen.getByText('0 upload task(s)')).toBeTruthy();
    expect(screen.getByText('Không có upload task phù hợp filter hiện tại.')).toBeTruthy();
  });

  it('deletes upload queue videos from the execution list', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/upload-queue/entries')) {
        return {
          entries: [
            {
              job_id: 'job-1',
              channel_id: 'yt-main',
              channel_name: 'YT Main',
              queue_status: 'failed',
              title: 'Queued video',
            },
          ],
        };
      }
      if (url.includes('/api/upload-queue/stats')) return { totals: { pending: 0, uploading: 0, done: 0, failed: 1 } };
      if (url.includes('/api/v2/jobs')) return { items: [] };
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [] };
      if (url.includes('/api/upload-queue/delete/yt-main/job-1') && options?.method === 'DELETE') return {};
      return {};
    });

    renderWithRouter(<UploadQueuePage />);

    await waitFor(() => expect(screen.getByText('Queued video')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /delete upload video/i }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith('/api/upload-queue/delete/yt-main/job-1', { method: 'DELETE' });
    });
    expect(confirmSpy).toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('creates a browser identity without requiring a name or system type', async () => {
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/profiles/browser') && options?.method === 'POST') {
        return { id: 'profile-new' };
      }
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [], system_profiles: [] };
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<BrowserIdentitiesPage />, '/browser-identities');

    await waitFor(() => expect(screen.getByText('New Browser Identity')).toBeTruthy());
    expect(screen.queryByLabelText('Type')).not.toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Create Identity/i }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/profiles/browser',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            platform: 'youtube',
            type: 'upload',
          }),
        })
      );
    });
    expect(screen.queryByLabelText('Name')).not.toBeTruthy();
  });

  it('shows upload profiles in separate platform cards and hides system profiles', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            { id: 'yt-main', name: 'YT Main', platform: 'youtube', type: 'upload', health: 'healthy' },
            { id: 'tt-main', name: 'TT Main', platform: 'tiktok', type: 'upload', health: 'healthy' },
          ],
          system_profiles: [
            { id: 'system-main', name: 'System Main', platform: 'youtube', type: 'system', cookies_valid: true },
          ],
        };
      }
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<BrowserIdentitiesPage />, '/browser-identities');

    await waitFor(() => expect(screen.getByRole('heading', { name: 'YouTube' })).toBeTruthy());
    expect(screen.getByRole('heading', { name: 'TikTok' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /YT Main/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /TT Main/i })).toBeTruthy();
    expect(screen.queryByText('System Profiles')).not.toBeTruthy();
    expect(screen.queryByText('System Main')).not.toBeTruthy();
    expect(screen.queryByText('System')).not.toBeTruthy();
  });

  it('creates a TikTok browser identity without requiring sessionid', async () => {
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/profiles/browser') && options?.method === 'POST') {
        return { id: 'tiktok-new' };
      }
      if (url.includes('/api/profiles/browser')) return { upload_profiles: [], system_profiles: [] };
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<BrowserIdentitiesPage />, '/browser-identities');

    await waitFor(() => expect(screen.getByText('New Browser Identity')).toBeTruthy());
    fireEvent.change(screen.getByLabelText('Platform'), { target: { value: 'tiktok' } });
    expect(screen.queryByLabelText('TikTok sessionid')).not.toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Create Identity/i }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/profiles/browser',
        expect.objectContaining({
          method: 'POST',
          body: expect.objectContaining({
            platform: 'tiktok',
            type: 'upload',
          }),
        })
      );
    });
    expect(mockedApiRequest).toHaveBeenCalledWith(
      '/api/profiles/browser',
      expect.objectContaining({
        body: expect.not.objectContaining({ sessionid: expect.anything() }),
      })
    );
  });

  const mockBrowserIdentityProfile = () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            {
              id: 'browser-main',
              name: 'Main Browser',
              platform: 'tiktok',
              type: 'upload',
              health: 'healthy',
              tts_profile_id: 42,
              cookies_valid: true,
              has_cookies: true,
              page_target: 'Page A',
              channel_name: 'Channel A',
            },
          ],
          system_profiles: [],
        };
      }
      return {};
    });
  };

  it('opens browser identity profiles inside settings without losing the selected id', async () => {
    mockBrowserIdentityProfile();

    renderWithRouter(<SettingsPage />, '/settings?section=browser_identities');

    await waitFor(() => expect(screen.getByRole('button', { name: /Main Browser/i })).toBeTruthy());
    expect(screen.getByText(/TTS #42/i)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Main Browser/i }));

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Main Browser' })).toBeTruthy());
    expect(screen.getByText('Channel A')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Back to Browser Identities/i }));
    await waitFor(() => expect(screen.getByText('New Browser Identity')).toBeTruthy());
  });

  it('opens old browser identity profile URLs in the matching settings editor', async () => {
    mockBrowserIdentityProfile();

    renderAppAt('/browser-identities/browser-main');

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Main Browser' })).toBeTruthy());
    expect(screen.getByText('Channel A')).toBeTruthy();
  });

  it('shows analytics page with metrics from backend', async () => {
    renderWithRouter(<LogsPage />);

    expect(screen.getByText('Analytics')).toBeTruthy();
    expect(screen.getByText('Total Jobs')).toBeTruthy();
    expect(screen.getByText('Completed')).toBeTruthy();
    expect(screen.getByText('Running')).toBeTruthy();
    expect(screen.getByText('Failed')).toBeTruthy();
  });

  it('separates Facebook account identities from Facebook page upload targets in Browser Identities', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            {
              id: 'fb-login',
              name: 'FB Login Account',
              platform: 'facebook',
              type: 'upload',
              facebook_role: 'login',
              cookies_valid: true,
            },
            {
              id: 'fb-page',
              name: 'News Page',
              platform: 'facebook',
              type: 'upload',
              facebook_role: 'page',
              parent_profile_id: 'fb-login',
              page_name: 'News Page',
              page_target: '12345',
              fanpage_ready: true,
            },
          ],
          system_profiles: [],
        };
      }
      return {};
    });

    renderWithRouter(<BrowserIdentitiesPage />, '/browser-identities');

    await waitFor(() => expect(screen.getByRole('heading', { name: 'Facebook' })).toBeTruthy());
    expect(screen.getByText('Accounts đăng nhập và Page upload targets')).toBeTruthy();
    expect(screen.getByText('facebook • login')).toBeTruthy();
    expect(screen.getByText('facebook • page upload')).toBeTruthy();
    expect(screen.getByText('login identity')).toBeTruthy();
    expect(screen.getByRole('button', { name: /FB Login Account/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /News Page/i })).toBeTruthy();
  });

  it('scans Facebook Pages and creates a Page upload target from a login identity', async () => {
    const postBodies: unknown[] = [];
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url === '/api/profiles/browser') {
        if (options?.method === 'POST') {
          postBodies.push(options.body);
          return { id: 'fb-page-news' };
        }
        return {
          upload_profiles: [
            {
              id: 'fb-login',
              name: 'FB Login Account',
              platform: 'facebook',
              type: 'upload',
              facebook_role: 'login',
              cookies_valid: true,
            },
          ],
          system_profiles: [],
        };
      }
      if (url === '/api/profiles/browser/fb-login/facebook-pages/scan') {
        return {
          status: 'pages_found',
          message: 'Tìm thấy 1 Facebook Page.',
          pages: [
            {
              page_id: 'news.page',
              page_name: 'News Page',
              page_url: 'https://www.facebook.com/news.page',
              page_target: 'news.page',
            },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<BrowserIdentityEditorPage profileId="fb-login" onBack={() => undefined} />);

    await waitFor(() => expect(screen.getByText('Cookies & Health')).toBeTruthy());
    fireEvent.click(screen.getByText('Cookies & Health'));
    await waitFor(() => expect(screen.getByText('Facebook Pages')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /Scan Pages/i }));
    await waitFor(() => expect(screen.getByText('News Page')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /Create upload target/i }));

    await waitFor(() => expect(postBodies).toHaveLength(1));
    expect(postBodies[0]).toMatchObject({
      platform: 'facebook',
      type: 'upload',
      name: 'News Page',
      channel_name: 'News Page',
      facebook_role: 'page',
      parent_profile_id: 'fb-login',
      page_id: 'news.page',
      page_name: 'News Page',
      page_url: 'https://www.facebook.com/news.page',
      page_target: 'news.page',
    });
  });

  it('hides Facebook login identities from dashboard upload target selection', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [{ id: 'render-main', name: 'Main Render' }] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            { id: 'fb-login', name: 'FB Login Account', platform: 'facebook', facebook_role: 'login' },
            { id: 'fb-page', name: 'News Page', platform: 'facebook', facebook_role: 'page', fanpage_ready: true },
            { id: 'fb-page-unknown', name: 'Unverified Page', platform: 'facebook', facebook_role: 'page' },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<DashboardPage />);

    await waitFor(() => expect(screen.getByText('News Page')).toBeTruthy());
    expect(screen.getByText('Unverified Page')).toBeTruthy();
    expect(screen.getByText('Unverified Page').closest('button')).toHaveProperty('disabled', true);
    expect(screen.queryByText('FB Login Account')).toBeNull();
  });

  it('hides Facebook login identities from upload queue requeue targets', async () => {
    mockedApiRequest.mockImplementation(async (path) => {
      const url = String(path);
      if (url.includes('/api/upload-queue/stats')) return { totals: {} };
      if (url.includes('/api/upload-queue/entries')) return { entries: [] };
      if (url.includes('/api/v2/jobs')) return { items: [{ id: 'job-1', title: 'Done Job' }] };
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            { id: 'fb-login', name: 'FB Login Account', platform: 'facebook', facebook_role: 'login' },
            { id: 'fb-page', name: 'News Page', platform: 'facebook', facebook_role: 'page', fanpage_ready: true },
            { id: 'fb-page-unknown', name: 'Unverified Page', platform: 'facebook', facebook_role: 'page' },
          ],
        };
      }
      return {};
    });

    renderWithRouter(<UploadQueuePage />);

    await waitFor(() => expect(screen.getByText('Done Job')).toBeTruthy());
    fireEvent.click(screen.getByTitle('Requeue to channels'));

    await waitFor(() => expect(screen.getByText('News Page')).toBeTruthy());
    expect(screen.getByText('Unverified Page')).toBeTruthy();
    expect(screen.getByText('Unverified Page').closest('button')).toHaveProperty('disabled', true);
    expect(screen.queryByText('FB Login Account')).toBeNull();
  });

  it('shows Facebook browser identities with Open and Check Page actions and displays readiness results', async () => {
    mockedApiRequest.mockImplementation(async (path, options) => {
      const url = String(path);
      if (url.includes('/api/profiles/browser/fb-main/facebook-readiness')) {
        expect(options).toEqual(expect.objectContaining({ method: 'POST' }));
        return {
          status: 'login_ready',
          logged_in: true,
          page_target_configured: true,
          page_ready: false,
          message: 'Facebook profile đã có session; Page Target đã cấu hình nhưng chưa xác minh quyền đăng.',
        };
      }
      if (url.includes('/api/profiles/browser/fb-main/open')) {
        return { message: 'Browser opened.' };
      }
      if (url.includes('/api/profiles/browser')) {
        return {
          upload_profiles: [
            {
              id: 'fb-main',
              name: 'FB Main',
              platform: 'facebook',
              type: 'upload',
              health: 'healthy',
              has_cookies: true,
              cookies_valid: true,
              page_target: 'Page A',
              fanpage_ready: false,
            },
          ],
          system_profiles: [],
        };
      }
      if (url.includes('/api/v2/workers')) return { workers: [] };
      if (url.includes('/api/render-profiles')) return { profiles: [] };
      if (url.includes('/api/profiles/voices')) return { voices: [] };
      return {};
    });

    renderWithRouter(<BrowserIdentityEditorPage profileId="fb-main" />, '/browser-identities/fb-main');

    await waitFor(() => expect(screen.getByRole('heading', { name: 'FB Main' })).toBeTruthy());
    expect(screen.getAllByRole('button', { name: 'Open' }).length).toBeGreaterThan(0);
    expect(screen.getByRole('button', { name: 'Check Page' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Cookies & Health/ }));
    expect(screen.getByRole('button', { name: 'Check Facebook Page' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Check Page' }));

    await waitFor(() => {
      expect(mockedApiRequest).toHaveBeenCalledWith(
        '/api/profiles/browser/fb-main/facebook-readiness',
        expect.objectContaining({ method: 'POST' })
      );
    });
    expect(
      await screen.findByText('Facebook profile đã có session; Page Target đã cấu hình nhưng chưa xác minh quyền đăng.')
    ).toBeTruthy();
  });
});
