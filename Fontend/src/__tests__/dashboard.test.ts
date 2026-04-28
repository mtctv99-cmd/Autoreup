import { describe, expect, it } from 'vitest';

import { CREATE_PIPELINE_JOB_ENDPOINT, createJobPayload } from '../pages/DashboardPage';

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
    });
  });
});
