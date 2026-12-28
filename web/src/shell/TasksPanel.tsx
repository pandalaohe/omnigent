// The Tasks tab: where the session's tasks stand, one row each. Tasks are a
// plan's steps, or the agent's own task list when the session has no plan.

import { createPortal } from "react-dom";
import {
  Fragment,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  BanIcon,
  CheckIcon,
  ChevronRightIcon,
  CircleHelpIcon,
  CirclePauseIcon,
  CirclePlayIcon,
  ClockIcon,
  CornerDownRightIcon,
  EllipsisIcon,
  LayoutListIcon,
  ListChecksIcon,
  ListOrderedIcon,
  Loader2Icon,
  MessageCircleQuestionMarkIcon,
  PlayIcon,
  RotateCcwIcon,
  SquareIcon,
  WorkflowIcon,
  XIcon,
} from "lucide-react";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { FullscreenIcon } from "@/components/ai-elements/MermaidBlock";
import { RunWorkflowMenu } from "@/components/composer/RunWorkflowMenu";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { StepDescription } from "@/components/workflows/StepDescription";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useHoverPinFloat } from "@/hooks/useHoverPinFloat";
import { useNow } from "@/hooks/useNow";
import { useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import { usePlanStopping } from "@/hooks/usePlanStopping";
import { useSessionTasks } from "@/hooks/useSessionTasks";
import { TASK_COUNT_COLOR, unfinishedLabel } from "@/hooks/useTaskCount";
import { useTaskWaits, type TaskWait } from "@/hooks/useTaskWaits";
import { useMobilePanelHeaderTarget } from "./MobilePanelDrawer";
import { pendingWorkflowQuestions } from "@/lib/blocks";
import { isFeatureEnabled } from "@/lib/capabilities";
import { markdownPreviewText } from "@/lib/markdownPreviewText";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  absoluteTime,
  formatDuration,
  formatMessageTimestamp,
  relativeTime,
} from "@/lib/relativeTime";
import {
  currentRunEntries,
  failedUpstream,
  hasIncompleteCurrentRunHistory,
  isClearedPlan,
  isPlanComplete,
  isRestart,
  partitionCompletedByWindow,
  planGraphRevision,
  planName,
  planTally,
  planWorkflowId,
  reliableCompletedAtMap,
  sortProgressChronologically,
  statusOf,
  stepStatusLabel,
  textOf,
  WAITING_FOR_YOU,
  type JournalEntry,
  type JournalPlanStep,
  type LinkedSessionChip,
  type LinkedSessionStatus,
  type PausedLabel,
  type StepProgress,
  type StepState,
  type StepStatus,
} from "@/lib/sessionJournal";
import { messageDeepLinkParams } from "@/lib/messageDeepLink";
import { Link, useLocation, useNavigate } from "@/lib/routing";
import { readTaskActivity, taskMarkerId, taskMarkerTarget } from "@/lib/taskActivity";
import { cn } from "@/lib/utils";
import type { TaskAction } from "@/lib/workflow";
import { PlanRunButton } from "@/shell/PlanRunButton";
import { WorkBlockList } from "@/shell/WorkBlockList";
import { workLayout } from "@/lib/workBlocks";
import { useSessionTasksActions } from "@/store/sessionTasksActions";

/** About a second of frames for a requested task's row to appear before giving up. */
const TASK_TO_SHOW_FRAMES = 60;
/** Cap on older journal pages fetched automatically when viewing full chronology. */
const MAX_CHRONOLOGY_OLDER_PAGES = 20;
/** Cap single expiry timeout below 32-bit timer overflow while staying bounded and wake-synced. */
const MAX_EXPIRY_TIMER_MS = 24 * 60 * 60 * 1000;

const NO_ENTRIES: JournalEntry[] = [];

// React Flow loads only once a plan opens on its graph.
const WorkflowGraphOverlay = lazy(() =>
  import("@/components/workflows/WorkflowStepsGraph").then((module) => ({
    default: module.WorkflowGraphOverlay,
  })),
);

export const STATE_LABELS: Record<StepState, string> = {
  waiting: "Not started",
  ready: "Ready",
  running: "In progress",
  stopped: "Paused",
  queued: "Queued",
  needs_input: WAITING_FOR_YOU,
  done: "Completed",
  failed: "Failed",
};

/** What a task that hasn't started says when a task it waits on failed. */
export const CANT_START = "Can't start";

export interface StateLegendItem {
  key: string;
  state: StepState;
  blocked?: boolean;
  label: string;
  description: string;
}

/** Shared icon + positive one-line meaning for every state in the Tasks tab and graph legend. */
export const STATE_LEGEND_ITEMS: readonly StateLegendItem[] = [
  {
    key: "running",
    state: "running",
    label: STATE_LABELS.running,
    description: "Active in this session or a delegated sub-agent",
  },
  {
    key: "needs_input",
    state: "needs_input",
    label: STATE_LABELS.needs_input,
    description: "Needs your answer or action now",
  },
  {
    key: "queued",
    state: "queued",
    label: STATE_LABELS.queued,
    description: "Prerequisites are done; held until its turn or condition clears",
  },
  {
    key: "ready",
    state: "ready",
    label: STATE_LABELS.ready,
    description: "Prerequisites are completed; ready to start",
  },
  {
    key: "waiting",
    state: "waiting",
    label: STATE_LABELS.waiting,
    description: "Starts once earlier steps finish",
  },
  {
    key: "stopped",
    state: "stopped",
    label: STATE_LABELS.stopped,
    description: "Started earlier, idle now, ready to resume",
  },
  {
    key: "done",
    state: "done",
    label: STATE_LABELS.done,
    description: "Work is completed",
  },
  {
    key: "failed",
    state: "failed",
    label: STATE_LABELS.failed,
    description: "Hit an error; ready to retry",
  },
  {
    key: "cant_start",
    state: "waiting",
    blocked: true,
    label: CANT_START,
    description: "An earlier step it depends on failed",
  },
];

const MOTHER_PLAN_LEGEND_KEYS = new Set(["running", "needs_input", "queued", "done", "failed"]);

const LINKED_CHIP_META: Record<LinkedSessionStatus, { text: string; dot: string; pill: string }> = {
  running: {
    text: "Running",
    dot: "bg-session-active animate-pulse motion-reduce:animate-none",
    pill: "border-session-active/35 bg-session-active/[0.06] text-foreground hover:bg-session-active/12",
  },
  waiting_user: {
    text: "Waiting",
    dot: "bg-brand-accent",
    pill: "border-brand-accent/40 bg-brand-accent/[0.08] text-brand-accent hover:bg-brand-accent/15",
  },
  idle: {
    text: "Idle",
    dot: "bg-session-active/60",
    pill: "border-border bg-muted/40 text-muted-foreground hover:bg-muted/70 hover:text-foreground",
  },
  failed: {
    text: "Failed",
    dot: "bg-destructive",
    pill: "border-destructive/35 bg-destructive/[0.06] text-destructive hover:bg-destructive/12",
  },
  offline: {
    text: "Offline",
    dot: "bg-muted-foreground",
    pill: "border-border bg-muted/40 text-muted-foreground hover:bg-muted/70",
  },
  unverified: {
    text: "Disconnected",
    dot: "bg-muted-foreground",
    pill: "border-border bg-muted/40 text-muted-foreground hover:bg-muted/70",
  },
  archived: {
    text: "Archived",
    dot: "bg-muted-foreground/60",
    pill: "border-border bg-muted/30 text-muted-foreground hover:bg-muted/60",
  },
  unavailable: {
    text: "Unavailable",
    dot: "bg-muted-foreground/40",
    pill: "border-border/70 bg-muted/20 text-muted-foreground/80",
  },
};

export const SEGMENT_COLORS: Record<StepState, string> = {
  waiting: "bg-foreground/10",
  ready: "bg-session-active/25",
  running: "bg-session-active animate-pulse motion-reduce:animate-none",
  stopped: "bg-status-gray",
  queued: "bg-amber-500",
  needs_input: "bg-brand-accent",
  done: "bg-success",
  failed: "bg-destructive",
};

function clock(seconds: number): string {
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** "3m ago", kept fresh by the shared clock. */
function Ago({ seconds }: { seconds: number }) {
  const now = useNow();
  const ago = relativeTime(seconds * 1000, now.getTime());
  return (
    <time dateTime={new Date(seconds * 1000).toISOString()} title={absoluteTime(seconds * 1000)}>
      {ago === "now" ? "just now" : `${ago} ago`}
    </time>
  );
}

/** A running step's time so far, counting up every second. */
function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    // Twice a second, so the count turns over close to each whole second.
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, []);
  return <>{formatDuration(now / 1000 - since)}</>;
}

/** A step's state as a semantic icon with colour and tooltip (never a numbered circle). */
export function StepGlyph({
  state,
  blocked = false,
  decorative = false,
}: {
  state: StepState;
  /** True when a waiting step cannot start because an upstream step failed. */
  blocked?: boolean;
  /** True when surrounding text already names the state, e.g. in a legend or button label. */
  decorative?: boolean;
}) {
  const shape = "flex size-[18px] shrink-0 items-center justify-center rounded-full";
  const isBlocked = state === "waiting" && blocked;
  const label = isBlocked ? CANT_START : STATE_LABELS[state];
  const a11y = decorative
    ? { "aria-hidden": true as const }
    : { role: "img" as const, "aria-label": label, title: label };
  if (isBlocked) {
    return (
      <span {...a11y} className={cn(shape, "text-destructive/75")}>
        <BanIcon className="size-4" strokeWidth={2.25} />
      </span>
    );
  }
  switch (state) {
    case "running":
      return (
        <span {...a11y} className={cn(shape, "text-session-active")}>
          <Loader2Icon
            className="size-[18px] animate-spin motion-reduce:animate-none"
            strokeWidth={2.25}
          />
        </span>
      );
    case "needs_input":
      return (
        <span {...a11y} className={cn(shape, "text-brand-accent")}>
          <MessageCircleQuestionMarkIcon className="size-[18px]" strokeWidth={2.25} />
        </span>
      );
    case "ready":
      return (
        <span {...a11y} className={cn(shape, "text-session-active")}>
          <CirclePlayIcon className="size-[17px]" strokeWidth={2.25} />
        </span>
      );
    case "done":
      return (
        <span {...a11y} className={cn(shape, "bg-success/15 text-success")}>
          <CheckIcon className="size-3" strokeWidth={3} />
        </span>
      );
    case "failed":
      return (
        <span {...a11y} className={cn(shape, "bg-destructive/15 text-destructive")}>
          <XIcon className="size-3" strokeWidth={3} />
        </span>
      );
    case "stopped":
      return (
        <span {...a11y} className={cn(shape, "text-status-gray")}>
          <CirclePauseIcon className="size-[17px]" strokeWidth={2.25} />
        </span>
      );
    case "queued":
      return (
        <span {...a11y} className={cn(shape, "text-amber-600 dark:text-amber-400")}>
          <ClockIcon className="size-[17px]" strokeWidth={2.25} />
        </span>
      );
    case "waiting":
      return (
        <span {...a11y} className={cn(shape, "text-muted-foreground")}>
          <CornerDownRightIcon className="size-4" strokeWidth={2.25} />
        </span>
      );
  }
}

