import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

export interface Segment {
  id: string;
  created_at: number;
  updated_at: number;
  pinned: boolean;
  edge_committed_at: number | null;
  tier: "hot" | "archived_hot";
  handover: { item_id: string } | null;
}

export interface Lineage {
  segments: Segment[];
  older_boundary?: "unavailable" | "truncated" | null;
  older_cursor: string | null;
  newer_cursor: string | null;
  boundary: "unavailable" | "truncated" | null;
}

export async function fetchLineage(
  id: string,
  direction: "older" | "newer",
  signal: AbortSignal,
  cursor?: string,
): Promise<Lineage> {
  const query = new URLSearchParams({ direction });
  if (cursor) query.set("cursor", cursor);
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(id)}/lineage?${query}`,
    { signal, cache: "no-store" },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}

export async function resolveLineage(openedId: string, signal: AbortSignal): Promise<Lineage> {
  const initial = await fetchLineage(openedId, "newer", signal);
  if (initial.segments.at(-1)?.id !== openedId) throw new Error("Invalid session history");
  const segments = [...initial.segments].reverse();
  const seen = new Set(segments.map((segment) => segment.id));
  let page = initial;
  while (page.newer_cursor) {
    const cursor = page.newer_cursor;
    if (cursor !== segments.at(-1)?.id) throw new Error("Invalid session cursor");
    // Each page is authorized relative to the last confirmed segment.
    // eslint-disable-next-line no-await-in-loop
    page = await fetchLineage(cursor, "newer", signal, cursor);
    for (const segment of [...page.segments].reverse()) {
      if (seen.has(segment.id))
        return {
          ...initial,
          segments: segments.reverse(),
          boundary: "truncated",
          newer_cursor: null,
        };
      seen.add(segment.id);
      segments.push(segment);
    }
    if (!page.segments.length) break;
  }
  return { ...initial, segments: segments.reverse(), boundary: page.boundary, newer_cursor: null };
}
