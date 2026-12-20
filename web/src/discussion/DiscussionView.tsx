import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowUp,
  BookOpen,
  Check,
  Clock3,
  Flag,
  MessagesSquare,
  Pause,
  Play,
  TriangleAlert,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "@/lib/routing";
import { getCurrentUserId } from "@/lib/identity";
import { cn } from "@/lib/utils";
import { type Action, type Discussion, loadDiscussion, postAction, statusLabel } from "./api";
import { DiscussionAsk } from "./DiscussionAsk";
import { DiscussionApproval } from "./DiscussionApproval";
import { EvidenceText } from "./EvidenceText";
import { EvidenceChips, SummaryCard } from "./SummaryCard";

function clock(seconds: number) {
  return Math.floor(seconds / 60) + ":" + String(Math.floor(seconds % 60)).padStart(2, "0");
}

function RecordPanel({
  record,
  selected,
  select,
}: {
  record: Discussion;
  selected: string;
  select: (id: string) => void;
}) {
  const points = record.decision.points ?? [];
  const objections = record.decision.objections ?? [];
  const focus = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (selected) focus.current?.scrollIntoView({ block: "nearest" });
  }, [selected]);
  return (
    <div className="space-y-5 p-4 text-sm [overflow-wrap:anywhere]">
      <h3 className="flex items-center gap-2 font-semibold">
        <BookOpen className="size-4" />
        讨论记录
      </h3>
      <details open>
        <summary className="cursor-pointer font-medium">
          当前结论{" "}
          <span className="float-right text-xs text-muted-foreground">
            第 {record.decision_version} 版
          </span>
        </summary>
        {!points.length && <p className="mt-2 text-muted-foreground">等待主持人整理</p>}
        {points.map((point) => (
          <div className="mt-2 flex gap-2" key={point.id}>
            {point.agreed ? (
              <Check className="mt-1 size-3.5 shrink-0 text-emerald-600" />
            ) : (
              <TriangleAlert className="mt-1 size-3.5 shrink-0 text-amber-600" />
            )}
            <p>
              {point.text} <EvidenceChips ids={point.cites} select={select} />
              {!point.agreed && "（有异议）"}
            </p>
          </div>
        ))}
      </details>
      <details open>
        <summary className="cursor-pointer font-medium">
          异议{" "}
          <span className="float-right text-xs text-amber-600">
            {objections.filter((o) => o.status === "open").length} 未决
          </span>
        </summary>
        {objections.map((o) => (
          <div key={o.id} className="mt-3 pl-3">
            <strong>{o.id}</strong>{" "}
            <span className={o.status === "resolved" ? "text-muted-foreground line-through" : ""}>
              {o.text}
            </span>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {o.by} 提出 ·{" "}
              {o.status === "open" ? "未决" : o.status === "resolved" ? "已解决" : "保留意见"}{" "}
              {o.how}
            </p>
          </div>
        ))}
      </details>
      <h4 className="font-medium">
        证据 <span className="float-right text-primary">{record.evidence.length}</span>
      </h4>
      {record.evidence.map((item) => (
        <div
          key={item.id}
          ref={selected === item.id ? focus : null}
          className={cn(
            "rounded-lg border p-2.5 text-xs",
            selected === item.id && "border-primary bg-primary/5",
          )}
        >
          <strong className="mr-2 text-primary">{item.id}</strong>
          {item.authorized ? item.title : "无权查看此证据"}
          {item.authorized && (
            <>
              <p className="my-1 text-muted-foreground">{item.excerpt}</p>
              <p className="truncate text-muted-foreground" title={item.source}>
                {item.by_seat} · 第 {item.round} 轮 · {item.source}
              </p>
              <EvidenceText discussion={record.id} item={item} />
            </>
          )}
        </div>
      ))}
    </div>
  );
}