/** "Can't start · Run the tests failed", for a task held up by the failed tasks named. */
export function CantStart({ failedNames }: { failedNames: readonly string[] }) {
  return (
    <>
      <span className="font-medium">{CANT_START}</span>
      {` · ${listNames(failedNames)} failed`}
    </>
  );
}

/** A step's goal as one line of plain text, for a row or card that shows only its start. */
function goalPreview(step: JournalPlanStep): string | null {
  return step.goal && markdownPreviewText(step.goal);
}

/**
 * One-line reason on a task row: why it waits, can start, paused, failed, or what it's doing.
 *
 * @param pending - Unfinished prerequisites by name.
 * @param failedNames - Failed upstream tasks by name when that's why it can't start.
 */
function stepDetail(
  item: StepProgress,
  pending: readonly string[] = [],
  failedNames: readonly string[] = [],
): ReactNode {
  const text = item.status ? textOf(item.status) : null;
  const statusKind = item.status ? statusOf(item.status) : null;
  switch (item.state) {
    case "waiting":
      if (failedNames.length > 0) return <CantStart failedNames={failedNames} />;
      if (pending.length > 0) return `Waiting for ${listNames(pending)} to finish`;
      return STATE_LABELS.waiting;
    case "ready":
      return <span className="font-medium text-session-active">Ready to start</span>;
    case "running": {
      if (item.derivedReason) return item.derivedReason;
      const statusMatches = !item.linkedSessions?.length || statusKind === "started";
      if (text && statusMatches) return text;
      if (item.activeForm) return item.activeForm;
      if (item.startedAt !== null && statusMatches) {
        return (
          <>
            In progress for{" "}
            <span title={`Started ${absoluteTime(item.startedAt * 1000)}`}>
              <Elapsed since={item.startedAt} />
            </span>
          </>
        );
      }
      return STATE_LABELS.running;
    }
    case "needs_input": {
      if (item.derivedUserCardWait) {
        return (
          <>
            <span className="font-medium text-brand-accent">{WAITING_FOR_YOU}</span>
            {` · ${item.derivedReason ?? (item.derivedUserCardWait.qid ? `Answer card #${item.derivedUserCardWait.qid}` : "Answer card")}`}
          </>
        );
      }
      if (item.derivedChildWait) {
        return (
          <>
            <span className="font-medium text-brand-accent">{WAITING_FOR_YOU}</span>
            {` · ${item.derivedReason ?? "Waiting on linked session"}`}
          </>
        );
      }
      // A running task becomes this while a live prompt waits; keep its work text
      // out of the waiting reason so the user sees how to unblock it.
      const reason = item.status && statusOf(item.status) === "needs_input" ? text : null;
      return (
        <>
          <span className="font-medium text-brand-accent">{WAITING_FOR_YOU}</span>
          {` · ${reason ?? "Respond in the chat"}`}
        </>
      );
    }
    case "stopped": {
      if (!item.status) return item.activeForm ?? STATE_LABELS.stopped;
      const started = stepStatusLabel("started", item.startedAt ?? item.status.created_at, false);
      if (text) return `${started} · ${text}`;
      return `${started}, nobody working`;
    }
    case "queued":
      if (item.derivedReason) return item.derivedReason;
      return (statusKind === "queued" ? text : null) ?? STATE_LABELS.queued;
    case "failed":
      return text ?? item.activeForm ?? STATE_LABELS.failed;
    case "done":
      return text ?? item.activeForm;
  }
}

/** A running task's time so far, or when a finished one ended, stamped like a chat message. */
function StepMeta({ item }: { item: StepProgress }) {
  const { startedAt, status } = item;
  if (!status) return null;
  if (item.state === "done" || item.state === "failed") {
    const endedAt = status.created_at;
    return (
      <time
        dateTime={new Date(endedAt * 1000).toISOString()}
        title={
          startedAt === null
            ? absoluteTime(endedAt * 1000)
            : `${clock(startedAt)} – ${clock(endedAt)}`
        }
      >
        {formatMessageTimestamp(endedAt)}
      </time>
    );
  }
  if (
    startedAt !== null &&
    (item.state === "running" || (item.state === "needs_input" && statusOf(status) === "started"))
  ) {
    // A running step with no status text already renders elapsed time in its row reason.
    if (item.state === "running" && !textOf(status) && !item.activeForm) return null;
    return (
      <span
        className={item.state === "running" ? "text-session-active" : undefined}
        title={`Started ${absoluteTime(startedAt * 1000)}`}
      >
        <Elapsed since={startedAt} />
      </span>
    );
  }
  return null;
}

const ENTRY_LABELS: Record<StepStatus, string> = {
  started: "Started",
  queued: "Queued",
  done: "Completed",
  needs_input: WAITING_FOR_YOU,
  failed: "Failed",
};

const ENTRY_DOT_COLORS: Record<StepStatus, string> = {
  started: "bg-session-active",
  queued: "bg-amber-500",
  done: "bg-success",
  needs_input: "bg-brand-accent",
  failed: "bg-destructive",
};

/** "A", "A and B", "A, B and C". */
function listNames(names: readonly string[]): string {
  return names.length < 2
    ? (names[0] ?? "")
    : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/**
 * Each status a task recorded, oldest first, after what it waits on and its
 * whole goal, which its row shows only the start of. A line marks where each
 * later attempt begins.
 */
function StepHistory({
  step,
  entries,
  names,
}: {
  step: JournalPlanStep;
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
}) {
  const history = currentRunEntries(entries).flatMap((entry) => {
    const status = entry.step === step.id && entry.kind === "status" ? statusOf(entry) : null;
    return status ? [{ entry, status }] : [];
  });
  const recorded = history.map(({ entry }) => entry);
  return (
    <div className="mt-1 mb-1.5 flex flex-col gap-2 rounded-lg bg-muted/70 px-3 py-2.5 text-sm">
      {step.depends_on.length > 0 && (
        <p className="break-words text-muted-foreground">
          After{" "}
          <span className="text-foreground">
            {listNames(step.depends_on.map((id) => names.get(id) ?? id))}
          </span>
        </p>
      )}
      {step.goal && <StepDescription text={step.goal} />}
      {history.length === 0 ? (
        <p className="text-muted-foreground">Nothing recorded yet.</p>
      ) : (
        <ol className="flex flex-col gap-1" aria-label={`${step.name} history`}>
          {history.map(({ entry, status }, index) => {
            const text = textOf(entry);
            return (
              <Fragment key={entry.id}>
                {isRestart(entry, recorded.slice(0, index)) && (
                  <li
                    className="flex items-center gap-2 py-0.5 text-xs text-muted-foreground"
                    data-testid="tasks-history-restart"
                  >
                    <span aria-hidden className="h-px flex-1 bg-border" />
                    Restarted
                    <span aria-hidden className="h-px flex-1 bg-border" />
                  </li>
                )}
                <li className="flex items-start gap-2">
                  <span
                    aria-hidden
                    className={cn(
                      "mt-[7px] size-1.5 shrink-0 rounded-full",
                      ENTRY_DOT_COLORS[status],
                    )}
                  />
                  <span className="min-w-0 flex-1 break-words text-muted-foreground">
                    <span className="text-foreground">{ENTRY_LABELS[status]}</span>
                    {text && ` · ${text}`}
                  </span>
                  <time
                    className="shrink-0 tabular-nums text-muted-foreground"
                    dateTime={new Date(entry.created_at * 1000).toISOString()}
                    title={absoluteTime(entry.created_at * 1000)}
                  >
                    {clock(entry.created_at)}
                  </time>
                </li>
              </Fragment>
            );
          })}
        </ol>
      )}
    </div>
  );
}

// What a task's ⋯ menu offers: Run while it's ready, Continue once it's stopped or
// while it waits for you, Retry once it failed, Stop while it runs.
type MenuAction = TaskAction | "stop";
const MENU_ACTION_LABELS: Record<MenuAction, string> = {
  run: "Run",
  continue: "Continue",
  proceed: "Continue",
  retry: "Retry",
  recheck: "Start now",
  stop: "Stop",
};

const TASK_ACTION_FOR_STATE: Partial<Record<StepState, TaskAction>> = {
  ready: "run",
  stopped: "continue",
  queued: "recheck",
  needs_input: "proceed",
  failed: "retry",
};

export interface TaskMenuAction {
  action: MenuAction;
  onSelect: () => void;
}

/**
 * A task's menu action for its state, when the viewer can take it.
 *
 * @param onTaskAction Asks the agent to run, continue or retry the task; absent when the viewer can't send.
 * @param onStop Asks the main agent to stop the workflow and its workers; absent unless work is active.
 */
export function taskMenuAction(
  item: StepProgress,
  onTaskAction: ((action: TaskAction, taskName: string) => void) | undefined,
  onStop: (() => void) | undefined,
): TaskMenuAction | undefined {
  if (item.state === "running") return onStop && { action: "stop", onSelect: onStop };
  const action = TASK_ACTION_FOR_STATE[item.state];
  if (action === undefined || !onTaskAction) return undefined;
  return { action, onSelect: () => onTaskAction(action, item.step.name) };
}

/** A task's ⋯ menu, on its row, its timeline card and its graph node: the action its state offers. */
export function TaskMenu({
  taskName,
  menuAction,
  testIdPrefix,
  className,
  onOpenChange,
}: {
  taskName: string;
  menuAction: TaskMenuAction;
  /** Prefixes the button's and the item's test IDs, e.g. `tasks-row`. */
  testIdPrefix: string;
  className: string;
  /** Also told the menu closed when it goes while open, e.g. once its task has no action. */
  onOpenChange?: (open: boolean) => void;
}) {
  const openRef = useRef(false);
  const onOpenChangeRef = useRef(onOpenChange);
  onOpenChangeRef.current = onOpenChange;
  useEffect(
    () => () => {
      if (openRef.current) onOpenChangeRef.current?.(false);
    },
    [],
  );
  return (
    <DropdownMenu
      onOpenChange={(open) => {
        openRef.current = open;
        onOpenChange?.(open);
      }}
    >
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`Actions for ${taskName}`}
          className={className}
          data-testid={`${testIdPrefix}-menu`}
        >
          <EllipsisIcon aria-hidden className="size-4" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem
          data-testid={`${testIdPrefix}-${menuAction.action}`}
          onSelect={() => menuAction.onSelect()}
        >
          {menuAction.action === "stop" ? (
            <SquareIcon className="size-3.5 fill-current" />
          ) : menuAction.action === "retry" ? (
            <RotateCcwIcon className="size-4" />
          ) : (
            <PlayIcon className="size-4" />
          )}
          {MENU_ACTION_LABELS[menuAction.action]}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function LinkedSessionChips({
  chips,
  onOpenSession,
}: {
  chips: readonly LinkedSessionChip[];
  onOpenSession: (sessionId: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const focusRevealedRef = useRef(false);
  useEffect(() => {
    if (!expanded || !focusRevealedRef.current) return;
    focusRevealedRef.current = false;
    const revealed = containerRef.current?.querySelectorAll<HTMLElement>(
      '[data-testid="tasks-linked-session-chip"]',
    )[2];
    revealed?.focus();
  }, [expanded]);
  if (chips.length === 0) return null;
  const visible = expanded ? chips : chips.slice(0, 2);
  const hiddenCount = chips.length - visible.length;
  return (
    <div
      ref={containerRef}
      className="mt-1 flex flex-wrap items-center gap-1.5 pb-1 pl-[38px]"
      data-testid="tasks-linked-sessions"
    >
      {visible.map((chip) => {
        const meta = LINKED_CHIP_META[chip.status];
        const chipTitle = `${chip.fullLabel} · ${meta.text}`;
        const content = (
          <>
            <span aria-hidden className={cn("size-1.5 shrink-0 rounded-full", meta.dot)} />
            <span className="max-w-[130px] truncate font-medium">{chip.label}</span>
            <span className="shrink-0 opacity-80">{meta.text}</span>
          </>
        );
        const chipClass = cn(
          "inline-flex max-w-full items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs transition-colors",
          meta.pill,
          chip.available &&
            "cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
        );
        return chip.available ? (
          <button
            key={chip.id}
            type="button"
            title={chipTitle}
            onClick={(event) => {
              event.stopPropagation();
              onOpenSession(chip.id);
            }}
            className={chipClass}
            data-testid="tasks-linked-session-chip"
            data-session-id={chip.id}
            data-session-status={chip.status}
          >
            {content}
          </button>
        ) : (
          <span
            key={chip.id}
            tabIndex={-1}
            title={chipTitle}
            className={cn(
              chipClass,
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
            )}
            data-testid="tasks-linked-session-chip"
            data-session-id={chip.id}
            data-session-status={chip.status}
          >
            {content}
          </span>
        );
      })}
      {hiddenCount > 0 && (
        <button
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            focusRevealedRef.current = true;
            setExpanded(true);
          }}
          aria-label={`Show ${hiddenCount} more linked sessions`}
          className="inline-flex cursor-pointer items-center rounded-full border border-border bg-muted/40 px-2 py-0.5 text-xs font-medium text-muted-foreground hover:bg-muted/70 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          data-testid="tasks-linked-session-overflow"
        >
          {`+${hiddenCount}`}
        </button>
      )}
    </div>
  );
}

// A task row's small icon buttons: its ⋯ menu and the chevron that opens its history.
const ROW_ICON_BUTTON =
  "mt-1.5 shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground hover:bg-foreground/[0.06] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";

function StepRow({
  item,
  displayNumber,
  wait,
  motherPlan,
  last,
  entries,
  names,
  flash,
  onShowInChat,
  onOpenSession,
  menuAction,
  pending,
  failedNames,
  nativeMarkerIds,
}: {
  item: StepProgress;
  displayNumber?: string;
  wait?: TaskWait;
  motherPlan?: boolean;
  last: boolean;
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
  /** True for a moment after a click on its progress segment or its chat marker. */
  flash: boolean;
  /** Scroll the chat to a marker, e.g. ``journal-<entry id>``. */
  onShowInChat: (markerId: string) => void;
  /** Navigate directly to a linked child or peer session. */
  onOpenSession: (sessionId: string) => void;
  /** What its ⋯ menu offers: Run, Continue, Retry or Stop; absent for none. */
  menuAction?: TaskMenuAction;
  /** Unfinished prerequisites by name. */
  pending?: readonly string[];
  /** The failed tasks it waits on, by name, when that's why it can't start. */
  failedNames?: readonly string[];
  nativeMarkerIds: ReadonlySet<string>;
}) {
  const [open, setOpen] = useState(false);
  const blocked = (failedNames?.length ?? 0) > 0;
  const reviewing = wait?.receipt === "accepted";
  const detail = reviewing ? "Awaiting verification" : stepDetail(item, pending, failedNames);
  const waiting = item.state === "waiting";
  const emphasized =
    item.state === "running" || item.state === "needs_input" || item.state === "failed";
  const cardWaitTarget = item.derivedUserCardWait?.elicitationId ?? null;
  const childWaitTarget = cardWaitTarget ? null : (item.derivedChildWait?.sessionId ?? null);
  // A click jumps to an open user card, else the waiting child session, else the chat marker.
  const target = wait?.target ?? taskMarkerTarget(item);
  const markerId =
    cardWaitTarget ??
    (childWaitTarget || wait?.original
      ? null
      : item.native && target && !nativeMarkerIds.has(target)
        ? null
        : target);
  const mergedChips = useMemo(() => {
    const seen = new Set<string>();
    const combined: LinkedSessionChip[] = [];
    for (const chip of [...(item.linkedSessions ?? []), ...(item.peerWaitChips ?? [])]) {
      if (seen.has(chip.id)) continue;
      seen.add(chip.id);
      combined.push(chip);
    }
    return combined;
  }, [item.linkedSessions, item.peerWaitChips]);
  // The agent's own tasks have no history to open.
  const hasHistory = !item.native;
  const tint = flash
    ? "bg-session-active/12"
    : reviewing
      ? undefined
      : item.state === "running"
        ? "bg-session-active/[0.06]"
        : item.state === "needs_input"
          ? "bg-brand-accent/[0.06]"
          : undefined;
  const rowInteractive = Boolean(markerId || childWaitTarget);
  const rowClassName = cn(
    "grid min-w-0 flex-1 grid-cols-[18px_minmax(0,1fr)_auto] items-start gap-x-3 rounded-lg px-2 py-1.5 text-left",
    rowInteractive &&
      "cursor-pointer hover:bg-foreground/[0.04] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
  );
  const content = (
    <>
      <span className="pt-[3px]">
        {reviewing ? (
          <ClockIcon aria-hidden className="size-4 text-muted-foreground" />
        ) : (
          <StepGlyph state={item.state} blocked={blocked} />
        )}
      </span>
      <span className="min-w-0">
        <span
          className={cn(
            "block break-words text-ui leading-6",
            waiting ? "text-muted-foreground" : "text-foreground",
            emphasized && "font-medium",
          )}
        >
          {displayNumber && (
            <span className="mr-1.5 text-xs tabular-nums text-muted-foreground">
              {displayNumber}
            </span>
          )}
          {item.step.name}
        </span>
        {detail && (
          <span
            className="mt-px line-clamp-1 break-words text-sm text-muted-foreground"
            title={typeof detail === "string" ? detail : undefined}
          >
            {detail}
          </span>
        )}
      </span>
      <span className="pt-[3px] text-sm tabular-nums text-muted-foreground">
        <StepMeta item={item} />
      </span>
    </>
  );
  return (
    <li
      className="relative"
      data-testid="tasks-row"
      data-state={item.state}
      data-step-id={item.step.id}
      data-flash={flash || undefined}
    >
      {!last && (
        <span
          aria-hidden
          className="absolute top-[31px] -bottom-[5px] left-[16.5px] w-px bg-border"
        />
      )}
      <div className={cn("flex items-start rounded-lg transition-colors duration-500", tint)}>
        {childWaitTarget ? (
          <button
            type="button"
            onClick={() => onOpenSession(childWaitTarget)}
            className={rowClassName}
            title="Open session"
            data-testid="tasks-row-open-linked-session-row"
          >
            {content}
          </button>
        ) : markerId ? (
          <button
            type="button"
            onClick={() => {
              wait?.open();
              onShowInChat(markerId);
            }}
            className={rowClassName}
            title="Show in the chat"
            data-testid="tasks-row-show-in-chat"
          >
            {content}
          </button>
        ) : (
          <div className={rowClassName}>{content}</div>
        )}
        {menuAction && (
          <TaskMenu
            taskName={item.step.name}
            menuAction={menuAction}
            testIdPrefix="tasks-row"
            className={cn(ROW_ICON_BUTTON, !hasHistory && "mr-1")}
          />
        )}
        {hasHistory && (
          <button
            type="button"
            aria-expanded={open}
            aria-label={`${open ? "Hide" : "Show"} ${item.step.name} history`}
            onClick={() => setOpen((value) => !value)}
            className={cn(ROW_ICON_BUTTON, "mr-1")}
            data-testid="tasks-row-history"
          >
            <ChevronRightIcon
              aria-hidden
              className={cn("size-4 transition-transform", open && "rotate-90")}
            />
          </button>
        )}
      </div>
      {childWaitTarget && !wait && (
        <div className="mt-1 flex flex-wrap items-center gap-2 pb-1 pl-[38px] text-sm">
          <Button
            variant="outline"
            size="sm"
            onClick={() => onOpenSession(childWaitTarget)}
            data-testid="tasks-row-open-linked-session"
          >
            Open session
          </Button>
        </div>
      )}
      {wait?.original && (
        <Link className="pl-[38px] text-sm text-link underline" to={wait.original}>
          View original instruction
        </Link>
      )}
      {wait && !reviewing && (
        <div className="flex flex-wrap items-center gap-2 pl-[38px] text-sm">
          {wait.report && (!motherPlan || wait.original) && (
            <Button
              variant="outline"
              size="sm"
              disabled={wait.receipt === "sending"}
              onClick={() => void wait.report?.()}
            >
              {wait.receipt === "sending"
                ? "Sending…"
                : wait.retryNotification
                  ? "Retry notification"
                  : "I've handled this"}
            </Button>
          )}
          {wait.receipt === "failed" && (
            <span role="alert" className="text-destructive">
              Send failed. Try again.
            </span>
          )}
          {wait.missing && (
            <span role="status">
              {wait.form ? (
                <Link to="/inbox" className="text-link underline">
                  Original message unavailable. Open Inbox
                </Link>
              ) : (
                "Original message unavailable. Reply in chat."
              )}
            </span>
          )}
        </div>
      )}
      {mergedChips.length > 0 && (
        <LinkedSessionChips chips={mergedChips} onOpenSession={onOpenSession} />
      )}
      {open && (
        <div className="pr-2 pl-[38px]">
          <StepHistory step={item.step} entries={entries} names={names} />
        </div>
      )}
    </li>
  );
}

const STATUS_LINE_COLORS: Partial<Record<StepState, string>> = {
  ready: "text-session-active",
  running: "text-session-active",
  queued: "text-amber-600 dark:text-amber-400",
  failed: "text-destructive",
};

/**
 * Where a task stands in a few words, e.g. "Done · 8:56 PM", "Waiting on Run the
 * tests" or "Can't start · Run the tests failed".
 */
function statusLine(
  item: StepProgress,
  pending: readonly string[],
  failedNames: readonly string[] = [],
): ReactNode {
  const { startedAt, status } = item;
  const ended = status ? formatMessageTimestamp(status.created_at) : null;
  switch (item.state) {
    case "waiting":
      if (failedNames.length > 0) return `${CANT_START} · ${listNames(failedNames)} failed`;
      return pending.length > 0 ? `Waiting for ${listNames(pending)} to finish` : "Not started";
    case "ready":
      return "Ready to start";
    case "running":
      return startedAt === null ? (
        "In progress"
      ) : (
        <>
          In progress · <Elapsed since={startedAt} />
        </>
      );
    case "stopped":
      return status
        ? `Paused · ${stepStatusLabel("started", startedAt ?? status.created_at, false).toLowerCase()}`
        : "Paused";
    case "queued":
      return ended ? `Queued · ${ended}` : "Queued";
    case "done":
      return ended ? `Completed · ${ended}` : "Completed";
    case "failed":
      return ended ? `Failed · ${ended}` : "Failed";
    case "needs_input":
      return WAITING_FOR_YOU;
  }
}

/**
 * What a task's hover card says: which task it is, where it stands, and its
 * newest result or the start of its goal.
 *
 * @param pending - The tasks it waits on that aren't done, by name.
 * @param failedNames - The failed tasks it waits on, by name, when that's why it can't start.
 * @param full - Show the whole goal as Markdown, below a result too, for a graph node whose box
 *   cuts both short.
 * @param menu - Its ⋯ menu, in the top corner.
 */
export function TaskCardDetails({
  item,
  number,
  total,
  pending,
  failedNames,
  full = false,
  menu,
}: {
  item: StepProgress;
  number: number;
  total: number;
  pending: readonly string[];
  failedNames: readonly string[];
  full?: boolean;
  menu?: ReactNode;
}) {
  const text = item.status ? textOf(item.status) : null;
  const statusKind = item.status ? statusOf(item.status) : null;
  const statusTextMatches =
    item.state === "running"
      ? statusKind === "started" || !item.linkedSessions?.length
      : item.state === "queued"
        ? statusKind === "queued"
        : item.state === "needs_input"
          ? statusKind === "needs_input"
          : true;
  const detail =
    item.state === "waiting" || item.state === "ready"
      ? item.step.goal
      : (item.derivedReason ?? (statusTextMatches ? text : null) ?? item.step.goal);
  const detailIsGoal = detail === item.step.goal;
  // A cut card shows the start of its goal as plain text, if any text remains.
  const shownDetail = detailIsGoal && !full ? goalPreview(item.step) : detail;
  const goal = full && !detailIsGoal ? item.step.goal : null;
  return (
    <>
      <span className="flex w-full items-center justify-between gap-3">
        <span className="text-muted-foreground">
          Task {number} of {total}
        </span>
        {menu}
      </span>
      <span className="font-medium">{item.step.name}</span>
      <span className="flex items-center gap-1.5">
        <StepGlyph state={item.state} blocked={failedNames.length > 0} />
        <span className={STATUS_LINE_COLORS[item.state]}>
          {statusLine(item, pending, failedNames)}
        </span>
      </span>
      {shownDetail &&
        (full && detailIsGoal ? (
          <StepDescription text={shownDetail} />
        ) : (
          <span className={cn("text-muted-foreground", !full && "line-clamp-3")}>
            {shownDetail}
          </span>
        ))}
      {goal && (
        <>
          <span className="text-muted-foreground">Goal</span>
          <StepDescription text={goal} />
        </>
      )}
    </>
  );
}

/** Past this many tasks, the strip is too crowded for dependency arcs. */
const MAX_HOVER_ARC_TASKS = 40;
/** How high a hover arc rises above the strip at most, in pixels. */
const ARC_HEIGHT = 14;

// The ⋯ button in the corner of a segment's card.
const CARD_MENU_BUTTON =
  "-my-1 -mr-1.5 shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground hover:bg-foreground/[0.06] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";

/**
 * One segment per task; hovering one shows a card with which task it is, where
 * it stands and, given `menuActionFor`, its ⋯ menu. Hovering a plan's segment
 * draws arcs to the tasks it waits on and the tasks that wait on it.
 */
export function ProgressStrip({
  progress,
  fromPlan,
  onSelect,
  menuActionFor,
  cardsAbove = false,
}: {
  progress: readonly StepProgress[];
  /** Whether the tasks are a plan's steps, the only tasks that say what they wait on. */
  fromPlan: boolean;
  onSelect: (stepId: string) => void;
  /** What a task's card offers in its ⋯ menu, as its row's menu does; none when absent. */
  menuActionFor?: (item: StepProgress) => TaskMenuAction | undefined;
  /** Keep the path from the sticky header to the task rows clear. */
  cardsAbove?: boolean;
}) {
  const names = new Map(progress.map((item) => [item.step.id, item.step.name]));
  const done = new Set(
    progress.filter((item) => item.state === "done").map((item) => item.step.id),
  );
  const blocked = failedUpstream(progress);
  const showDependencyArcs = fromPlan && progress.length <= MAX_HOVER_ARC_TASKS;
  const roomy = progress.length <= 24;
  const gap = roomy ? 6 : 4;
  const [hovered, setHovered] = useState<number | null>(null);
  const focusIndex =
    showDependencyArcs && hovered !== null && hovered < progress.length ? hovered : null;
  // The tasks the hovered one waits on, and the tasks that wait on it.
  const related = new Set<number>();
  if (focusIndex !== null) {
    const focusStep = progress[focusIndex].step;
    progress.forEach((item, index) => {
      if (
        focusStep.depends_on.includes(item.step.id) ||
        item.step.depends_on.includes(focusStep.id)
      ) {
        related.add(index);
      }
    });
  }
  const lit = (index: number) => focusIndex === null || index === focusIndex || related.has(index);
  // A segment's width, as CSS: the strip's width less its gaps, shared out.
  const unit = `((100% - ${(progress.length - 1) * gap}px) / ${progress.length})`;
  // The task whose card shows, one at a time, and the task whose card's ⋯ menu
  // is open, which keeps that card up while the pointer is in the menu.
  const [cardStep, setCardStep] = useState<string | null>(null);
  const [menuStep, setMenuStep] = useState<string | null>(null);
  const strip = useRef<HTMLDivElement>(null);
  const [cardMaxHeight, setCardMaxHeight] = useState<number>();
  return (
    <div
      ref={strip}
      className={cn(
        "relative flex h-4 items-center",
        // A plan's strip keeps room above it for the hover arcs.
        showDependencyArcs ? "mt-px -mb-[5px]" : "-my-[5px]",
        !showDependencyArcs && (progress.length > 16 ? "gap-px" : "gap-[3px]"),
      )}
      // In pixels, so the arcs' calc() lands on each segment's center.
      style={showDependencyArcs ? { columnGap: gap } : undefined}
      data-testid="tasks-progress"
      data-links={showDependencyArcs ? "true" : undefined}
      onPointerLeave={() => setHovered(null)}
    >
      {focusIndex !== null && (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-x-0 bottom-[11px]"
          style={{ height: ARC_HEIGHT }}
        >
          {[...related].map((index) => {
            const from = Math.min(index, focusIndex);
            const span = Math.abs(index - focusIndex);
            return (
              <span
                key={index}
                className="absolute bottom-0 border-x-[1.5px] border-t-[1.5px] border-muted-foreground"
                style={{
                  left: `calc(${from + 0.5} * ${unit} + ${from * gap}px)`,
                  width: `calc(${span} * (${unit} + ${gap}px))`,
                  height: Math.min(4 + span * 2, ARC_HEIGHT),
                  borderTopLeftRadius: "50% 100%",
                  borderTopRightRadius: "50% 100%",
                }}
                data-testid="tasks-progress-arc"
              />
            );
          })}
        </div>
      )}
      {progress.map((item, index) => {
        const pending = item.step.depends_on
          .filter((id) => !done.has(id))
          .map((id) => names.get(id) ?? id);
        const failedNames = (blocked.get(item.step.id) ?? []).map((id) => names.get(id) ?? id);
        const menuAction = menuActionFor?.(item);
        const stepId = item.step.id;
        return (
          <HoverCard
            key={stepId}
            open={cardStep === stepId || menuStep === stepId}
            onOpenChange={(open) => {
              // Fit even long details above the strip so Radix won't flip onto the first row.
              if (open && cardsAbove && strip.current) {
                // Reserve the 8px side offset and 4px of space at the viewport edge.
                setCardMaxHeight(Math.max(0, strip.current.getBoundingClientRect().top - 12));
              }
              setCardStep((current) => (open ? stepId : current === stepId ? null : current));
            }}
            // Once one card shows, moving along the strip shows the next at once.
            openDelay={cardStep === null ? 100 : 0}
            closeDelay={100}
          >
            <HoverCardTrigger asChild>
              <button
                type="button"
                aria-label={`Task ${index + 1}, ${item.step.name}: ${failedNames.length > 0 ? CANT_START : STATE_LABELS[item.state]}`}
                onClick={() => onSelect(item.step.id)}
                onPointerEnter={() => setHovered(index)}
                onFocus={() => setHovered(index)}
                onBlur={() => setHovered(null)}
                className="group relative flex h-full min-w-0 flex-1 cursor-pointer items-center focus-visible:outline-none"
                data-testid="tasks-progress-segment"
                data-dimmed={!lit(index) || undefined}
              >
                <span
                  className={cn(
                    "h-1.5 w-full rounded-full transition-[height,opacity] duration-150 group-hover:h-2 group-focus-visible:h-2 group-focus-visible:ring-2 group-focus-visible:ring-ring/50",
                    failedNames.length > 0 ? "bg-destructive/35" : SEGMENT_COLORS[item.state],
                    !lit(index) && "animate-none opacity-30",
                  )}
                />
              </button>
            </HoverCardTrigger>
            <HoverCardContent
              side={cardsAbove ? "top" : "bottom"}
              sideOffset={8}
              style={{ maxHeight: cardMaxHeight }}
              // break-words would let a long path or command set the text's width past the card.
              className={cn(
                "flex w-fit max-w-72 flex-col items-start gap-1 wrap-anywhere px-3 py-2 text-sm",
                cardsAbove && "overflow-y-auto [&>*]:shrink-0",
              )}
              data-testid="tasks-progress-card"
            >
              <TaskCardDetails
                item={item}
                number={index + 1}
                total={progress.length}
                pending={pending}
                failedNames={failedNames}
                menu={
                  menuAction && (
                    <TaskMenu
                      taskName={item.step.name}
                      menuAction={menuAction}
                      testIdPrefix="tasks-progress"
                      className={CARD_MENU_BUTTON}
                      onOpenChange={(open) => {
                        setMenuStep(open ? stepId : null);
                        // Picking an action, or closing the menu, puts the card away too.
                        if (!open) setCardStep(null);
                      }}
                    />
                  )
                }
              />
            </HoverCardContent>
          </HoverCard>
        );
      })}
    </div>
  );
}

/**
 * Marks a plan that runs a saved workflow, or was saved as one, with the
 * workflow's name on hover. With the Workflows page on, it opens the
 * workflow's page.
 */
function WorkflowChip({ workflowId }: { workflowId: string }) {
  const { workflows } = useSavedWorkflows();
  const name = workflows.find((workflow) => workflow.id === workflowId)?.name;
  const linked = isFeatureEnabled(useServerInfo(), "workflows");
  const className = "h-5 gap-1 px-1.5 text-xs font-normal text-muted-foreground";
  const label = (
    <>
      <WorkflowIcon className="size-3" />
      Workflow
    </>
  );
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          {linked ? (
            <Badge asChild variant="outline" className={className}>
              <Link
                to={`/workflows/${encodeURIComponent(workflowId)}`}
                componentId="tasks.plan.workflow"
                data-testid="tasks-plan-workflow"
              >
                {label}
              </Link>
            </Badge>
          ) : (
            <Badge
              variant="outline"
              className={className}
              tabIndex={0}
              data-testid="tasks-plan-workflow"
            >
              {label}
            </Badge>
          )}
        </TooltipTrigger>
        <TooltipContent>
          {name ? `Saved workflow “${name}”` : "From a saved workflow"}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/**
 * "?" button beside the summary line: hover shows the state legend, click pins
 * it open, and clicking outside or pressing Escape closes it.
 */
export function TasksLegend({ motherPlan = false }: { motherPlan?: boolean }) {
  const { open, setOpen, triggerHandlers, contentHandlers } = useHoverPinFloat();
  const [pinned, setPinned] = useState(false);
  const legendItems = motherPlan
    ? STATE_LEGEND_ITEMS.filter((entry) => MOTHER_PLAN_LEGEND_KEYS.has(entry.key))
    : STATE_LEGEND_ITEMS;

  const handleOpenChange = useCallback(
    (next: boolean) => {
      setPinned(next);
      setOpen(next);
    },
    [setOpen],
  );

  return (
    <Popover open={open} onOpenChange={handleOpenChange}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label="State legend"
          aria-expanded={open}
          data-pinned={pinned ? "true" : undefined}
          data-testid="tasks-legend-trigger"
          className="inline-flex size-5 shrink-0 cursor-pointer items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-foreground/[0.06] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          {...triggerHandlers}
          onClick={(event) => {
            event.preventDefault();
            const next = !pinned;
            setPinned(next);
            setOpen(next);
          }}
        >
          <CircleHelpIcon aria-hidden className="size-3.5" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="bottom"
        align="start"
        collisionPadding={12}
        className="w-[min(20rem,calc(100vw-24px))] gap-2 p-3 text-xs"
        data-testid="tasks-legend-popover"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        {...contentHandlers}
      >
        <p className="font-semibold text-foreground">What each icon means</p>
        <ul className="flex flex-col gap-1.5" aria-label="State legend">
          {legendItems.map((entry) => (
            <li
              key={entry.key}
              className="grid grid-cols-[18px_auto_minmax(0,1fr)] items-start gap-x-2"
            >
              <span className="pt-px">
                <StepGlyph state={entry.state} blocked={entry.blocked} decorative />
              </span>
              <span className="font-medium whitespace-nowrap text-foreground">{entry.label}</span>
              <span className="text-muted-foreground">{entry.description}</span>
            </li>
          ))}
        </ul>
        <p className="text-[11px] text-muted-foreground">Click ? to pin; click outside to close</p>
      </PopoverContent>
    </Popover>
  );
}

/**
 * The tasks' summary and progress strip. It stays at the top of the panel while
 * the rest scrolls, with a hairline under it once something scrolls beneath.
 */
function TasksHeader({
  reviewing,
  plan,
  motherPlan = false,
  workflowId,
  progress,
  paused,
  stuck,
  onSelect,
  onSaveWorkflow,
  onContinuePlan,
  menuActionFor,
  onStop,
  stopping = false,
  onOpenGraph,
  showAll = false,
  onToggleAllView,
  hiddenCompletedCount = 0,
}: {
  reviewing: number;
  plan: JournalEntry | null;
  motherPlan?: boolean;
  /** The saved workflow the plan came from, or null. */
  workflowId: string | null;
  progress: readonly StepProgress[];
  paused: PausedLabel | null;
  stuck: boolean;
  onSelect: (stepId: string) => void;
  /** Opens the composer's Save as workflow dialog; absent when the agent can't save. */
  onSaveWorkflow?: () => void;
  /** Asks the agent to continue the plan; absent when this viewer can't send. */
  onContinuePlan?: () => void;
  /** What a task's card offers in its ⋯ menu, as its row does. */
  menuActionFor: (item: StepProgress) => TaskMenuAction | undefined;
  /** Stops the agent; offered only while it works. */
  onStop?: () => void;
  /** Whether the agent is stopping after a Stop, which shows in Stop's place. */
  stopping?: boolean;
  /** Opens the plan on its graph; absent without a plan, which says what waits on what. */
  onOpenGraph?: () => void;
  /** Whether the list shows all rows chronologically without grouping or pinning. */
  showAll?: boolean;
  /** Switches between grouped view and chronological all view; absent when not applicable. */
  onToggleAllView?: () => void;
  /** Completed tasks older than the 48h grouped window that remain hidden in grouped view. */
  hiddenCompletedCount?: number;
}) {
  const tally = planTally(progress);
  tally.needs_input -= reviewing;
  const short = unfinishedLabel({ plan, progress });
  const mobileTitle = useMobilePanelHeaderTarget()?.title;
  const updatedAt = Math.max(
    plan?.created_at ?? 0,
    ...progress.map((item) => item.status?.created_at ?? 0),
  );
  const extras: { state: StepState; className: string; text: (count: number) => string }[] = [
    {
      state: "needs_input" as const,
      className: "text-brand-accent",
      text: (count: number) => `${count} waiting for you`,
    },
    {
      state: "running" as const,
      className: "text-session-active",
      text: (count: number) => `${count} in progress`,
    },
    {
      state: "queued" as const,
      className: "text-amber-600 dark:text-amber-400",
      text: (count: number) => `${count} queued`,
    },
    {
      state: "failed" as const,
      className: "text-destructive",
      text: (count: number) => `${count} failed`,
    },
  ].filter((extra) => tally[extra.state] > 0);
  const allDone = tally.done === progress.length;
  const name = planName(plan);
  // Save opens the composer's dialog once this menu has closed, so the dialog keeps focus.
  const saveAfterCloseRef = useRef(false);
  return (
    <header
      className={cn(
        "tasks-header sticky top-0 z-10 -mx-2 -mb-7 flex flex-col gap-2.5 px-4 pt-4 pb-3 transition-shadow",
        stuck && "shadow-[0_1px_0_var(--border)]",
      )}
      data-testid="tasks-header"
    >
      <div className="flex flex-col gap-0.5">
        {/* The tab already says Tasks, so the plan's name is the heading. */}
        {(name || updatedAt > 0) && (
          <div className="flex items-baseline justify-between gap-3">
            {name && (
              // The chip follows the name, and wraps under it when the panel is narrow.
              <div className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-1">
                <h3
                  className="line-clamp-2 min-w-0 break-words text-ui font-semibold leading-snug"
                  data-testid="tasks-plan-name"
                >
                  {name}
                </h3>
                {workflowId && <WorkflowChip workflowId={workflowId} />}
              </div>
            )}
            <span className="ml-auto flex shrink-0 items-center gap-1">
              {updatedAt > 0 && (
                <span className="text-sm text-muted-foreground">
                  Updated <Ago seconds={updatedAt} />
                </span>
              )}
              {stopping ? (
                <PlanRunButton control="stopping" size="icon-xs" className="self-center" />
              ) : onStop ? (
                <PlanRunButton
                  control="stop"
                  size="icon-xs"
                  className="self-center"
                  onClick={onStop}
                />
              ) : (
                onContinuePlan &&
                paused && (
                  <PlanRunButton
                    control="play"
                    size="icon-xs"
                    className="self-center"
                    onClick={onContinuePlan}
                  />
                )
              )}
              {onOpenGraph && (
                <Button
                  variant="ghost"
                  size="icon-xs"
                  aria-label="View the plan on the graph"
                  title="View the plan on the graph"
                  className="shrink-0 self-center text-muted-foreground"
                  data-testid="tasks-plan-graph"
                  onClick={onOpenGraph}
                >
                  <FullscreenIcon />
                </Button>
              )}
              {onSaveWorkflow && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="ghost"
                      size="icon-xs"
                      aria-label="Plan actions"
                      className="shrink-0 self-center text-muted-foreground"
                      data-testid="tasks-plan-menu"
                    >
                      <EllipsisIcon className="size-3.5" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="end"
                    onCloseAutoFocus={(event) => {
                      if (!saveAfterCloseRef.current) return;
                      saveAfterCloseRef.current = false;
                      event.preventDefault();
                      requestAnimationFrame(() => onSaveWorkflow());
                    }}
                  >
                    <SessionActionMenuItem
                      data-testid="tasks-save-workflow"
                      disabledReason={
                        workflowId
                          ? "Already saved as a workflow. Open the workflow to edit it."
                          : undefined
                      }
                      onSelect={() => {
                        saveAfterCloseRef.current = true;
                      }}
                    >
                      <WorkflowIcon className="size-3.5" />
                      Save as workflow…
                    </SessionActionMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </span>
          </div>
        )}
        {!name && <h3 className="sr-only">Tasks</h3>}
        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-ui leading-6">
          {short &&
            mobileTitle &&
            createPortal(
              <span data-mobile-panel-title className={cn("font-medium text-ui", TASK_COUNT_COLOR)}>
                {short}
              </span>,
              mobileTitle,
            )}
          {short ? (
            <>
              <span className={cn("font-medium", TASK_COUNT_COLOR)} data-testid="tasks-summary">
                {short}
              </span>
              {hiddenCompletedCount > 0 && (
                <span
                  className="text-sm text-muted-foreground"
                  data-testid="tasks-completed-window-note"
                >
                  · <span>{`${hiddenCompletedCount} completed >48h hidden`}</span>
                </span>
              )}
            </>
          ) : (
            <>
              <span className="font-medium" data-testid="tasks-summary">
                {allDone
                  ? `All ${progress.length} tasks completed`
                  : `${tally.done} / ${progress.length} completed`}
              </span>
              {extras.map((extra) => (
                <span key={extra.state} className="text-sm text-muted-foreground">
                  ·{" "}
                  <span className={cn("font-medium", extra.className)}>
                    {extra.text(tally[extra.state])}
                  </span>
                </span>
              ))}
              {hiddenCompletedCount > 0 && (
                <span
                  className="text-sm text-muted-foreground"
                  data-testid="tasks-completed-window-note"
                >
                  · <span>{`${hiddenCompletedCount} completed >48h hidden`}</span>
                </span>
              )}
              {paused && (
                <span className="text-sm text-muted-foreground" data-testid="tasks-paused">
                  · <span className="font-medium text-foreground">{paused}</span>
                </span>
              )}
            </>
          )}
          <TasksLegend motherPlan={motherPlan} />
          {onToggleAllView && (
            <button
              type="button"
              onClick={onToggleAllView}
              data-testid="tasks-view-toggle"
              data-view={showAll ? "all" : "grouped"}
              className={cn(
                "ml-auto inline-flex shrink-0 cursor-pointer items-center gap-1 whitespace-nowrap rounded-md border px-2 py-0.5 text-xs font-medium leading-5 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
                showAll
                  ? "border-foreground/20 bg-foreground/[0.08] text-foreground hover:bg-foreground/[0.12]"
                  : "border-border/80 bg-background/60 text-muted-foreground hover:bg-foreground/[0.06] hover:text-foreground",
              )}
            >
              {showAll ? (
                <LayoutListIcon aria-hidden className="size-3.5 shrink-0" />
              ) : (
                <ListOrderedIcon aria-hidden className="size-3.5 shrink-0" />
              )}
              <span>{showAll ? "Group by status" : "Show all tasks"}</span>
            </button>
          )}
        </div>
      </div>
      <ProgressStrip
        cardsAbove
        progress={progress}
        fromPlan={plan !== null}
        onSelect={onSelect}
        menuActionFor={menuActionFor}
      />
    </header>
  );
}

function isPinnedStep(item: StepProgress, waits: ReadonlyMap<string, TaskWait>): boolean {
  return (
    waits.has(item.step.id) || Boolean(item.derivedChildWait) || Boolean(item.derivedUserCardWait)
  );
}

function isFoldedQueuedStep(item: StepProgress, waits: ReadonlyMap<string, TaskWait>): boolean {
  return !isPinnedStep(item, waits) && item.state === "queued";
}

function TaskList({
  active,
  plan,
  session,
  selected,
  progress,
  waits,
  motherPlan,
  fold,
  showAll,
  hiddenCompletedIds,
  onShowAll,
  expanded,
  onToggle,
  queuedExpanded,
  onToggleQueued,
  entries,
  names,
  flashStep,
  onShowInChat,
  onOpenSession,
  menuActionFor,
  nativeMarkerIds,
}: {
  active: boolean;
  plan: JournalEntry | null;
  session: string;
  selected: string | null;
  progress: readonly StepProgress[];
  waits: Map<string, TaskWait>;
  motherPlan: boolean;
  fold: "none" | "section" | "end";
  showAll: boolean;
  hiddenCompletedIds: ReadonlySet<string>;
  onShowAll?: () => void;
  expanded: boolean;
  onToggle: () => void;
  queuedExpanded: boolean;
  onToggleQueued: () => void;
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
  flashStep: string | null;
  onShowInChat: (markerId: string) => void;
  onOpenSession: (sessionId: string) => void;
  /** What a task's ⋯ menu offers: Run, Continue, Retry or Stop; none when absent. */
  menuActionFor: (item: StepProgress) => TaskMenuAction | undefined;
  nativeMarkerIds: ReadonlySet<string>;
}) {
  const blocked = failedUpstream(progress);
  const done = new Set(
    progress.filter((item) => item.state === "done").map((item) => item.step.id),
  );
  const chronological = useMemo(
    () => (showAll ? sortProgressChronologically(progress, entries) : progress),
    [showAll, progress, entries],
  );
  const pinned = progress.filter((item) => isPinnedStep(item, waits));
  const queued = progress.filter((item) => isFoldedQueuedStep(item, waits));
  const completed = progress.filter(
    (item) =>
      !isPinnedStep(item, waits) && item.state === "done" && !hiddenCompletedIds.has(item.step.id),
  );
  const others = progress.filter(
    (item) =>
      !isPinnedStep(item, waits) &&
      item.state !== "queued" &&
      (item.state !== "done" || (fold === "none" && !hiddenCompletedIds.has(item.step.id))),
  );
  const visible = [...pinned, ...others];
  const rows = (items: readonly StepProgress[], labels?: Map<string, string>) =>
    items.map((item, index) => (
      <StepRow
        key={item.step.id}
        item={item}
        displayNumber={labels?.get(item.step.id)}
        wait={waits.get(item.step.id)}
        motherPlan={motherPlan}
        last={index === items.length - 1}
        entries={entries}
        names={names}
        flash={flashStep === item.step.id}
        onShowInChat={onShowInChat}
        onOpenSession={onOpenSession}
        menuAction={menuActionFor(item)}
        nativeMarkerIds={nativeMarkerIds}
        pending={item.step.depends_on
          .filter((id) => !done.has(id))
          .map((id) => names.get(id) ?? id)}
        failedNames={blocked.get(item.step.id)?.map((id) => names.get(id) ?? id)}
      />
    ));
  const groupedPlan = plan && workLayout(plan).length > 0 ? plan : null;
  if (showAll || groupedPlan) {
    return (
      <>
        {groupedPlan && (
          <WorkBlockList
            key={JSON.stringify([session, groupedPlan.id])}
            enabled={active}
            hidden={showAll}
            plan={groupedPlan}
            session={session}
            selected={showAll ? null : (selected ?? flashStep)}
            version={
              groupedPlan.id +
              ":" +
              (entries.findLast((entry) => entry.kind === "status")?.id ?? "")
            }
            progress={progress}
            renderRows={rows}
          />
        )}
        {showAll && (
          <section aria-label="Tasks" data-view="all">
            <ol className="flex flex-col">{rows(chronological)}</ol>
          </section>
        )}
      </>
    );
  }
  if (
    visible.length === 0 &&
    queued.length === 0 &&
    completed.length === 0 &&
    hiddenCompletedIds.size > 0
  ) {
    return (
      <section aria-label="Tasks" data-view="grouped">
        <div
          className="flex flex-col items-start gap-2 rounded-lg bg-muted/40 px-3 py-3 text-sm text-muted-foreground"
          data-testid="tasks-grouped-older-only"
        >
          <p>
            {hiddenCompletedIds.size === 1
              ? "The completed task is older than 48h."
              : `All ${hiddenCompletedIds.size} completed tasks are older than 48h.`}
          </p>
          {onShowAll && (
            <Button
              variant="outline"
              size="sm"
              onClick={onShowAll}
              data-testid="tasks-grouped-show-all"
            >
              <span>Show all tasks</span>
            </Button>
          )}
        </div>
      </section>
    );
  }
  const listItems: ReactNode[] = [
    ...rows(visible),
    ...(queued.length > 0
      ? [
          <li key="__queued-toggle__" role="presentation" className="list-none">
            <button
              type="button"
              aria-expanded={queuedExpanded}
              onClick={onToggleQueued}
              data-testid="tasks-queued-toggle"
              className="my-1 flex w-full cursor-pointer items-center gap-2 rounded-md px-2 py-2 text-sm font-medium text-muted-foreground hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
            >
              <ChevronRightIcon
                aria-hidden
                className={cn("size-4 transition-transform", queuedExpanded && "rotate-90")}
              />
              {`Queued (${queued.length})`}
            </button>
          </li>,
        ]
      : []),
    ...(queued.length > 0 && queuedExpanded ? rows(queued) : []),
    ...(fold !== "none" && completed.length > 0
      ? [
          <li key="__done-toggle__" role="presentation" className="list-none">
            <button
              type="button"
              aria-expanded={expanded}
              onClick={onToggle}
              data-testid="tasks-completed-toggle"
              className="my-1 flex w-full cursor-pointer items-center gap-2 rounded-md px-2 py-2 text-sm font-medium text-muted-foreground hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
            >
              <ChevronRightIcon
                aria-hidden
                className={cn("size-4 transition-transform", expanded && "rotate-90")}
              />
              {fold === "end"
                ? `Completed (${completed.length})`
                : expanded
                  ? `Hide completed (${completed.length})`
                  : `Show completed (${completed.length})`}
            </button>
          </li>,
        ]
      : []),
    ...(expanded && fold !== "none" ? rows(completed) : []),
  ];
  return (
    <section aria-label="Tasks" data-view="grouped">
      <ol className="flex flex-col">{listItems}</ol>
    </section>
  );
}

/**
 * The session's Tasks tab: where its tasks stand, one row each. The agent's
 * notes aren't shown.
 *
 * @param onStartWorkflow - Runs before the empty state's "run a workflow" link
 *   starts one, e.g. to close the drawer it sits in on a phone.
 */
export function TasksPanel({
  conversationId,
  active,
  onStartWorkflow,
  onShowInChat,
  renderWorkflowRuns,
}: {
  conversationId: string;
  active: boolean;
  onStartWorkflow?: () => void;
  /** Called before a task's click scrolls the chat to it, e.g. to close a phone's drawer. */
  onShowInChat?: () => void;
  /**
   * The workflow runs below the session's run of its plan's workflow, shown
   * after the tasks while the panel is active. Passed in because those rows
   * are built from this panel's parts.
   */
  renderWorkflowRuns?: (workflowId: string) => ReactNode;
}) {
  const tasks = useSessionTasks(conversationId, active, "panel");
  const { journal, plan, progress } = tasks;
  const sendReceipt = useSessionTasksActions((state) => state.sendReceipt[conversationId]);
  const { waits } = useTaskWaits(conversationId, tasks, sendReceipt);
  const fold: "none" | "section" | "end" =
    !plan || progress.length <= 8 ? "none" : progress.length > 50 ? "end" : "section";
  const boundaryIndex = journal.entries.findLastIndex(
    (entry) => entry.kind === "plan_status" || isClearedPlan(entry),
  );
  const boundary = boundaryIndex >= 0 ? journal.entries[boundaryIndex] : undefined;
  const runEntries =
    boundaryIndex >= 0 ? journal.entries.slice(boundaryIndex + 1) : journal.entries;
  const activeRunEntry = runEntries.at(-1);
  const activeRunId = activeRunEntry?.scheduled_task_run_id ?? null;
  const viewScope = JSON.stringify([conversationId, active]);
  const boundaryId = boundary?.id ?? null;
  const maxPosition = journal.entries.reduce((max, entry) => Math.max(max, entry.position), -1);
  const tailId = journal.entries.at(-1)?.id ?? null;
  const seenView = useRef<{
    scope: string;
    maxPosition: number;
    tailId: string | null;
    boundaryId: string | null;
    activeRunId: string | null;
    viewGroup: string;
  } | null>(null);
  const seen = seenView.current;
  let viewGroup: string;
  const seenTailPresent =
    seen?.tailId != null && journal.entries.some((entry) => entry.id === seen.tailId);
  if (seen === null || seen.scope !== viewScope || !seenTailPresent) {
    viewGroup = JSON.stringify([viewScope, boundaryId, activeRunId]);
  } else {
    const boundaryAppended =
      boundaryId !== seen.boundaryId && (boundary?.position ?? -1) > seen.maxPosition;
    const activeRunAppended =
      activeRunId !== seen.activeRunId && (activeRunEntry?.position ?? -1) > seen.maxPosition;
    if (boundaryAppended || activeRunAppended) {
      viewGroup = JSON.stringify([viewScope, boundaryId, activeRunId]);
    } else {
      viewGroup = seen.viewGroup;
    }
  }
  seenView.current = {
    scope: viewScope,
    maxPosition:
      seen?.scope === viewScope && seenTailPresent
        ? Math.max(seen.maxPosition, maxPosition)
        : maxPosition,
    tailId,
    boundaryId,
    activeRunId,
    viewGroup,
  };
  const [expandedQueuedGroup, setExpandedQueuedGroup] = useState<string | null>(null);
  if (expandedQueuedGroup !== null && expandedQueuedGroup !== viewGroup)
    setExpandedQueuedGroup(null);
  const queuedExpanded = expandedQueuedGroup === viewGroup;
  const [allViewGroup, setAllViewGroup] = useState<string | null>(null);
  if (allViewGroup !== null && allViewGroup !== viewGroup) setAllViewGroup(null);
  const [windowNowMs, setWindowNowMs] = useState(() => Date.now());
  const entries = tasks.journalSupported ? journal.entries : NO_ENTRIES;
  // WorkBlockList owns its window and reveal state. Its ungrouped rows stay visible.
  const hasWorkGroups = workLayout(plan).length > 0;
  const completedAtByStep = useMemo(
    () =>
      hasWorkGroups
        ? new Map<string, number>()
        : reliableCompletedAtMap(progress, entries, journal.hasOlder),
    [hasWorkGroups, progress, entries, journal.hasOlder],
  );
  const groupedCompleted = useMemo(
    () => progress.filter((item) => !isPinnedStep(item, waits) && item.state === "done"),
    [progress, waits],
  );
  const completedWindow = useMemo(
    () => partitionCompletedByWindow(groupedCompleted, completedAtByStep, windowNowMs),
    [groupedCompleted, completedAtByStep, windowNowMs],
  );
  const { hiddenCompletedIds, nextExpiryAtMs } = completedWindow;
  const hiddenCompletedCount = completedWindow.hiddenCompleted.length;
  const canShowAllView =
    (!tasks.native &&
      (progress.length > 1 || progress.some((item) => isFoldedQueuedStep(item, waits)))) ||
    hiddenCompletedCount > 0;
  const showAll = canShowAllView && allViewGroup === viewGroup;
  const chronologyLoadRef = useRef<{
    scope: string;
    count: number;
    cursor?: string | null;
  } | null>(null);
  const incompleteHistory = showAll && hasIncompleteCurrentRunHistory(entries, journal.hasOlder);
  // Preserve the user's Completed fold choice across live size-band transitions while in All view.
  const [expandedState, setExpandedState] = useState<{ scope: string; fold: string } | null>(null);
  if (expandedState !== null && expandedState.scope !== viewGroup) {
    setExpandedState(null);
  } else if (expandedState !== null && expandedState.fold !== fold) {
    setExpandedState(showAll ? { scope: viewGroup, fold } : null);
  }
  const expanded =
    expandedState !== null && expandedState.scope === viewGroup && expandedState.fold === fold;
  const startWorkflow = useSessionTasksActions((state) => state.startWorkflow[conversationId]);
  const saveWorkflow = useSessionTasksActions((state) => state.saveWorkflow[conversationId]);
  const taskAction = useSessionTasksActions((state) => state.taskAction[conversationId]);
  const stopWork = useSessionTasksActions((state) => state.stopWork[conversationId]);
  const stopping = usePlanStopping(conversationId, tasks.sessionWorking);
  // A run that is already stopping offers no Stop, so its stop message isn't sent twice.
  const stopActiveWork = tasks.sessionWorking && !stopping ? stopWork : undefined;
  const continuePlan = useSessionTasksActions((state) => state.continuePlan[conversationId]);
  const workflowId = planWorkflowId(entries);
  const names = new Map(progress.map((item) => [item.step.id, item.step.name]));
  const empty = progress.length === 0;
  const showPlan = !tasks.loading && !journal.error && progress.length > 0;
  const planComplete = plan !== null && isPlanComplete(progress, planGraphRevision(entries));
  useEffect(() => {
    if (!active || showAll) return;
    if (nextExpiryAtMs === null && hiddenCompletedCount === 0) return;

    let timer: number | null = null;
    const clearTimer = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };
    const refreshIfNeeded = (now: number): boolean => {
      if (
        (nextExpiryAtMs !== null && now >= nextExpiryAtMs) ||
        (hiddenCompletedCount > 0 && now < windowNowMs)
      ) {
        setWindowNowMs(now);
        return true;
      }
      return false;
    };
    const armTimer = (now: number) => {
      clearTimer();
      if (nextExpiryAtMs === null) return;
      const delay = Math.min(Math.max(1, nextExpiryAtMs - now), MAX_EXPIRY_TIMER_MS);
      timer = window.setTimeout(() => {
        timer = null;
        const current = Date.now();
        if (!refreshIfNeeded(current)) armTimer(current);
      }, delay);
    };

    const initialNow = Date.now();
    if (refreshIfNeeded(initialNow)) return;
    armTimer(initialNow);

    const onWake = () => {
      const now = Date.now();
      if (!refreshIfNeeded(now)) armTimer(now);
    };
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") onWake();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("focus", onWake);
    window.addEventListener("pageshow", onWake);
    window.addEventListener("online", onWake);
    return () => {
      clearTimer();
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("focus", onWake);
      window.removeEventListener("pageshow", onWake);
      window.removeEventListener("online", onWake);
    };
  }, [active, showAll, nextExpiryAtMs, hiddenCompletedCount, windowNowMs]);
  useEffect(() => {
    if (!incompleteHistory) {
      chronologyLoadRef.current = null;
      return;
    }
    if (!active || !showPlan || journal.olderError || journal.loadingOlder) return;
    const tracker = chronologyLoadRef.current;
    if (
      tracker &&
      tracker.scope === viewGroup &&
      (tracker.count >= MAX_CHRONOLOGY_OLDER_PAGES || tracker.cursor === journal.olderCursor)
    ) {
      return;
    }
    chronologyLoadRef.current = {
      scope: viewGroup,
      count: tracker && tracker.scope === viewGroup ? tracker.count + 1 : 1,
      cursor: journal.olderCursor,
    };
    journal.loadOlder();
  }, [active, showPlan, incompleteHistory, viewGroup, journal]);

  const scrollRef = useRef<HTMLDivElement>(null);
  const [stuck, setStuck] = useState(false);
  const [flashStep, setFlashStep] = useState<string | null>(null);
  const jumpToStep = useCallback((stepId: string): boolean => {
    const rows = scrollRef.current?.querySelectorAll<HTMLElement>("[data-step-id]") ?? [];
    const row = [...rows].find((element) => element.dataset.stepId === stepId);
    if (!row?.isConnected) return false;
    const workGroups = row.closest("[data-work-groups]");
    // Wait for group links and the history filter to settle before centering the row.
    if (workGroups?.getAttribute("aria-busy") === "true") return false;
    row.tabIndex = -1;
    row.focus({ preventScroll: true });
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    row.scrollIntoView({ block: "center", behavior: reduceMotion ? "auto" : "smooth" });
    setFlashStep(stepId);
    return true;
  }, []);
  useEffect(() => {
    if (!flashStep) return;
    const timer = window.setTimeout(() => setFlashStep(null), 1400);
    return () => window.clearTimeout(timer);
  }, [flashStep]);
  // A click on a task's chat marker asks for its row once the tab shows. The request stays
  // until a row on the page shows it: the rail may still be opening, or remount this panel.
  const taskToShow = useSessionTasksActions((state) => state.taskToShow);
  useEffect(() => {
    if (!active || !showPlan || taskToShow?.conversationId !== conversationId) return;
    if (!showAll && hiddenCompletedIds.has(taskToShow.stepId) && canShowAllView) {
      setAllViewGroup(viewGroup);
      return;
    }
    if (
      !showAll &&
      fold !== "none" &&
      !expanded &&
      progress.some(
        (item) =>
          item.step.id === taskToShow.stepId && !isPinnedStep(item, waits) && item.state === "done",
      )
    ) {
      setExpandedState({ scope: viewGroup, fold });
      return;
    }
    if (
      !showAll &&
      !queuedExpanded &&
      progress.some((item) => item.step.id === taskToShow.stepId && isFoldedQueuedStep(item, waits))
    ) {
      setExpandedQueuedGroup(viewGroup);
      return;
    }
    let frame = 0;
    let attempts = 0;
    const attempt = () => {
      if (!jumpToStep(taskToShow.stepId) && ++attempts < TASK_TO_SHOW_FRAMES) {
        frame = requestAnimationFrame(attempt);
        return;
      }
      useSessionTasksActions.setState((state) =>
        state.taskToShow === taskToShow ? { taskToShow: null } : state,
      );
    };
    frame = requestAnimationFrame(attempt);
    return () => cancelAnimationFrame(frame);
  }, [
    active,
    showPlan,
    taskToShow,
    conversationId,
    jumpToStep,
    showAll,
    hiddenCompletedIds,
    canShowAllView,
    expanded,
    fold,
    progress,
    queuedExpanded,
    viewGroup,
    waits,
  ]);
  const [graphOpen, setGraphOpen] = useState(false);
  // The panel stays mounted across sessions, so a switch closes the graph rather than hiding it.
  const [graphConversationId, setGraphConversationId] = useState(conversationId);
  if (graphConversationId !== conversationId) {
    setGraphConversationId(conversationId);
    setGraphOpen(false);
  }
  const location = useLocation();
  const navigate = useNavigate();
  const showInChat = useCallback(
    (markerId: string) => {
      // The graph covers the chat it scrolls.
      setGraphOpen(false);
      onShowInChat?.();
      const pathname = `/c/${encodeURIComponent(conversationId)}`;
      const search = messageDeepLinkParams(new URLSearchParams(location.search), markerId);
      navigate(`${pathname}?${search}`, { replace: location.pathname === pathname });
    },
    [conversationId, location.pathname, location.search, navigate, onShowInChat],
  );
  const openSession = useCallback(
    (targetSessionId: string) => {
      setGraphOpen(false);
      onShowInChat?.();
      navigate(`/c/${encodeURIComponent(targetSessionId)}`);
    },
    [navigate, onShowInChat],
  );
  // The question each waiting task's agent waits on, by step ID. A string, so the
  // selection only changes when the questions do.
  const questionsJson = useConversationEntryValue(conversationId, (state) =>
    JSON.stringify(pendingWorkflowQuestions(state.blocks, conversationId)),
  );
  const questions = useMemo(
    () => new Map<string, string>(JSON.parse(questionsJson) as [string, string][]),
    [questionsJson],
  );
  const nativeMarkersJson = useConversationEntryValue(conversationId, (state) =>
    JSON.stringify(
      state.blocks.flatMap((block) => {
        const activity = block.type === "native_tool" ? readTaskActivity(block.data) : null;
        return activity?.kind === "task" && activity.native ? [taskMarkerId(activity)] : [];
      }),
    ),
  );
  const nativeMarkerIds = useMemo(
    () => new Set<string>(JSON.parse(nativeMarkersJson) as string[]),
    [nativeMarkersJson],
  );
  // The agent can't read a message while it waits on a task's question, so that
  // task's Continue shows the question instead.
  const menuActionFor = (item: StepProgress) => {
    const wait = waits.get(item.step.id);
    if (wait) {
      if (wait.receipt === "accepted" && !tasks.sessionWorking && continuePlan)
        return { action: "continue" as const, onSelect: () => continuePlan(planName(plan)) };
      return undefined;
    }
    if (item.derivedChildWait) return undefined;
    const menuAction = taskMenuAction(item, taskAction, stopActiveWork);
    const questionId =
      item.state === "needs_input"
        ? (item.derivedUserCardWait?.elicitationId ?? questions.get(item.step.id))
        : undefined;
    return menuAction && questionId
      ? { ...menuAction, onSelect: () => showInChat(questionId) }
      : menuAction;
  };

  return (
    <div
      ref={scrollRef}
      className="flex min-h-0 flex-1 flex-col overflow-y-auto"
      data-testid="tasks-panel"
      data-tasks-scroll=""
      onScroll={(event) => setStuck(event.currentTarget.scrollTop > 0)}
    >
      <div className={cn("flex flex-1 flex-col gap-7 px-2 pb-4", !showPlan && "pt-4")}>
        {tasks.loading ? (
          <div role="status" aria-label="Loading tasks" className="flex flex-col gap-4 px-4 pt-1">
            <span className="h-3 w-24 animate-pulse rounded-full bg-muted motion-reduce:animate-none" />
            {[64, 80, 52].map((width) => (
              <span key={width} className="flex items-start gap-3">
                <span className="size-[18px] shrink-0 animate-pulse rounded-full bg-muted motion-reduce:animate-none" />
                <span className="flex flex-1 flex-col gap-1.5 pt-0.5">
                  <span
                    className="h-3 animate-pulse rounded-full bg-muted motion-reduce:animate-none"
                    style={{ width: `${width}%` }}
                  />
                  <span className="h-2.5 w-2/5 animate-pulse rounded-full bg-muted/70 motion-reduce:animate-none" />
                </span>
              </span>
            ))}
          </div>
        ) : journal.error ? (
          <div role="alert" className="px-2 py-6 text-center text-sm text-muted-foreground">
            <p>{journal.error.message}</p>
            <Button variant="outline" size="sm" className="mt-2" onClick={journal.retry}>
              Retry
            </Button>
          </div>
        ) : empty ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-1.5 px-6 text-center">
            <ListChecksIcon aria-hidden className="mb-1.5 size-6 text-muted-foreground" />
            <p className="text-ui font-medium">No tasks yet</p>
            <p className="max-w-64 text-sm text-muted-foreground">
              Tasks show up here when the agent makes a to-do list
              {startWorkflow && (
                <>
                  {" "}
                  or you{" "}
                  <RunWorkflowMenu
                    // A new one for each session, so a pending check opens nothing in the next.
                    key={conversationId}
                    className="cursor-pointer font-medium text-link hover:underline focus-visible:underline focus-visible:outline-none data-[state=open]:underline"
                    onStart={(...choice) => {
                      onStartWorkflow?.();
                      startWorkflow(...choice);
                    }}
                  >
                    run a workflow
                  </RunWorkflowMenu>
                </>
              )}
              .
            </p>
          </div>
        ) : (
          <>
            <TasksHeader
              reviewing={[...waits.values()].filter((wait) => wait.receipt === "accepted").length}
              plan={plan}
              motherPlan={Boolean(tasks.motherPlan)}
              workflowId={workflowId}
              progress={progress}
              paused={tasks.paused}
              stuck={stuck}
              onSelect={(stepId) => {
                if (!jumpToStep(stepId))
                  useSessionTasksActions.setState({ taskToShow: { conversationId, stepId } });
              }}
              onSaveWorkflow={
                saveWorkflow && plan ? () => saveWorkflow(planName(plan) ?? "") : undefined
              }
              onContinuePlan={continuePlan && (() => continuePlan(planName(plan)))}
              menuActionFor={menuActionFor}
              onStop={planComplete ? undefined : stopActiveWork}
              stopping={!planComplete && stopping && stopWork !== undefined}
              onOpenGraph={plan ? () => setGraphOpen(true) : undefined}
              showAll={showAll}
              hiddenCompletedCount={showAll ? 0 : hiddenCompletedCount}
              onToggleAllView={
                canShowAllView
                  ? () => {
                      if (showAll) setWindowNowMs(Date.now());
                      setAllViewGroup(showAll ? null : viewGroup);
                    }
                  : undefined
              }
            />
            {incompleteHistory && (
              <div className="px-2 py-1 text-sm text-muted-foreground">
                {journal.loadingOlder ? (
                  <span role="status">Loading…</span>
                ) : (
                  <>
                    {journal.olderError && <p role="alert">Earlier history is unavailable.</p>}
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        chronologyLoadRef.current = {
                          scope: viewGroup,
                          count: 1,
                          cursor: journal.olderCursor,
                        };
                        journal.loadOlder();
                      }}
                    >
                      {journal.olderError ? "Retry" : "Load more"}
                    </Button>
                  </>
                )}
              </div>
            )}
            <TaskList
              active={active}
              plan={plan}
              session={conversationId}
              selected={taskToShow?.conversationId === conversationId ? taskToShow.stepId : null}
              progress={progress}
              waits={waits}
              motherPlan={Boolean(tasks.motherPlan)}
              fold={fold}
              showAll={showAll}
              hiddenCompletedIds={hiddenCompletedIds}
              onShowAll={canShowAllView ? () => setAllViewGroup(viewGroup) : undefined}
              expanded={expanded}
              onToggle={() => setExpandedState(expanded ? null : { scope: viewGroup, fold })}
              queuedExpanded={queuedExpanded}
              onToggleQueued={() => setExpandedQueuedGroup(queuedExpanded ? null : viewGroup)}
              entries={entries}
              names={names}
              flashStep={flashStep}
              onShowInChat={showInChat}
              onOpenSession={openSession}
              menuActionFor={menuActionFor}
              nativeMarkerIds={nativeMarkerIds}
            />
            {active && workflowId && renderWorkflowRuns?.(workflowId)}
            {plan && graphOpen && (
              <Suspense fallback={null}>
                <WorkflowGraphOverlay
                  title={planName(plan) ?? "Tasks"}
                  steps={progress.map((item) => item.step)}
                  progress={progress}
                  menuActionFor={menuActionFor}
                  onClose={() => setGraphOpen(false)}
                />
              </Suspense>
            )}
          </>
        )}
      </div>
    </div>
  );
}
