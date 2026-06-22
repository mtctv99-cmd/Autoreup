const WS_BASE = (() => {
  const raw = import.meta.env.VITE_WS_BASE_URL ?? '';
  if (raw) return raw;

  const loc = window.location;
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  // During dev the Vite proxy handles /ws on the same origin.
  return `${proto}//${loc.host}`;
})();

function buildUrl(path: string): string {
  const url = `${WS_BASE}${path}`;
  const apiKey = sessionStorage.getItem('sever_api_key');
  if (!apiKey) return url;
  const sep = path.includes('?') ? '&' : '?';
  return `${url}${sep}api_key=${encodeURIComponent(apiKey)}`;
}

/**
 * Open a WebSocket channel with auto-reconnect.
 *
 * Returns a **native WebSocket** instance. The caller owns the lifecycle:
 * - Attach `onmessage`, `onopen`, `onerror` handlers.
 * - Call `ws.close()` to tear down permanently (stops reconnect).
 *
 * On unexpected close the socket auto-reconnects with exponential backoff:
 * 1s, 2s, 4s, 8s, … capped at 30s.
 */
export function openRealtimeChannel(path: string): WebSocket {
  let ws: WebSocket;
  let reconnectAttempt = 0;
  let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
  let intentionallyClosed = false;
  let userOnMessage: ((ev: MessageEvent) => void) | null = null;

  function getDelay(): number {
    const delay = Math.min(1000 * 2 ** reconnectAttempt, 30_000);
    reconnectAttempt += 1;
    return delay;
  }

  function connect(): WebSocket {
    const url = buildUrl(path);
    ws = new WebSocket(url);

    ws.onopen = () => {
      reconnectAttempt = 0;
    };

    ws.onmessage = (ev) => {
      userOnMessage?.(ev);
    };

    ws.onclose = () => {
      if (intentionallyClosed) return;
      const delay = getDelay();
      reconnectTimer = setTimeout(() => connect(), delay);
    };

    ws.onerror = () => {};

    return ws;
  }

  const instance = connect();

  // Proxy onmessage so caller's handler survives reconnects
  Object.defineProperty(instance, 'onmessage', {
    get: () => userOnMessage,
    set: (handler) => { userOnMessage = handler; },
    configurable: true,
  });

  // Patch close() to prevent reconnect.
  const origClose = instance.close.bind(instance);
  instance.close = ((code?: number, reason?: string) => {
    intentionallyClosed = true;
    if (reconnectTimer) clearTimeout(reconnectTimer);
    origClose(code, reason);
  }) as typeof instance.close;

  return instance;
}
