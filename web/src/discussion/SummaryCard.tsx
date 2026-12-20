import { useQuery } from "@tanstack/react-query";
import { MessagesSquare } from "lucide-react";
import { useState } from "react";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import { getCurrentUserId } from "@/lib/identity";
import { Link, useNavigate } from "@/lib/routing";
import { isRecord } from "@/lib/toolValue";
import { discussionUrl, getRecord, type Summary } from "./api";
import { EvidenceText } from "./EvidenceText";

export function EvidenceChips({ ids, select }: { ids?: string[]; select: (id: string) => void }) {
  if (!Array.isArray(ids)) return null;
  return [...new Set(ids)]
    .filter((id) => typeof id === "string" && /^E[1-9]\d*$/.test(id))
    .map((id) => (
      <button
        type="button"
        key={id}
        className="mx-0.5 rounded bg-primary/10 px-1.5 py-0.5 text-xs font-medium text-primary hover:underline"
        onClick={() => select(id)}
      >
        {id}
      </button>
    ));
}

function EvidencePreview({ discussion, id }: { discussion: string; id: string }) {
  const query = useQuery({
    queryKey: ["discussion-preview", discussion, getCurrentUserId()],
    queryFn: ({ signal }) => getRecord(discussion, signal),
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
  });
  const item = query.data?.evidence.find((entry) => entry.id === id);
  return (
    <p className="rounded border p-2 text-xs">
      {id} ·{" "}
      {query.isFetching || !query.isFetchedAfterMount ? (
        "正在读取…"
      ) : query.isError || !item?.authorized ? (
        "无权查看或证据不可用"
      ) : (
        <>
          {item.title} · {item.excerpt}
          <EvidenceText discussion={discussion} item={item} />
        </>
      )}
    </p>
  );
}

function entryText(item: unknown) {
  if (typeof item === "string") return item;
  if (!isRecord(item)) return "";
  const value = item.text ?? item.title ?? item.task ?? item.reason;
  if (typeof value !== "string") return "";
  const prefix = item.by ?? item.letter;
  return (
    (typeof prefix === "string" ? prefix + " · " : "") +
    value +
    (typeof item.how === "string" ? " · " + item.how : "")
  );
}

export function SummaryCard({
  summary,
  onEvidence,
}: {
  summary: Summary;
  onEvidence?: (id: string) => void;
}) {
  const enabled = isFeatureEnabled(useServerInfo(), "discussions");
  const [selected, setSelected] = useState("");
  const navigate = useNavigate();
  if (!enabled) return null;
  const select = onEvidence ?? ((id: string) => setSelected(selected === id ? "" : id));
  const groups = [
    ["已达成", summary.settled_points],
    ["有争议", summary.contested_points],
    ["保留意见", summary.dissent],
    ["未决异议", summary.open_objections],
    ["缺席", summary.gaps],
    ["后续行动", summary.follow_ups],
  ] as const;
  return (
    <section
      aria-label="讨论总结"
      className="min-w-0 space-y-3 rounded-xl border bg-card p-4 text-sm [overflow-wrap:anywhere]"
    >
      <div className="flex flex-wrap items-center gap-2 font-semibold">
        <MessagesSquare className="size-4 text-primary" />
        讨论已散会
        {summary.auto_assembled && <span className="text-xs text-muted-foreground">自动整理</span>}
      </div>
      <p>{summary.question}</p>
      {groups.map(
        ([label, items]) =>
          Array.isArray(items) &&
          items.length > 0 && (
            <div key={label}>
              <h4 className="mb-1 text-xs font-medium text-muted-foreground">{label}</h4>
              {items.map((item) => {
                const text = entryText(item);
                return (
                  text && (
                    <p
                      key={isRecord(item) && typeof item.id === "string" ? item.id : text}
                      className="py-0.5"
                    >
                      {text}
                      {isRecord(item) && Array.isArray(item.cites) && (
                        <EvidenceChips ids={item.cites} select={select} />
                      )}
                      {label === "后续行动" && !onEvidence && (
                        <button
                          type="button"
                          className="ml-2 text-xs text-primary hover:underline"
                          onClick={() => navigate(newSessionLocation(text, []))}
                        >
                          新建会话
                        </button>
                      )}
                    </p>
                  )
                );
              })}
            </div>
          ),
      )}
      <div>
        <EvidenceChips ids={summary.evidence_ids} select={select} />
      </div>
      {selected && <EvidencePreview discussion={summary.discussion_id} id={selected} />}
      {!onEvidence && (
        <Link
          className="inline-block text-primary hover:underline"
          to={discussionUrl(summary.starting_session_id, summary.discussion_id)}
        >
          查看完整记录 →
        </Link>
      )}
    </section>
  );
}
