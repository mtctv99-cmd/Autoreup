export const CREATE_PIPELINE_JOB_ENDPOINT = '/api/v2/jobs';

export type CreateJobFormState = {
  url?: string;
  render_profile_id?: string;
  voice_id: string;
  download_type: 'video' | 'playlist' | 'short_film';
  target_channels: string[];
  upload_immediately: boolean;
  series_title_reuse: boolean;
  remove_vocals: boolean;
};

export function createJobPayload(
  form: CreateJobFormState,
  sourceUrl: string,
  renderProfileId: string,
) {
  const voiceId = form.voice_id && form.voice_id !== 'auto' ? form.voice_id : undefined;

  return {
    source_url: sourceUrl,
    download_type: form.download_type,
    render_profile_id: renderProfileId,
    ...(voiceId ? { voice_id: voiceId } : {}),
    target_channels: form.target_channels,
    upload_immediately: form.upload_immediately,
    series_title_reuse: form.series_title_reuse,
    remove_vocals: form.remove_vocals,
  };
}
