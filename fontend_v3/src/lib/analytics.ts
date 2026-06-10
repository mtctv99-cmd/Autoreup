function trackPageView(name: string): void {
  console.debug('[analytics] page_view', name);
}

function trackEvent(name: string, props?: Record<string, unknown>): void {
  console.debug('[analytics] event', name, props);
}

export { trackPageView, trackEvent };
