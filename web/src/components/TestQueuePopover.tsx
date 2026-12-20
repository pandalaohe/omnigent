import { useId, useMemo, useState, type ReactNode } from "react";
import { ChevronDownIcon, ChevronRightIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { TestEnvironmentsState } from "@/hooks/useTestEnvironments";
import { summarizeTestEnvironments, type TestQueueGroup } from "@/lib/testQueueGroups";
import type { TestRun } from "@/lib/testEnvironmentsApi";

const MAX_VISIBLE_MEMBERS = 20;

function formatClock(ms: number, withSeconds = false): string {
  const date = new Date(ms);
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  if (!withSeconds) return `${hours}:${minutes}`;
  return `${hours}:${minutes}:${String(date.getSeconds()).padStart(2, "0")}`;
}

function formatIsoClock(value: string | null, withSeconds = false): string | null {
  if (value === null) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? formatClock(ms, withSeconds) : null;
}

function elapsedMinutes(startedAt: string | null, nowMs: number): number | null {
  if (startedAt === null) return null;
  const startMs = Date.parse(startedAt);
  if (!Number.isFinite(startMs)) return null;
  return Math.max(0, Math.floor((nowMs - startMs) / 60_000));
}

function queueTitle(totalGroups: number, totalShards: number): string {
  return `Test queue · ${totalGroups} groups (${totalShards} shards)`;
}

function groupCountsLabel(group: TestQueueGroup): string {
  return `${group.runningCount} running · ${group.queuedCount} queued shards`;
}

function MemberRow({ run, nowMs }: { run: TestRun; nowMs: number }) {
  const minutes = elapsedMinutes(run.started_at, nowMs);
  const startedClock = formatIsoClock(run.started_at);
  return (
    <li
      className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-xs"
      data-testid="test-queue-member"
    >
      <span className="min-w-0 wrap-anywhere">{run.label}</span>
      <span className="text-muted-foreground">
        {run.status === "running"
          ? `running${startedClock ? ` · started ${startedClock}` : ""}${minutes !== null ? ` · ${minutes} min` : ""}`
          : `queued${run.rank !== null ? ` · #${run.rank}` : ""}`}
      </span>
      {run.link !== null && (
        <a
          href={run.link.url}
          target="_blank"
          rel="noreferrer noopener"
          className="underline"
          onClick={(event) => event.stopPropagation()}
        >
          {run.link.label}
        </a>
      )}
    </li>
  );
}

function GroupRow({ group, nowMs }: { group: TestQueueGroup; nowMs: number }) {
  const oldestClock =
    group.oldestStartMs !== null && Number.isFinite(group.oldestStartMs)
      ? formatClock(group.oldestStartMs)
      : null;
  const oldestMinutes =
    group.oldestStartMs !== null && Number.isFinite(group.oldestStartMs)
      ? Math.max(0, Math.floor((nowMs - group.oldestStartMs) / 60_000))
      : null;
  const hiddenMembers = Math.max(0, group.members.length - MAX_VISIBLE_MEMBERS);
  return (
    <li data-testid="test-queue-group">
      <details className="group/queue">
        <summary className="flex min-h-12 cursor-pointer list-none items-start gap-2 px-3 py-2 outline-none hover:bg-muted/40 focus-visible:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset [&::-webkit-details-marker]:hidden">
          <span className="min-w-0 flex-1">
            <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
              <span
                className="min-w-0 font-medium wrap-anywhere"
                data-testid="test-queue-group-label"
              >
                {group.label}
              </span>
              <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">
                {group.environmentLabel}
              </span>
              <span className="text-xs text-muted-foreground">
                {group.task === null ? "unlinked group" : `Task ${group.task}`}
              </span>
            </span>
            <span
              className="mt-1 block text-xs font-medium tabular-nums text-foreground/90"
              data-testid="test-queue-group-counts"
            >
              {groupCountsLabel(group)}
            </span>
            <span className="mt-0.5 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
              {group.runningCount > 0 && (
                <span data-testid="test-queue-group-oldest">
                  oldest start {oldestClock ?? "—"}
                  {oldestMinutes !== null ? ` · ${oldestMinutes} min` : ""}
                </span>
              )}
              {group.queuedCount > 0 && (
                <span data-testid="test-queue-group-first-rank">
                  first member {group.firstQueuedRank === null ? "—" : `#${group.firstQueuedRank}`}
                </span>
              )}
              {group.runningCount > 0 && (
                <span data-testid="test-queue-group-resources">Resources not reported</span>
              )}
              {group.link !== null && (
                <a
                  href={group.link.url}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="underline"
                  onClick={(event) => event.stopPropagation()}
                >
                  {group.link.label}
                </a>
              )}
            </span>
          </span>
          <span className="mt-1 shrink-0 text-muted-foreground">
            <ChevronRightIcon className="size-4 group-open/queue:hidden" aria-hidden="true" />
            <ChevronDownIcon className="hidden size-4 group-open/queue:block" aria-hidden="true" />
          </span>
        </summary>
        <div className="border-t bg-muted/20 px-3 py-2">
          <ul className="flex flex-col gap-1">
            {group.members.slice(0, MAX_VISIBLE_MEMBERS).map((run) => (
              <MemberRow key={run.id} run={run} nowMs={nowMs} />
            ))}
          </ul>
          {hiddenMembers > 0 && (
            <p className="mt-1.5 text-xs text-muted-foreground" data-testid="test-queue-more">
              +{hiddenMembers} more
            </p>
          )}
        </div>
      </details>
    </li>
  );
}

/**
 * `/system` header control: one popup for running and queued test shards,
 * grouped into one row per submission so a 140-shard gate stays one line.
 */
export function TestQueuePopover({
  nowMs,
  state,
}: {
  nowMs: number;
  state: TestEnvironmentsState;
}) {
  const titleId = useId();
  const [open, setOpen] = useState(false);
  const { environments, isLoading, error, updatedAt } = state;
  const summary = useMemo(() => summarizeTestEnvironments(environments), [environments]);
  const hasSnapshot = error === null && summary.liveEnvironments.length > 0;
  const triggerLabel = hasSnapshot
    ? queueTitle(summary.totalGroups, summary.totalShards)
    : "Test queue";
  const environmentNames = useMemo(() => {
    const names: string[] = [];
    for (const environment of summary.liveEnvironments) {
      const name = environment.label || environment.id;
      if (!names.includes(name)) names.push(name);
    }
    return names;
  }, [summary.liveEnvironments]);

  const headerSummary = useMemo(() => {
    const parts = [
      `${summary.runningGroupCount} groups running`,
      `${summary.waitingGroupCount} waiting`,
    ];
    if (environmentNames.length > 0) parts.push(environmentNames.join(" + "));
    if (updatedAt !== null) parts.push(`updated ${formatClock(updatedAt, true)}`);
    return parts.join(" · ");
  }, [environmentNames, summary.runningGroupCount, summary.waitingGroupCount, updatedAt]);

  let content: ReactNode;
  if (error !== null) {
    content = (
      <p className="px-3 py-4 text-sm text-muted-foreground" data-testid="test-queue-no-feed">
        No test feed available.
      </p>
    );
  } else if (isLoading && environments.length === 0) {
    content = <p className="px-3 py-4 text-sm text-muted-foreground">Loading test queue…</p>;
  } else if (environments.length === 0) {
    content = (
      <p className="px-3 py-4 text-sm text-muted-foreground" data-testid="test-queue-no-feed">
        No test feed available.
      </p>
    );
  } else {
    content = (
      <>
        {summary.staleEnvironments.map((environment) => {
          const lastReport = formatIsoClock(environment.reported_at);
          return (
            <p
              key={`stale-${environment.id}`}
              data-testid="test-queue-stale"
              title={environment.label || environment.id}
              className="border-b px-3 py-2 text-xs text-amber-700 dark:text-amber-400"
            >
              Reporting interrupted{lastReport !== null ? ` · last report ${lastReport}` : ""}
            </p>
          );
        })}
        {summary.groups.length > 0 ? (
          <ul className="divide-y" data-testid="test-queue-groups">
            {summary.groups.map((group) => (
              <GroupRow key={group.key} group={group} nowMs={nowMs} />
            ))}
          </ul>
        ) : summary.liveEnvironments.length > 0 ? (
          <p className="px-3 py-4 text-sm text-muted-foreground" data-testid="test-queue-empty">
            No tests running or queued.
          </p>
        ) : null}
      </>
    );
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          className="h-auto min-h-8 max-w-full shrink-0 py-1 whitespace-normal"
          data-testid="test-queue-trigger"
          aria-label={triggerLabel}
          aria-haspopup="dialog"
        >
          <span className="min-w-0 wrap-anywhere">{triggerLabel}</span>
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        sideOffset={6}
        collisionPadding={8}
        aria-labelledby={titleId}
        className="w-[min(34rem,calc(100vw-1.5rem))] max-h-[min(70dvh,36rem)] gap-0 overflow-hidden p-0"
      >
        <div className="flex shrink-0 items-start justify-between gap-2 border-b px-3 py-2.5">
          <div className="min-w-0 flex-1">
            <div id={titleId} className="text-sm font-medium wrap-anywhere">
              {hasSnapshot ? queueTitle(summary.totalGroups, summary.totalShards) : "Test queue"}
            </div>
            {hasSnapshot && (
              <p
                className="mt-0.5 min-w-0 text-xs tabular-nums text-muted-foreground wrap-anywhere"
                data-testid="test-queue-header-counts"
              >
                {headerSummary}
              </p>
            )}
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Close"
            className="-mt-0.5 -mr-1 shrink-0 text-muted-foreground hover:text-foreground"
            onClick={() => setOpen(false)}
          >
            <XIcon className="size-4" aria-hidden="true" />
          </Button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto">{content}</div>
        {error === null && environments.length > 0 && (
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-0.5 border-t px-3 py-2 text-xs text-muted-foreground">
            <span>Click a group to expand members inline (max {MAX_VISIBLE_MEMBERS} + N more)</span>
            <span>Refreshes every 15 s · Read-only</span>
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}
