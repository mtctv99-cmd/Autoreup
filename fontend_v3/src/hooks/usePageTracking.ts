import { useEffect } from 'react';
import { useLocation } from 'react-router-dom';
export function usePageTracking() {
  const loc = useLocation();
  useEffect(() => { console.debug('Page view:', loc.pathname); }, [loc.pathname]);
}
