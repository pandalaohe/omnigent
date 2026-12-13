import { useState } from "react";
import type { Segment } from "@/lib/sessionLineage";
import { fetchSessionItemsWindow } from "@/lib/sessionsApi";
import { buildBubbles } from "@/lib/renderItems";
import { itemsToBlocks } from "@/lib/itemsToBlocks";

export function HistoryDivider({ segment }: { segment: Segment }) {
  const [note, setNote] = useState<string>();
  const [open, setOpen] = useState(false);
  const stamp = segment.edge_committed_at;
  const pointer = segment.handover?.item_id;
  async function toggle() {
    setOpen(!open);
    if (open || !pointer || note) return;
    try {
      const { items } = await fetchSessionItemsWindow(segment.id, pointer, { before: 1, after: 1 });
      const bubble = buildBubbles(
        itemsToBlocks(items.filter((item) => item.id === pointer)),
        null,
      )[0];
      setNote(bubble?.kind === "handover_note" ? bubble.text : "Handover note unavailable.");
    } catch {
      setNote("Handover note unavailable.");
    }
  }
  return (
    <section data-testid="history-divider" className="my-5 text-sm text-muted-foreground">
      <div className="flex flex-wrap items-center justify-center gap-2">
        <span className="min-w-3 flex-1 border-t" />
        <span>Handover</span>
        {stamp != null && (
          <time dateTime={new Date(stamp * 1000).toISOString()}>
            {new Date(stamp * 1000).toLocaleString()}
          </time>
        )}
        {pointer && (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => void toggle()}
            className="underline"
          >
            Handover note
          </button>
        )}
        <span className="min-w-3 flex-1 border-t" />
      </div>
      {open && (
        <p className="mt-2 whitespace-pre-wrap break-words rounded-lg bg-muted p-3">
          {note ?? "Loading…"}
        </p>
      )}
    </section>
  );
}
