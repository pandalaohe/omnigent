import { useQuery } from "@tanstack/react-query";
import { PinIcon } from "lucide-react";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import { fetchLineage } from "@/lib/sessionLineage";
import { getCurrentUserId } from "@/lib/identity";

export function HistoryIndicators({ id }: { id: string }) {
  const enabled = useSessionCollabPreferences().continuousChatAcrossRotation;
  const { data: hasPinnedEarlier, error } = useQuery({
    queryKey: ["session-history-indicators", getCurrentUserId(), id],
    enabled,
    retry: false,
    gcTime: 0,
    queryFn: async ({ signal }) => {
      const seen = new Set([id]);
      const seenCursors = new Set([id]);
      let cursor: string | null = id;
      while (cursor) {
        // Follow only an authorized continuation from the previous response.
        // eslint-disable-next-line no-await-in-loop
        const page = await fetchLineage(cursor, "older", signal, cursor);
        for (const segment of page.segments) {
          if (seen.has(segment.id)) return false;
          if (segment.pinned) return true;
          seen.add(segment.id);
        }
        if (!page.segments.length || !page.older_cursor || seenCursors.has(page.older_cursor)) {
          return false;
        }
        seenCursors.add(page.older_cursor);
        cursor = page.older_cursor;
      }
      return false;
    },
  });
  if (!enabled || error || !hasPinnedEarlier) return null;
  return <PinIcon aria-label="Pinned earlier session" className="size-3 shrink-0" />;
}