function Composer({
  record,
  busy,
  send,
  target,
  text,
  setTarget,
  setText,
}: {
  record: Discussion;
  busy: boolean;
  send: (action: Action, success: () => void) => void;
  target: string;
  text: string;
  setTarget: (target: string) => void;
  setText: (text: string) => void;
}) {
  return (
    <form
      className="mx-auto w-full max-w-3xl shrink-0 px-3 pb-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (text.trim() && !busy)
          send({ action: "interject", target, text: text.trim() }, () => setText(""));
      }}
    >
      <div className="mx-2 flex flex-wrap items-center gap-1 rounded-t-xl border border-b-0 bg-muted/40 px-2 py-1 text-xs">
        <MessagesSquare className="size-3.5" />
        <span>发给</span>
        {[{ letter: "all", role: "all" }, ...record.seats].map(({ letter, role }) => (
          <button
            type="button"
            key={letter}
            disabled={busy}
            aria-pressed={target === letter}
            className="min-h-8 rounded px-2 hover:bg-accent aria-pressed:bg-accent"
            onClick={() => setTarget(letter)}
          >
            {letter === "all" ? "全体" : letter + (role === "moderator" ? " 主持" : "")}
          </button>
        ))}
      </div>
      <div className="flex items-end gap-2 rounded-xl border bg-card p-2 shadow-sm">
        <textarea
          aria-label="插话"
          rows={2}
          className="min-w-0 flex-1 resize-none bg-transparent p-1 text-sm"
          placeholder="插话：补充一点，主持人会安排回应"
          value={text}
          disabled={busy}
          onChange={(e) => setText(e.target.value)}
        />
        <button
          type="submit"
          aria-label="发送插话"
          className="rounded-lg bg-foreground p-2 text-background disabled:opacity-40"
          disabled={busy || !text.trim()}
        >
          <ArrowUp className="size-4" />
        </button>
      </div>
    </form>
  );
}

