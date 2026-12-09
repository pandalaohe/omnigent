// Where a Browser tab page's annotations are kept, apart from the tools (which load lazily).

/**
 * The comment path a page's annotations are kept under: its http(s) address without
 * credentials, query or fragment (what the anchor keeps of it); "" for any other page.
 */
export function browserCommentPath(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return "";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
  return `${parsed.protocol}//${parsed.host}${parsed.pathname}`;
}
