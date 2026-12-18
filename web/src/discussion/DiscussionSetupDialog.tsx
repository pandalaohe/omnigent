import { useMutation, useQueryClient } from "@tanstack/react-query";
import { MessagesSquare, Minus, Play, Plus, ShieldCheck, X } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Switch } from "@/components/ui/switch";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useChildSessions } from "@/hooks/useChildSessions";
import { useConversations, type Conversation } from "@/hooks/useConversations";
import { useHosts, type Host } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { useNavigate } from "@/lib/routing";
import {
  createDiscussion,
  discussionUrl,
  type DiscussionSetup,
  type Sourcing,
  type SeatSource,
} from "./api";

const modes = [
  ["reuse", "尽量沿用已有会话", "手上的活先做完再入席"],
  ["starter", "由发起会话决定", "沿用空闲会话，正忙的改开新会话"],
  ["fresh_others", "除发起会话外都用新会话", "发起会话主持，其余席位都新开"],
  ["fresh_all", "全部用新会话（含主持）", "连主持也新开，发起会话只收总结"],
] as const;

type Candidate = Pick<Conversation, "id" | "title" | "agent_name" | "host_id" | "workspace"> & {
  busy?: boolean;
};
type Seat =
  | { existing: Candidate }
  | { fresh: { agent_id?: string; host_id?: string; workspace?: string }; name: string };
const field = "min-h-9 w-full min-w-0 rounded-lg border bg-background px-2 py-1 text-sm";
const letter = (index: number) => String.fromCharCode(65 + index);
const newSeat = (): Seat => ({ fresh: {}, name: "默认智能体" });

function Stepper({
  title,
  value,
  min,
  max,
  change,
}: {
  title: string;
  value: number;
  min: number;
  max: number;
  change: (value: number) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-2 rounded-lg border px-2 py-1 sm:flex-col">
      <span className="text-xs text-muted-foreground">{title}</span>
      <div className="flex items-center gap-3">
        <Button
          type="button"
          variant="outline"
          size="icon-sm"
          aria-label={"减少" + title}
          disabled={value <= min}
          onClick={() => change(value - 1)}
        >
          <Minus />
        </Button>
        <output className="w-5 text-center font-semibold tabular-nums" aria-label={title}>
          {value}
        </output>
        <Button
          type="button"
          variant="outline"
          size="icon-sm"
          aria-label={"增加" + title}
          disabled={value >= max}
          onClick={() => change(value + 1)}
        >
          <Plus />
        </Button>
      </div>
    </div>
  );
}

function NewSeatForm({
  hosts,
  starter,
  add,
}: {
  hosts: Host[];
  starter: Conversation;
  add: (seat: Seat) => void;
}) {
  const agents = selectableSessionAgents(useAvailableAgents().data ?? []);
  const [agent, setAgent] = useState("");
  const [host, setHost] = useState(starter.host_id ?? "");
  const [workspace, setWorkspace] = useState(starter.worktree || starter.workspace || "");
  const selectedHost = hosts.find((row) => row.host_id === host);
  const selectedAgent = agents.find((row) => row.id === agent);
  return (
    <div className="grid gap-2 p-3 text-xs sm:grid-cols-2">
      <label>
        智能体
        <select className={field} value={agent} onChange={(e) => setAgent(e.target.value)}>
          <option value="">默认智能体</option>
          {agents.map((row) => (
            <option key={row.id} value={row.id}>
              {row.display_name || row.name}
            </option>
          ))}
        </select>
      </label>
      <label>
        主机
        <select
          className={field}
          value={host}
          onChange={(e) => {
            const id = e.target.value;
            setHost(id);
            setWorkspace(hosts.find((row) => row.host_id === id)?.default_workspace ?? "");
          }}
        >
          {!starter.host_id && <option value="">默认主机</option>}
          {hosts.map((row) => (
            <option key={row.host_id} value={row.host_id} disabled={row.status === "offline"}>
              {row.name}
              {row.status === "offline" && " · 离线"}
            </option>
          ))}
        </select>
      </label>
      <label className="sm:col-span-2">
        工作区
        <input
          className={field}
          placeholder="默认工作区"
          maxLength={4096}
          value={workspace}
          onChange={(e) => setWorkspace(e.target.value)}
        />
      </label>
      <Button
        type="button"
        size="sm"
        className="sm:col-span-2"
        disabled={(!!host && selectedHost?.status !== "online") || (!!agent && !selectedAgent)}
        onClick={() =>
          add({
            fresh: {
              agent_id: agent || undefined,
              host_id: host || undefined,
              workspace: workspace.trim() || undefined,
            },
            name: selectedAgent?.display_name || selectedAgent?.name || "默认智能体",
          })
        }
      >
        <Plus />
        加入这个新席位
      </Button>
    </div>
  );
}

