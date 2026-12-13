import { useQuery } from "@tanstack/react-query";
import { PinIcon } from "lucide-react";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import {
  isConversationUnseen,
  isExplicitlyUnread,
  useReadStateSnapshot,
} from "@/hooks/useUnseenConversations";
import { fetchLineage } from "@/lib/sessionLineage";
import { getCurrentUserId } from "@/lib/identity";

export function HistoryIndicators({ id }: { id: string }) {
  const enabled = useSessionCollabPreferences().continuousChatAcrossRotation;
  const { data, error } = useQuery({
    queryKey: ["session-history-indicators", getCurrentUserId(), id],
    enabled,
    retry: false,
    gcTime: 0,
    queryFn: async ({ signal }) => {
      const seen = new Set([id]);
      const segments = [];
      let cursor: string | null = id;
      while (cursor) {
        // Follow only an authorized continuation from the previous response.
        // eslint-disable-next-line no-await-in-loop
        const page = await fetchLineage(cursor, "older", signal, cursor);
        for (const segment of page.segments) {
          if (seen.has(segment.id)) return segments;
          seen.add(segment.id);
          segments.push(segment);
        }
        cursor = page.older_cursor;
      }
      return segments;
    },
  });
  const unread = useReadStateSnapshot(
    () =>
      data?.filter(
        (s) => isExplicitlyUnread(s.id) || isConversationUnseen(s.id, s.updated_at, "idle"),
      ).length ?? 0,
  );
  if (!enabled || error || !data) return null;
  const pin = data.find((s) => s.pinned);
  return (
    <>
      {pin && <PinIcon aria-label="Pinned earlier session" className="size-3 shrink-0" />}
      {unread > 0 && (
        <span className="shrink-0 rounded bg-muted px-1 text-xs" title="Unread earlier sessions">
          {unread}
        </span>
      )}
    </>
  );
}
