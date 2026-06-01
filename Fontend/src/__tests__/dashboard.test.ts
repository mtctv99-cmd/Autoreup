import { describe, expect, it } from 'vitest';

import { CREATE_PIPELINE_JOB_ENDPOINT, createJobPayload } from '../lib/dashboardPayload';

describe('Dashboard create job payload', () => {
  it('uses the v2 pipeline job endpoint for every dashboard job type', () => {
    expect(CREATE_PIPELINE_JOB_ENDPOINT).toBe('/api/v2/jobs');
  });

  it('includes pipeline configuration fields selected in the form', () => {
    expect(
      createJobPayload(
        {
          url: 'https://example.com/a',
          download_type: 'video',
          render_profile_id: '',
          voice_id: 'vi_female_1',
          target_channels: ['yt-main', 'tt-main'],
          upload_immediately: true,
          series_title_reuse: true,
          remove_vocals: true,
        },
        'https://example.com/a',
        'fast-cpu'
      )
    ).toEqual({
      source_url: 'https://example.com/a',
      download_type: 'video',
      render_profile_id: 'fast-cpu',
      voice_id: 'vi_female_1',
      target_channels: ['yt-main', 'tt-main'],
      upload_immediately: true,
      series_title_reuse: true,
      remove_vocals: true,
    });
  });

  it('keeps Bilibili episode jobs on the direct video path with the Shorts profile', () => {
    const url = 'https://www.bilibili.com/video/BV1nN4y1U7k4/?spm_id_from=333.788.videopod.episodes&p=2';

    expect(
      createJobPayload(
        {
          url,
          download_type: 'video',
          render_profile_id: 'shorts',
          voice_id: 'auto',
          target_channels: [],
          upload_immediately: false,
          series_title_reuse: false,
          remove_vocals: false,
        },
        url,
        'shorts'
      )
    ).toEqual({
      source_url: url,
      download_type: 'video',
      render_profile_id: 'shorts',
      target_channels: [],
      upload_immediately: false,
      series_title_reuse: false,
      remove_vocals: false,
    });
  });
});
