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

export class ReconnectingWebSocket {
  private url: string;
  private ws: WebSocket | null = null;
  private closed = false;
  private reconnectAttempt = 0;
  private readonly maxBackoff = 30000;
  private protocols?: string | string[];

  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    this.connect();
  }

  private connect(): void {
    if (this.closed) return;
    try {
      this.ws = this.protocols
        ? new WebSocket(this.url, this.protocols)
        : new WebSocket(this.url);

      this.ws.onopen = (event) => {
        this.reconnectAttempt = 0;
        this.onopen?.(event);
      };

      this.ws.onmessage = (event) => {
        this.onmessage?.(event);
      };

      this.ws.onerror = (event) => {
        this.onerror?.(event);
      };

      this.ws.onclose = (event) => {
        this.onclose?.(event);
        this.scheduleReconnect();
      };
    } catch (err) {
      this.onerror?.(err as Event);
      this.scheduleReconnect();
    }
  }

  private scheduleReconnect(): void {
    if (this.closed) return;
    const delay = Math.min(1000 * Math.pow(2, this.reconnectAttempt), this.maxBackoff);
    this.reconnectAttempt++;
    setTimeout(() => this.connect(), delay);
  }

  send(data: string | ArrayBuffer | Blob | ArrayBufferView): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(data);
    }
  }

  close(code?: number, reason?: string): void {
    this.closed = true;
    this.ws?.close(code, reason);
    this.ws = null;
  }

  get readyState(): number {
    return this.ws?.readyState ?? WebSocket.CLOSED;
  }
}
