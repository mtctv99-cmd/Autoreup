import { useEffect } from 'react';
import { useLocation } from 'react-router-dom';
import { track } from '../lib/analytics';

/**
 * Hook to automatically track page views on route changes.
 */
export function usePageTracking() {
  const location = useLocation();

  useEffect(() => {
    // Map route paths to tracking plan event names
    const pathToEventName: Record<string, string> = {
      '/': 'dashboard.viewed',
      '/playlists': 'playlists.viewed',
      '/logs': 'analytics.viewed',
      '/queue': 'upload_queue.viewed',
      '/settings': 'settings.viewed',
    };

    const eventName = pathToEventName[location.pathname];
    if (eventName) {
      track(eventName);
    }
  }, [location.pathname]);
}
