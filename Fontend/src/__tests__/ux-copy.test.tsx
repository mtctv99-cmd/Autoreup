import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

class ResizeObserverMock {
  observe = vi.fn();
  disconnect = vi.fn();
}

globalThis.ResizeObserver = ResizeObserverMock as unknown as typeof ResizeObserver;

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

    fireEvent.click(await screen.findByRole('button', { name: /audio/i }));
    expect(await screen.findByRole('option', { name: 'Hoài My (vi-VN)' })).toHaveProperty('value', 'vi-VN-HoaiMyNeural');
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

  it('creates a browser identity without requiring a name', async () => {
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

  it('renames Redis logs to runtime logs and explains empty filters', async () => {
    renderWithRouter(<LogsPage />);

    expect(screen.getByText('Runtime Logs')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('Chưa có log phù hợp filter này.')).toBeTruthy());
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

    await waitFor(() => expect(screen.getByText('Facebook Accounts')).toBeTruthy());
    expect(screen.getByText('Login identity, not an upload target')).toBeTruthy();
    expect(screen.getByText('Facebook Pages')).toBeTruthy();
    expect(screen.getByText('Upload targets')).toBeTruthy();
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
