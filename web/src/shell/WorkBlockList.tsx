import { ChevronRightIcon } from "lucide-react";
import {
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type ReactNode,
} from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { useNow } from "@/hooks/useNow";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useBoardReadScope } from "@/pages/taskBoard/taskBoardRead";
import { Link, useLocation } from "@/lib/routing";
import type { JournalEntry, StepProgress } from "@/lib/sessionJournal";
import {
  boardWorkLink,
  fetchWorkBlocks,
  groupedSteps,
  matchesWorkSnapshot,
  olderCompletion,
  workLayout,
  type WorkSnapshot,
} from "@/lib/workBlocks";
import { openTasksTab } from "@/store/sessionTasksActions";

function useSnapshot(session: string, version: string, enabled = true) {
  const [snapshot, setSnapshot] = useState<{ data: WorkSnapshot; at: number; key: string }>();
  const [failed, setFailed] = useState(false);
  const key = useBoardReadScope() + ":" + session;
  const cache = useContext(QueryClientContext)?.getQueryCache();
  useEffect(() => {
    if (!enabled) {
      setSnapshot(undefined);
      return;
    }
    let generation = 0;
    let running = false;
    let disposed = false;
    function refresh() {
      const request = ++generation;
      if (document.hidden) {
        setSnapshot(undefined);
        return;
      }
      if (running) return;
      running = true;
      setFailed(false);
      void fetchWorkBlocks(session)
        .then((data) => {
          if (generation === request) setSnapshot({ data, at: Date.now(), key });
        })
        .catch(() => {
          if (generation === request) {
            setSnapshot(undefined);
            setFailed(true);
          }
        })
        .finally(() => {
          running = false;
          if (!disposed && request !== generation && !document.hidden) refresh();
        });
    }
    refresh();
    const unsubscribe = cache?.subscribe((event) => {
      if (
        event.type !== "updated" ||
        !["invalidate", "success", "error"].includes(event.action.type)
      )
        return;
      const [kind, id] = event.query.queryKey;
      if (kind === "permissions" || (kind === "taskBoard" && id === "list")) {
        setSnapshot(undefined);
        refresh();
      }
    });
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("online", refresh);
    return () => {
      generation++;
      disposed = true;
      unsubscribe?.();
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("online", refresh);
    };
  }, [session, key, version, cache, enabled]);
  return { snapshot: snapshot?.key === key ? snapshot : undefined, failed };
}

const states: Record<string, string> = {
  empty: "No steps",
  started: "In progress",
  waiting: "Waiting",
  ready: "Ready",
  needs_input: "Needs input",
  failed: "Failed",
  paused: "Paused",
  unverified: "Needs verification",
  done: "Completed",
  pending: "Pending",
  queued: "Queued",
};

// Only the last departure from Tasks needs restoration. Never cache journal data or
// carry the selection across accounts, history entries, or plan revisions.
let departure:
  | {
      scope: string;
      entry: string;
      open: Record<string, boolean>;
      showAll: boolean;
      scroll: number;
      link: string;
    }
  | undefined;

function useWorkReturn(session: string, plan: JournalEntry) {
  const scope = JSON.stringify([useBoardReadScope(), session, plan.id]);
  const entry = useLocation().key;
  const saved = useMemo(
    () => (departure?.entry === entry && departure.scope === scope ? departure : undefined),
    [entry, scope],
  );
  return { scope, entry, saved };
}

/** Consume a board link after the destination journal has loaded. */
export function WorkStepTarget({
  session,
  plan,
  progress,
}: {
  session: string;
  plan: JournalEntry;
  progress: readonly StepProgress[];
}) {
  const location = useLocation();
  const { saved } = useWorkReturn(session, plan);
  const params = new URLSearchParams(location.search);
  const step = params.get("workStep");
  const matches =
    step &&
    params.get("lineage") === plan.content.lineage_id &&
    progress.some((row) => row.step.id === step);
  useEffect(() => {
    if (saved) openTasksTab(session);
    else if (matches && step) openTasksTab(session, step);
  }, [matches, step, session, saved]);
  return step && !matches ? <span role="status">Source unavailable</span> : null;
}