function SeatPicker({
  starter,
  hosts,
  childrenRows,
  used,
  onlyNew,
  add,
  close,
}: {
  starter: Conversation;
  hosts: Host[];
  childrenRows: Candidate[];
  used: Set<string>;
  onlyNew: boolean;
  add: (seat: Seat) => void;
  close: () => void;
}) {
  const [fresh, setFresh] = useState(onlyNew);
  const [search, setSearch] = useState("");
  const sessions = useConversations("", false, { enabled: !onlyNew }, undefined, "mine");
  const candidates = new Map(childrenRows.map((row) => [row.id, row]));
  for (const page of sessions.data?.pages ?? [])
    for (const row of page.data) {
      if (
        row.archived ||
        (row.permission_level ?? 2) < 2 ||
        (row.owner && starter.owner && row.owner !== starter.owner)
      )
        continue;
      candidates.set(row.id, {
        ...row,
        busy:
          (row.foreground_status ?? row.status) === "running" || !!row.pending_elicitations_count,
      });
    }
  const matches = [...candidates.values()].filter(
    (row) =>
      !used.has(row.id) &&
      [row.title, row.agent_name, hosts.find((h) => h.host_id === row.host_id)?.name]
        .join(" ")
        .toLowerCase()
        .includes(search.trim().toLowerCase()),
  );
  return (
    <div className="border-t bg-muted/30">
      <div className="flex items-center justify-between px-2">
        {onlyNew ? (
          <strong>当场新开一个席位</strong>
        ) : (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => setFresh(!fresh)}
            aria-expanded={fresh}
          >
            <Plus />
            当场新开一个席位
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="关闭席位选择"
          onClick={close}
        >
          <X />
        </Button>
      </div>
      {fresh && <NewSeatForm hosts={hosts} starter={starter} add={add} />}
      {!onlyNew && (
        <div className="p-2">
          <input
            aria-label="搜索要加入的会话"
            placeholder="搜索会话、智能体或主机"
            className={field}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <div className="max-h-48 overflow-y-auto">
            {!matches.length && !sessions.isLoading && (
              <p className="p-2 text-xs text-muted-foreground">没有匹配的会话</p>
            )}
            {matches.map((row) => {
              const host = hosts.find((h) => h.host_id === row.host_id);
              return (
                <button
                  type="button"
                  key={row.id}
                  className="flex min-h-10 w-full items-center gap-2 rounded p-2 text-left hover:bg-accent disabled:opacity-60"
                  disabled={host?.status === "offline"}
                  onClick={() => add({ existing: row })}
                >
                  <span className="min-w-0 flex-1 truncate">{row.title || "未命名会话"}</span>
                  <span className="max-w-1/2 truncate text-xs text-muted-foreground">
                    {host?.status === "offline"
                      ? "主机离线"
                      : [row.agent_name, host?.name].filter(Boolean).join(" · ")}
                  </span>
                </button>
              );
            })}
            {sessions.hasNextPage && (
              <button
                type="button"
                disabled={sessions.isFetchingNextPage}
                onClick={() => void sessions.fetchNextPage()}
              >
                更多会话
              </button>
            )}
            {sessions.isError && (
              <button type="button" onClick={() => void sessions.refetch()}>
                会话加载失败，重试
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export function DiscussionSetupDialog({
  starter,
  close,
}: {
  starter: Conversation;
  close: () => void;
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const { children, isLoading, error: childrenError } = useChildSessions(starter.id);
  const {
    data: hosts = [],
    isLoading: loadingHosts,
    isError: hostsError,
    refetch: reloadHosts,
  } = useHosts({ includeSandbox: true });
  const childrenRows = children
    .filter((row) => !row.archived)
    .map((row) => ({ ...row, workspace: row.cwd }));
  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState<Sourcing>("starter");
  const [selected, setSelected] = useState<Seat[] | null>(null);
  const [initialChildren, setInitialChildren] = useState<Candidate[] | null>(null);
  const [moderator, setModerator] = useState(0);
  const [picker, setPicker] = useState(false);
  const [maxSeats, setMaxSeats] = useState(6);
  const [rounds, setRounds] = useState(5);
  const [minutes, setMinutes] = useState(10);
  const [ask, setAsk] = useState(true);
  const [resolved, setResolved] = useState(true);
  const [noChange, setNoChange] = useState(true);
  const loading = isLoading || loadingHosts;
  const defaults: Seat[] = [{ existing: starter }];
  // A background refresh may change availability, never the people in this draft.
  if (!loading && initialChildren === null) {
    setInitialChildren(
      childrenRows
        .filter(
          (child) => !hosts.some((h) => h.host_id === child.host_id && h.status === "offline"),
        )
        .slice(0, 2),
    );
  }
  for (const child of initialChildren ?? []) {
    defaults.push({ existing: child });
  }
  if (mode !== "reuse") {
    while (defaults.length < 3) defaults.push(newSeat());
  }
  const seats = selected ?? defaults;
  const onlyNew = mode === "fresh_all" || mode === "fresh_others";
  const sources: SeatSource[] = seats.map((seat, index) => {
    if ("fresh" in seat) return { create: seat.fresh };
    if (mode === "fresh_all" || (mode === "fresh_others" && index !== 0)) return { create: {} };
    return { session_id: seat.existing.id, auto_source: index !== 0 && mode === "starter" };
  });
  const used = new Set(
    sources.flatMap((source) => ("session_id" in source ? [source.session_id] : [])),
  );
  const offline = (seat: Seat, index: number) => {
    const source = sources[index];
    const host =
      "create" in source
        ? (source.create.host_id ?? starter.host_id)
        : "existing" in seat
          ? seat.existing.host_id
          : undefined;
    return hosts.some((row) => row.host_id === host && row.status === "offline");
  };
  const create = useMutation({
    mutationFn: createDiscussion,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["session-discussions", starter.id] });
    },
  });
  const start = () => {
    const setup: DiscussionSetup = {
      starting_session_id: starter.id,
      question: question.trim(),
      seats: sources.map((source, i) => ({
        ...source,
        letter: letter(i),
        role: i === moderator ? "moderator" : "member",
      })),
      settings: {
        seat_sourcing: mode,
        max_seats: maxSeats,
        max_rounds: rounds,
        max_minutes: minutes,
        at_limit: ask ? "ask" : "cut",
        early_stop_resolved: resolved,
        early_stop_no_change: noChange,
      },
    };
    create.mutate(setup, {
      onSuccess: ({ id }) => {
        close();
        navigate(discussionUrl(starter.id, id));
      },
    });
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !create.isPending) close();
      }}
    >
      <DialogContent
        aria-describedby={undefined}
        showCloseButton={!create.isPending}
        className="max-h-[96dvh] max-w-full grid-rows-[auto_minmax(0,1fr)_auto] gap-0 overflow-hidden rounded-xl border p-0 sm:max-h-[90dvh] sm:max-w-[600px]"
      >
        <DialogTitle className="flex items-center gap-2 px-5 py-4">
          <MessagesSquare className="size-5" />
          发起讨论
        </DialogTitle>
        <fieldset
          disabled={create.isPending}
          className="min-h-0 min-w-0 space-y-4 overflow-y-auto px-5 pb-4 text-sm"
        >
          <label className="block font-medium">
            问题
            <textarea
              className={field + " mt-1.5 py-2 font-normal"}
              rows={2}
              maxLength={8192}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
            />
          </label>
          <fieldset>
            <legend className="mb-2 font-medium">席位来源</legend>
            <div className="grid gap-1.5 sm:grid-cols-2">
              {modes.map(([value, title, help]) => (
                <label
                  key={value}
                  className="flex cursor-pointer items-start gap-2 rounded-lg border p-2.5 has-checked:border-primary has-checked:bg-primary/10"
                >
                  <input
                    type="radio"
                    name="discussion-mode"
                    className="mt-1 accent-primary"
                    checked={mode === value}
                    onChange={() => {
                      setMode(value);
                      setModerator(0);
                      setPicker(false);
                    }}
                  />
                  <span>
                    <strong className="text-[13px] font-medium">{title}</strong>
                    <small className="block text-xs text-muted-foreground">{help}</small>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>
          <section>
            <h3 className="mb-2 font-medium">
              席位{" "}
              <span className="text-xs font-normal text-muted-foreground">
                至少 3 个，含主持人 · {seats.length}/{maxSeats}
              </span>
            </h3>
            {hostsError && (
              <button type="button" className="text-destructive" onClick={() => void reloadHosts()}>
                主机加载失败，重试
              </button>
            )}
            {childrenError && !onlyNew && (
              <p role="alert">子会话加载失败，请核对下方席位后再开始。</p>
            )}
            <div className="divide-y overflow-hidden rounded-lg border">
              {loading ? (
                <p className="p-3">正在读取席位…</p>
              ) : (
                seats.map((seat, i) => {
                  const source = sources[i];
                  const row =
                    "existing" in seat
                      ? (childrenRows.find((child) => child.id === seat.existing.id) ??
                        seat.existing)
                      : null;
                  const fresh = "create" in source;
                  const hostId = fresh ? source.create.host_id || starter.host_id : row?.host_id;
                  const agent = fresh
                    ? "fresh" in seat
                      ? seat.name
                      : "默认智能体"
                    : row?.agent_name;
                  const workspace = fresh ? source.create.workspace : row?.workspace;
                  return (
                    <div key={letter(i)} className="flex items-center gap-2 px-2.5 py-3">
                      <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-muted font-semibold">
                        {letter(i)}
                      </span>
                      <div className="min-w-0 flex-1 text-xs text-muted-foreground">
                        <strong className="block truncate text-sm font-medium text-foreground">
                          {fresh ? "新会话" : row?.title || "未命名会话"}
                          {i === 0 && (fresh ? " · 本会话只收总结" : " · 本会话")}
                        </strong>
                        <div className="truncate" title={workspace ?? undefined}>
                          {[agent, hosts.find((h) => h.host_id === hostId)?.name, workspace]
                            .filter(Boolean)
                            .join(" · ")}
                        </div>
                        {offline(seat, i) ? (
                          <span className="text-destructive">主机离线</span>
                        ) : fresh ? (
                          "开始时新开，主机过载时排队，散会后归档"
                        ) : source.auto_source ? (
                          row?.busy ? (
                            "正忙，预计改开新会话"
                          ) : (
                            "空闲时沿用，正忙时改开新会话"
                          )
                        ) : (
                          "当前回合结束后入席"
                        )}
                      </div>
                      <label className="flex items-center gap-1 text-xs">
                        <input
                          type="radio"
                          className="accent-primary"
                          name="discussion-moderator"
                          aria-label={letter(i) + " 主持"}
                          checked={moderator === i}
                          onChange={() => {
                            setSelected(seats);
                            setModerator(i);
                            if (mode === "fresh_others" && i !== 0) setMode("fresh_all");
                          }}
                        />
                        主持
                      </label>
                      {i > 0 && (
                        <Button
                          type="button"
                          size="icon-sm"
                          variant="ghost"
                          aria-label={"移出席位 " + letter(i)}
                          onClick={() => {
                            setSelected(seats.filter((_, index) => index !== i));
                            setModerator(
                              moderator === i ? 0 : moderator > i ? moderator - 1 : moderator,
                            );
                          }}
                        >
                          <X />
                        </Button>
                      )}
                    </div>
                  );
                })
              )}
              {!loading &&
                seats.length < maxSeats &&
                (picker ? (
                  <SeatPicker
                    starter={starter}
                    hosts={hosts}
                    childrenRows={childrenRows}
                    used={used}
                    onlyNew={onlyNew}
                    close={() => setPicker(false)}
                    add={(seat) => {
                      setSelected([...seats, seat]);
                      setPicker(false);
                    }}
                  />
                ) : (
                  <button
                    type="button"
                    className="flex w-full items-center gap-2 p-3 text-left text-muted-foreground hover:bg-accent"
                    onClick={() => setPicker(true)}
                  >
                    <Plus className="size-4" />
                    {onlyNew ? "添加新席位" : "添加席位（已有会话或新开）"}
                  </button>
                ))}
            </div>
          </section>
          <section>
            <h3 className="mb-2 font-medium">
              上限{" "}
              <span className="text-xs font-normal text-muted-foreground">
                轮数和时间，谁先到算谁
              </span>
            </h3>
            <div className="grid gap-2 sm:grid-cols-3">
              <Stepper
                title="席位上限"
                value={maxSeats}
                min={Math.max(3, seats.length)}
                max={8}
                change={setMaxSeats}
              />
              <Stepper title="轮数" value={rounds} min={2} max={8} change={setRounds} />
              <Stepper title="时间（分钟）" value={minutes} min={5} max={30} change={setMinutes} />
            </div>
            <label className="mt-2 flex items-center gap-2 whitespace-nowrap">
              到上限时
              <select
                className={field}
                value={ask ? "ask" : "cut"}
                onChange={(e) => setAsk(e.target.value === "ask")}
              >
                <option value="ask">先问我：再加一轮、加时或收尾</option>
                <option value="cut">直接收尾散会</option>
              </select>
            </label>
          </section>
          <section className="space-y-3">
            <h3 className="font-medium">提前结束</h3>
            <label className="flex items-center gap-2">
              <Switch checked={resolved} onCheckedChange={setResolved} />
              异议都解决或记为保留意见
            </label>
            <label className="flex items-center gap-2">
              <Switch checked={noChange} onCheckedChange={setNoChange} />
              连续两轮没有新进展
            </label>
          </section>
          <p className="flex gap-2 text-xs text-muted-foreground">
            <ShieldCheck className="size-4 shrink-0" />
            沿用各席位自己的权限模式。等待批准也计时，工具结果可作为证据。总结发回本会话。
          </p>
        </fieldset>
        <div className="border-t px-4 py-3">
          {create.isError && (
            <p role="alert" className="mb-2 text-sm text-destructive [overflow-wrap:anywhere]">
              {create.error.message}
            </p>
          )}
          <div className="flex items-center gap-2">
            <p className="mr-auto text-xs text-muted-foreground">
              参会期间其他事项暂存，散会后继续
            </p>
            <Button type="button" variant="outline" disabled={create.isPending} onClick={close}>
              取消
            </Button>
            <Button
              type="button"
              disabled={
                loading ||
                hostsError ||
                !question.trim() ||
                seats.length < 3 ||
                seats.some(offline) ||
                create.isPending
              }
              onClick={start}
            >
              <Play />
              {create.isPending ? "正在发起…" : "开始讨论"}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}