export function DiscussionView({
  id,
  session,
  canEdit,
}: {
  id: string;
  session: string;
  canEdit: boolean;
}) {
  const [target, setTarget] = useState("all");
  const [text, setText] = useState("");
  const [tab, setTab] = useState("stream");
  const [selected, setSelected] = useState("");
  const [confirm, setConfirm] = useState(false);
  const stream = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const client = useQueryClient();
  const key = ["discussion", id, session, getCurrentUserId()];
  const query = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => loadDiscussion(id, session, signal, client.getQueryData(key)),
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
    refetchInterval: (q) => (q.state.status === "error" || q.state.data?.read_only ? false : 4000),
  });
  const action = useMutation({
    mutationFn: (body: Action) => postAction(id, body),
    onSettled: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: key }),
        client.invalidateQueries({ queryKey: ["session-discussions", session] }),
      ]);
    },
  });
  const record = query.data;
  const count = record?.contributions.length;
  const ask = record?.open_ask;
  const approvals = record?.pending_approvals
    ?.map((a) => a.seat_session_id + "/" + a.elicitation_id)
    .join(",");
  useEffect(() => {
    const node = stream.current;
    if (node && follow.current) node.scrollTop = node.scrollHeight;
  }, [count, ask?.ask_id, approvals, record?.status, tab]);
  const back = (
    <Link
      className="shrink-0 text-xs text-muted-foreground hover:underline"
      to={"/c/" + encodeURIComponent(session)}
    >
      返回会话
    </Link>
  );
  if (!record || query.isError || !query.isFetchedAfterMount)
    return (
      <div className="p-5">
        {back}
        <p role="status">{query.error?.message ?? "正在读取讨论…"}</p>
        {query.isError && (
          <button type="button" onClick={() => void query.refetch()}>
            重试
          </button>
        )}
      </div>
    );
  const immutable = record.read_only || record.status === "adjourned" || !canEdit;
  const writable = !immutable && record.status !== "closing";
  const busy = action.isPending;
  const select = (eid: string) => {
    setSelected(eid);
    setTab("record");
  };
  const paused = record.status === "paused";
  const currentAsk = ask && record.status === "asking" ? ask : null;
  return (
    <section
      aria-label="讨论"
      className="@container flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background text-foreground"
    >
      <div className="shrink-0 space-y-2 border-b px-4 py-2 text-sm">
        <div className="flex items-center gap-2">
          {back}
          <span
            className={cn(
              "mr-auto rounded px-2 py-1 text-xs",
              record.status === "asking" ? "bg-amber-500/10 text-amber-600" : "bg-muted",
            )}
          >
            {statusLabel(record)}
          </span>
          {writable && (paused || record.status === "running") && (
            <button
              type="button"
              disabled={busy}
              className="flex items-center gap-1 rounded px-2 py-1.5 hover:bg-accent"
              onClick={() => action.mutate({ action: paused ? "resume" : "pause" })}
            >
              {paused ? <Play className="size-4" /> : <Pause className="size-4" />}
              {paused ? "继续" : "暂停"}
            </button>
          )}
          {writable && (
            <button
              type="button"
              disabled={busy}
              onClick={() => setConfirm(true)}
              className="flex items-center gap-1 rounded-md border px-2 py-1.5 text-destructive"
            >
              <Flag className="size-3.5" />
              散会
            </button>
          )}
        </div>
        {confirm && writable && (
          <div role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border p-2">
            结束讨论并整理总结？
            <button type="button" onClick={() => setConfirm(false)}>
              取消
            </button>
            <button
              type="button"
              className="text-destructive"
              disabled={busy}
              onClick={() =>
                action.mutate({ action: "end" }, { onSuccess: () => setConfirm(false) })
              }
            >
              确认散会
            </button>
          </div>
        )}
        <h2 className="line-clamp-2 font-semibold [overflow-wrap:anywhere]" title={record.question}>
          {record.question}
        </h2>
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <div aria-label="轮次" className="flex gap-0.5">
            {record.max_rounds <= 8 ? (
              Array.from({ length: record.max_rounds }, (_, i) => (
                <span
                  key={i}
                  className={cn(
                    "rounded px-1",
                    i + 1 === record.round
                      ? "bg-primary text-primary-foreground"
                      : i < record.round
                        ? "bg-accent text-foreground"
                        : "bg-muted",
                  )}
                >
                  {i + 1}
                </span>
              ))
            ) : (
              <span>
                {record.round}/{record.max_rounds}
              </span>
            )}
            <span className="rounded bg-muted px-1">收尾</span>
          </div>
          <Clock3 className="size-3.5" />
          <progress
            className="hidden h-1.5 w-20 accent-primary @lg:block"
            aria-label="计时"
            max={record.max_time_s}
            value={record.clock_checkpoint_s}
          />
          {clock(record.clock_checkpoint_s)}/{clock(record.max_time_s)}
          <span className="hidden @lg:inline">
            {record.settings?.at_limit === "ask" ? "到限先问你" : "到限收尾"}
          </span>
          <div className="ml-auto flex flex-wrap gap-1">
            {record.seats.map((seat) => (
              <Link
                className="rounded bg-muted px-1.5 py-1 hover:underline"
                key={seat.letter}
                to={"/c/" + encodeURIComponent(seat.session_id)}
                title={seat.owes_reason ?? seat.state}
              >
                {seat.letter}
                {seat.role === "moderator" ? " 主持" : ""}
                {seat.state === "speaking" ? " · 发言中" : seat.state === "gap" ? " · 缺席" : ""}
              </Link>
            ))}
          </div>
        </div>
      </div>
      <div className="m-2 flex rounded-lg bg-muted p-1 @3xl:hidden">
        {["stream", "record"].map((value, index) => (
          <button
            type="button"
            key={value}
            className="flex flex-1 items-center justify-center gap-1 rounded-md py-1.5 text-sm aria-pressed:bg-accent"
            aria-pressed={tab === value}
            onClick={() => setTab(value)}
          >
            {index ? <BookOpen className="size-4" /> : <MessagesSquare className="size-4" />}
            {index ? "记录" : "发言"}
          </button>
        ))}
      </div>
      {action.isError && (
        <p role="alert" className="px-3 py-2 text-sm text-destructive">
          {action.error.message}
        </p>
      )}
      {action.isSuccess && action.variables.action === "interject" && (
        <p role="status" className="px-3 py-1 text-xs text-muted-foreground">
          已提交给{action.variables.target === "all" ? "全体" : action.variables.target}
        </p>
      )}
      <div className="flex min-h-0 flex-1">
        <div
          className={cn(
            "min-h-0 min-w-0 flex-1 flex-col @3xl:flex",
            tab === "stream" ? "flex" : "hidden",
          )}
        >
          <div
            ref={stream}
            onScroll={(e) => {
              const node = e.currentTarget;
              follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48;
            }}
            className="min-h-0 flex-1 overflow-y-auto"
          >
            <div className="mx-auto max-w-3xl space-y-4 p-4 text-sm [overflow-wrap:anywhere]">
              {!count && <p className="text-muted-foreground">暂无发言</p>}
              {record.contributions.map((entry, i) => (
                <div key={entry.id}>
                  {record.contributions[i - 1]?.round !== entry.round && (
                    <h3 className="mb-3 text-xs text-muted-foreground">第 {entry.round} 轮</h3>
                  )}
                  <div className="flex gap-2">
                    <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-muted font-semibold">
                      {entry.seat_letter}
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="mb-1 flex items-center gap-2 text-xs">
                        <strong>
                          {record.seats.find((s) => s.letter === entry.seat_letter)?.role ===
                          "moderator"
                            ? "主持人"
                            : "席位 " + entry.seat_letter}
                        </strong>
                        <span className="rounded bg-primary/10 px-1.5 py-0.5 text-primary">
                          {stanceLabel[entry.stance] ?? entry.stance}
                        </span>
                        <time className="ml-auto text-muted-foreground">
                          {new Date(entry.created_at).toLocaleTimeString([], {
                            hour: "2-digit",
                            minute: "2-digit",
                          })}
                        </time>
                      </div>
                      <p className="whitespace-pre-wrap leading-relaxed">
                        {entry.text} <EvidenceChips ids={entry.cites} select={select} />
                      </p>
                    </div>
                  </div>
                </div>
              ))}
              {!immutable &&
                record.pending_approvals?.map((approval) => (
                  <DiscussionApproval
                    key={JSON.stringify([
                      approval.seat_session_id,
                      approval.elicitation_id,
                      approval.event.params,
                    ])}
                    approval={approval}
                    refresh={() => void query.refetch()}
                  />
                ))}
              {currentAsk && writable && (
                <div className="space-y-2 rounded-xl border border-amber-500/60 bg-amber-500/5 p-3">
                  <strong>
                    {currentAsk.hit_limits
                      .map((limit) => (limit === "rounds" ? "轮次" : "时间"))
                      .join("和")}
                    到上限
                  </strong>
                  <DiscussionAsk
                    key={currentAsk.ask_id}
                    options={currentAsk.options}
                    disabled={busy}
                    hitLimits={currentAsk.hit_limits}
                    onAnswer={(answer) =>
                      action.mutate({ action: "answer_ask", ask_id: currentAsk.ask_id, ...answer })
                    }
                  />
                </div>
              )}
              {record.summary && (
                <SummaryCard
                  summary={{
                    ...record.summary,
                    question: record.question,
                    starting_session_id: session,
                    discussion_id: id,
                  }}
                  onEvidence={select}
                />
              )}
            </div>
          </div>
          {writable && ["running", "paused", "asking"].includes(record.status) && (
            <Composer
              target={target}
              text={text}
              setText={setText}
              setTarget={setTarget}
              record={record}
              busy={busy}
              send={(body, success) => action.mutate(body, { onSuccess: success })}
            />
          )}
          {immutable && (
            <p className="p-3 text-center text-xs text-muted-foreground">
              {record.read_only ? "讨论已散会 · " : ""}只读
            </p>
          )}
        </div>
        <aside
          aria-label="讨论记录"
          className={cn(
            "min-h-0 w-full overflow-y-auto @3xl:block @3xl:w-80 @3xl:shrink-0 @3xl:border-l",
            tab === "record" ? "block" : "hidden",
          )}
        >
          <RecordPanel record={record} selected={selected} select={select} />
        </aside>
      </div>
    </section>
  );
}

const stanceLabel: Record<string, string> = {
  propose: "提议",
  agree: "同意",
  object: "异议",
  clarify: "澄清",
  interject_reply: "回应你",
};