export function WorkBlockList({
  enabled = true,
  hidden = false,
  plan,
  session,
  progress,
  selected,
  renderRows,
  version,
}: {
  plan: JournalEntry;
  session: string;
  progress: readonly StepProgress[];
  selected: string | null;
  renderRows: (rows: readonly StepProgress[], labels?: Map<string, string>) => ReactNode;
  enabled?: boolean;
  hidden?: boolean;
  version: string;
}) {
  const { snapshot, failed } = useSnapshot(session, version, enabled);
  const { scope, entry, saved } = useWorkReturn(session, plan);
  // Opening the mobile drawer replaces the history key when clearing file parameters.
  // Keep the matched entry through that replace, still bound to this viewer and plan.
  const [arrival] = useState(saved);
  const [open, setOpen] = useState<Record<string, boolean>>(saved?.open ?? {});
  const [showAll, setShowAll] = useState(saved?.showAll ?? false);
  const list = useRef<HTMLElement>(null);
  function remember(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
      return;
    const panel = list.current?.closest("[data-tasks-scroll]");
    if (panel)
      departure = {
        scope,
        entry,
        open,
        showAll,
        scroll: panel.scrollTop,
        link: event.currentTarget.href,
      };
  }
  const clock = useNow().getTime();
  const data =
    snapshot && matchesWorkSnapshot(snapshot.data, plan, progress) ? snapshot.data : undefined;
  useLayoutEffect(() => {
    if (!arrival || arrival.scope !== scope || departure !== arrival || (!snapshot && !failed))
      return;
    const panel = list.current?.closest("[data-tasks-scroll]");
    if (!panel || !list.current) return;
    const link = [...list.current.querySelectorAll("a")].find((a) => a.href === arrival.link);
    panel.scrollTop = arrival.scroll;
    link?.focus({ preventScroll: true });
    departure = undefined;
  }, [arrival, scope, snapshot, failed]);
  const now = data && snapshot ? data.server_time + Math.max(0, clock - snapshot.at) / 1000 : 0;
  const { groups, ungrouped } = groupedSteps(workLayout(plan), progress);
  const active = selected && groups.find((g) => g.block.steps.includes(selected))?.block.block_id;
  useEffect(() => {
    if (active) {
      setOpen((prev) => (prev[active] ? prev : { ...prev, [active]: true }));
      if (progress.some((row) => row.step.id === selected && olderCompletion(row, now)))
        setShowAll(true);
    }
  }, [active, selected, progress, now]);
  if (hidden) return null;
  const cards = progress.filter((row) => row.derivedUserCardWait);
  const labels = new Map<string, string>();
  for (const { rows, number } of groups) {
    rows.forEach((row, index) => labels.set(row.step.id, `${number}-${index + 1}`));
  }
  const loose = ungrouped.filter((row) => !row.derivedUserCardWait);
  const old = groups.reduce(
    (n, g) => n + g.rows.filter((row) => olderCompletion(row, now)).length,
    0,
  );
  const details = new Map(data?.items.map((item) => [item.block_id, item]));
  return (
    <section
      ref={list}
      data-work-groups=""
      aria-label="Work groups"
      aria-busy={!snapshot && !failed}
      data-revision={data?.revision}
      className="min-w-0 space-y-1"
    >
      {cards.length > 0 && <ol className="flex flex-col">{renderRows(cards, labels)}</ol>}
      {(failed || (snapshot && !data)) && (
        <p role="status" className="px-2 text-xs text-muted-foreground">
          Source unavailable
        </p>
      )}
      {old > 0 && (
        <button
          type="button"
          className="px-2 py-1 text-xs text-link hover:underline"
          aria-pressed={showAll}
          onClick={() => setShowAll(!showAll)}
        >
          {showAll ? "Last 48 hours" : `Show all · ${old} older`}
        </button>
      )}
      {groups.map(({ block, rows, number }) => {
        const id = block.block_id;
        const detail = details.get(id);
        const show =
          active === id ||
          (open[id] ??
            rows.some((row) => ["running", "failed", "needs_input"].includes(row.state)));
        const visible = rows.filter(
          (row) =>
            !row.derivedUserCardWait &&
            (showAll || row.step.id === selected || !olderCompletion(row, now)),
        );
        const done = detail?.done ?? rows.filter((row) => row.state === "done").length;
        return (
          <div key={id} className="min-w-0 border-b border-border/60 pb-1">
            <div className="flex min-w-0 items-center gap-1">
              <button
                type="button"
                className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-2 py-2 text-left text-sm hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
                aria-expanded={show}
                onClick={() => setOpen({ ...open, [id]: !show })}
              >
                <ChevronRightIcon
                  aria-hidden
                  className={`size-4 shrink-0 ${show ? "rotate-90" : ""}`}
                />
                <span className="text-xs tabular-nums text-muted-foreground">{number}</span>
                <span className="min-w-0 flex-1 wrap-anywhere font-medium">{block.title}</span>
                <span className="text-xs tabular-nums text-muted-foreground">
                  {done}/{rows.length}
                </span>
              </button>
              {data?.lineage_id && (
                <Link
                  className="px-2 py-1 text-xs text-link hover:underline"
                  to={boardWorkLink(session, data.lineage_id, id)}
                  onClick={remember}
                  aria-label={`Open ${block.title} on board`}
                >
                  Board
                </Link>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2 px-8 text-xs text-muted-foreground">
              {block.kind === "management" && <span>Management</span>}
              {detail && (
                <span className={detail.state === "failed" ? "text-destructive" : undefined}>
                  {states[detail.state]}
                </span>
              )}
              {detail?.restricted && <span>Restricted dependency</span>}
              {show && detail?.owner_session && detail.owner_session !== session && (
                <Link className="text-link" to={`/c/${encodeURIComponent(detail.owner_session)}`}>
                  {detail.owner_archived ? "Archived owner" : "Owner"}
                </Link>
              )}
              {show &&
                detail?.task_refs.map((ref) => {
                  const pair = JSON.stringify([ref.source_id, ref.uid]);
                  return (
                    <Link
                      className="break-all text-link hover:underline"
                      key={pair}
                      onClick={remember}
                      to={`/task-board?${new URLSearchParams({ detail: pair })}`}
                    >
                      {ref.uid}
                    </Link>
                  );
                })}
            </div>
            {show && detail && <p className="px-8 py-1 text-xs wrap-anywhere">{detail.outcome}</p>}
            {show && <ol className="flex flex-col">{renderRows(visible, labels)}</ol>}
            {show && !visible.length && !rows.some((row) => row.derivedUserCardWait) && (
              <p className="px-8 py-1 text-xs text-muted-foreground">
                {rows.length ? "Older than 48 hours" : "No steps yet"}
              </p>
            )}
          </div>
        );
      })}
      {loose.length > 0 && (
        <>
          <h4 className="px-2 pt-2 text-sm font-medium">Ungrouped</h4>
          <ol>{renderRows(loose)}</ol>
        </>
      )}
    </section>
  );
}

interface BoardWorkProps {
  session: string;
  fallback: ReactNode;
  version: string;
  task?: string;
}

export function BoardWorkBlocks(props: BoardWorkProps) {
  const info = useServerInfo();
  if (info === "loading" || !info.session_journal || !isFeatureEnabled(info, "workflows"))
    return props.fallback;
  return <BoardGroups {...props} />;
}

function BoardGroups({ session, fallback, version, task }: BoardWorkProps) {
  const { snapshot, failed } = useSnapshot(session, version);
  const params = new URLSearchParams(useLocation().search);
  const target =
    !task && params.get("detail") === "session:" + session ? params.get("block") : null;
  const selected = useRef<HTMLElement>(null);
  const data = snapshot?.data;
  const focused = useRef<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  const clock = useNow().getTime();
  const now = data && snapshot ? data.server_time + Math.max(0, clock - snapshot.at) / 1000 : 0;
  const older = (step: WorkSnapshot["items"][number]["step_details"][number]) => {
    const completed = step.completed_at ?? step.updated_at;
    return step.status === "done" && completed !== null && completed < now - 48 * 3600;
  };
  useEffect(() => {
    if (!target || !selected.current) focused.current = null;
    if (target && data && selected.current && focused.current !== target) {
      selected.current.focus({ preventScroll: true });
      selected.current.scrollIntoView?.({ block: "center" });
      focused.current = target;
    }
  }, [target, data]);
  if (
    target &&
    (failed ||
      (data &&
        (data.lineage_id !== params.get("lineage") ||
          !data.items.some((item) => item.block_id === target))))
  )
    return <p role="status">Source unavailable</p>;
  if (!data?.items.length) return target ? null : fallback;
  const matches = (block: WorkSnapshot["items"][number]) =>
    !task || block.task_refs.some((ref) => JSON.stringify([ref.source_id, ref.uid]) === task);
  if (!data.items.some(matches)) return fallback;
  function stepLink(step: WorkSnapshot["ungrouped"][number], number?: string) {
    const destination = new URLSearchParams({ workStep: step.id, lineage: data?.lineage_id ?? "" });
    return (
      <Link
        key={step.id}
        to={`/c/${encodeURIComponent(session)}?${destination}`}
        className="block break-words py-1 text-sm text-link hover:underline"
      >
        {number && number + " · "}
        {step.name} · {states[step.status]}
        {step.waiting_on.length > 0 && ` · Waiting on ${step.waiting_on.join(", ")}`}
      </Link>
    );
  }
  return (
    <section aria-label="Work groups" data-revision={data.revision}>
      {data.items.some((block) => matches(block) && block.step_details.some(older)) && (
        <button
          type="button"
          aria-pressed={showAll}
          className="py-1 text-xs text-link"
          onClick={() => setShowAll(!showAll)}
        >
          {showAll ? "Last 48 hours" : "Show all"}
        </button>
      )}
      {data.items.map(
        (block, index) =>
          matches(block) && (
            <details
              key={block.block_id}
              open={
                !!task ||
                target === block.block_id ||
                ["failed", "needs_input", "started"].includes(block.state)
              }
              className="border-b border-border py-2"
            >
              <summary
                ref={target === block.block_id ? selected : undefined}
                className="cursor-pointer text-sm wrap-anywhere font-medium"
              >
                {String(index + 1).padStart(2, "0")} · {block.title} · {block.done}/{block.total}
              </summary>
              <p className="my-1 break-words text-xs text-muted-foreground">
                {block.project_id} / {block.series_id} · {states[block.state]}
              </p>
              <p className="my-1 break-words text-sm">{block.outcome}</p>
              {block.restricted && <span>Restricted dependency</span>}
              {block.step_details.map((step, i) =>
                !showAll && older(step)
                  ? null
                  : stepLink(step, `${String(index + 1).padStart(2, "0")}-${i + 1}`),
              )}
            </details>
          ),
      )}
      {!task && data.ungrouped.length > 0 && (
        <>
          <h4 className="font-medium">Ungrouped</h4>
          {data.ungrouped.map((step) => stepLink(step))}
        </>
      )}
    </section>
  );
}
