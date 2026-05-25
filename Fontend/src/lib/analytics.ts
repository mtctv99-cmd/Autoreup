/**
 * Amplitude analytics client for frontend events.
 */

import * as amplitude from '@amplitude/analytics-browser';

const AMPLITUDE_API_KEY = import.meta.env.VITE_AMPLITUDE_API_KEY || '';
const AMPLITUDE_ENABLED = import.meta.env.VITE_AMPLITUDE_ENABLED !== 'false';

let initialized = false;

/**
 * Initialize Amplitude SDK.
 * Call once on app startup.
 */
export function initAnalytics(): void {
  if (!AMPLITUDE_ENABLED) {
    console.warn('Amplitude tracking disabled via VITE_AMPLITUDE_ENABLED');
    return;
  }

  if (!AMPLITUDE_API_KEY) {
    console.warn('Amplitude API key not set, tracking disabled');
    return;
  }

  if (initialized) {
    return;
  }

  amplitude.init(AMPLITUDE_API_KEY, undefined, {
    autocapture: {
      attribution: false,
      pageViews: false,  // Manual page view tracking
      sessions: true,
      formInteractions: false,
      fileDownloads: false,
      elementInteractions: false,
    },
  });

  initialized = true;
  console.log('Amplitude initialized');
}

/**
 * Track an event.
 *
 * @param eventName - Event name (e.g., "dashboard.viewed")
 * @param properties - Event properties (optional)
 */
export function track(
  eventName: string,
  properties?: Record<string, unknown>
): void {
  if (!AMPLITUDE_ENABLED || !initialized) {
    return;
  }

  amplitude.track(eventName, properties);
}

/**
 * Set user ID (optional - for linking frontend/backend events).
 *
 * @param userId - User ID (e.g., "usr_hostname")
 */
export function setUserId(userId: string): void {
  if (!AMPLITUDE_ENABLED || !initialized) {
    return;
  }

  amplitude.setUserId(userId);
}
