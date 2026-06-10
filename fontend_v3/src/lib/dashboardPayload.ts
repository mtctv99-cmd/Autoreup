export const CREATE_PIPELINE_JOB_ENDPOINT = '/api/v2/jobs';

export function createJobPayload(sourceUrl: string, extra?: Record<string, unknown>) {
  return { source_url: sourceUrl, ...extra };
}
