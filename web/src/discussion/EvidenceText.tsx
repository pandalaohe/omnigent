import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { getCurrentUserId } from "@/lib/identity";
import { getEvidenceText, type Evidence } from "./api";

export function EvidenceText({ discussion, item }: { discussion: string; item: Evidence }) {
  const [open, setOpen] = useState(false);
  if (!item.authorized || item.full_available === false || !/^E[1-9]\d*$/.test(item.id))
    return null;
  return (
    <span className="mt-1 flex items-center gap-2">
      {item.redacted && <span className="text-amber-700 dark:text-amber-300">已脱敏</span>}
      <button
        type="button"
        className="min-h-8 text-primary hover:underline"
        onClick={() => setOpen(true)}
      >
        查看全文
      </button>
      {open && (
        <Dialog open onOpenChange={setOpen}>
          <DialogContent
            className="max-h-[85dvh] gap-2 rounded-2xl sm:max-w-2xl"
            aria-describedby={undefined}
          >
            <DialogTitle className="[overflow-wrap:anywhere]">
              {item.id} · {item.title}
            </DialogTitle>
            <DialogDescription className="[overflow-wrap:anywhere]">
              {item.by_seat} · 第 {item.round} 轮 · {item.source}
            </DialogDescription>
            <FullText discussion={discussion} id={item.id} />
          </DialogContent>
        </Dialog>
      )}
    </span>
  );
}

function FullText({ discussion, id }: { discussion: string; id: string }) {
  const query = useQuery({
    queryKey: ["discussion-evidence", discussion, id, getCurrentUserId()],
    queryFn: ({ signal }) => getEvidenceText(discussion, id, signal),
    retry: false,
    gcTime: 0,
    refetchOnMount: "always",
  });
  if (query.isError || (query.data && query.data.id !== id))
    return <p role="alert">无权查看或证据不可用</p>;
  if (!query.data || !query.isFetchedAfterMount) return <p role="status">正在读取…</p>;
  return (
    <>
      {query.data.redacted && (
        <strong className="text-xs text-amber-700 dark:text-amber-300">已脱敏</strong>
      )}
      <pre className="min-h-0 overflow-y-auto rounded-lg bg-muted p-3 text-sm whitespace-pre-wrap [overflow-wrap:anywhere]">
        {query.data.full_text}
      </pre>
    </>
  );
}
