import { API_BASE_URL, getApiKey } from './api';

function buildWebSocketUrl(path: string): string {
  const trimmedPath = path.startsWith('/') ? path : `/${path}`;

  if (API_BASE_URL) {
    const base = new URL(API_BASE_URL);
    base.protocol = base.protocol === 'https:' ? 'wss:' : 'ws:';
    base.pathname = trimmedPath;
    base.search = '';

    const apiKey = getApiKey();
    if (apiKey) {
      base.searchParams.set('api_key', apiKey);
    }

    return base.toString();
  }

  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = new URL(`${protocol}//${window.location.host}${trimmedPath}`);
  const apiKey = getApiKey();
  if (apiKey) {
    url.searchParams.set('api_key', apiKey);
  }
  return url.toString();
}

export function openRealtimeChannel(path: string): WebSocket {
  return new WebSocket(buildWebSocketUrl(path));
}
