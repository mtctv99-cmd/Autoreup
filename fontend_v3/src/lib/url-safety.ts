/**
 * Validate a URL for safe use in href attributes.
 * Returns the original URL only if it's a safe http/https link,
 * otherwise returns "#" to prevent XSS via javascript: URLs.
 */
export function safeHref(url: string | null | undefined): string {
  if (!url) return "#";
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") return url;
  } catch (e) {
    console.warn("safeHref: invalid URL blocked:", e);
  }
  return "#";
}
