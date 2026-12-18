import { useContext } from "react";
import { QueryClientContext, useQuery } from "@tanstack/react-query";
import { ArrowDownIcon, ClockIcon, ListChecksIcon, StarIcon } from "lucide-react";
import { taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { cn } from "@/lib/utils";
import { boardAttention, countWaitingRows } from "./boardAttentionData";
import {
  ageChipState,
  checklistSummary,
  taskStartMs,
  useAttentionList,
  type AgeChipInfo,
  type AttentionRowData,
} from "./taskAttentionApi";
import { isOpenTask, useTaskBoardData, type BoardTask } from "./taskBoardData";
import { useBoardPromptSessions, type BoardSession } from "./taskBoardNative";
import { useBoardPreferences } from "./taskBoardPreferences";
import { t } from "./taskBoardText";
import "./taskAttention.css";

const EMPTY_SILENT_IDS = new Set<string>();

export function TaskAgeChip({
  info,
  expectedBySec,
}: {
  info: AgeChipInfo;
  expectedBySec?: number | null;
}) {
  const hint = expectedBySec
    ? t(`attn.age.hint.${info.tone}`, { age: info.label })
    : t("attn.age.hint.none", { age: info.label });
  return (
    <span
      className={`tb-age-chip ${info.tone}${info.silent ? " silent" : ""}`}
      title={info.silent ? `${hint} · ${t("attn.age.silent")}` : hint}
      aria-label={hint}
    >
      {info.label}
    </span>
  );
}

export function TaskRowAttentionMarks({
  task,
  attention,
  effectiveExpectedBy,
  reminderCount = 0,
  silent = false,
  nowMs,
}: {
  task: BoardTask;
  attention?: AttentionRowData | null;
  effectiveExpectedBy?: number | null;
  reminderCount?: number;
  silent?: boolean;
  nowMs?: number;
}) {
  const open = isOpenTask(task);
  const star = attention?.star ?? 0;
  const age = open
    ? ageChipState(
        taskStartMs(task),
        effectiveExpectedBy ?? attention?.expected_by ?? null,
        nowMs,
        silent,
      )
    : null;
  const ck = checklistSummary(attention?.checklist);
  const closedUnticked = !open && ck.unticked > 0;

  if (!star && !age && ck.total === 0 && reminderCount === 0) return null;

  return (
    <span className="tb-attn-marks">
      {star === 1 && (
        <span className="tb-attn-star" title={t("attn.star.up")}>
          <StarIcon size={13} fill="currentColor" aria-hidden="true" />
        </span>
      )}
      {star === -1 && (
        <span className="tb-attn-star low" title={t("attn.star.down")}>
          <ArrowDownIcon size={13} aria-hidden="true" />
        </span>
      )}
      {age && (
        <TaskAgeChip info={age} expectedBySec={effectiveExpectedBy ?? attention?.expected_by} />
      )}
      {ck.total > 0 && (
        <span
          className={`tb-attn-glyph${closedUnticked ? " warn" : ""}`}
          title={
            closedUnticked
              ? t("attn.checklist.closedUnticked", { unticked: ck.unticked, total: ck.total })
              : t("attn.checklist.progress", { done: ck.done, total: ck.total })
          }
        >
          <ListChecksIcon size={12} aria-hidden="true" />
          {`${ck.done}/${ck.total}`}
        </span>
      )}
      {reminderCount > 0 && (
        <span className="tb-attn-glyph" title={t("attn.reminders.count", { count: reminderCount })}>
          <ClockIcon size={12} aria-hidden="true" />
          {reminderCount}
        </span>
      )}
    </span>
  );
}

export function HistoryUntickedBadge({ attention }: { attention?: AttentionRowData | null }) {
  const ck = checklistSummary(attention?.checklist);
  if (ck.unticked <= 0) return null;
  return (
    <span
      className="tb-attn-glyph warn"
      title={t("attn.checklist.closedUnticked", { unticked: ck.unticked, total: ck.total })}
    >
      <ListChecksIcon size={12} aria-hidden="true" />
      {`${ck.done}/${ck.total}`}
    </span>
  );
}

export function TaskBoardNavBadge({ isTaskBoardPage }: { isTaskBoardPage: boolean }) {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  if (!taskBoardNativeAttentionAvailable(info) || !queryClient) return null;
  return <TaskBoardNavBadgeBody isTaskBoardPage={isTaskBoardPage} />;
}

function TaskBoardNavBadgeBody({ isTaskBoardPage }: { isTaskBoardPage: boolean }) {
  const [preferences] = useBoardPreferences();
  // TaskBoardPage owns which feeds load per tab (e.g. Overview/Documents skip full lists);
  // read the shared cache on-board and poll only while navigating elsewhere.
  const fetchOffBoard = !isTaskBoardPage;
  const tasksQuery = useTaskBoardData(fetchOffBoard);
  const sessionsQuery = useQuery<{ rows: BoardSession[]; startedAt: number }>({
    queryKey: ["taskBoard", "sessions"],
    queryFn: async () => {
      const response = await authenticatedFetch("/v1/sessions?kind=any&visibility=all&limit=200");
      if (!response.ok) return { rows: [], startedAt: performance.now() };
      const payload = (await response.json()) as { data?: BoardSession[] };
      return { rows: payload.data ?? [], startedAt: performance.now() };
    },
    enabled: fetchOffBoard,
    staleTime: 60_000,
    retry: false,
  });
  const attentionList = useAttentionList(undefined, undefined, fetchOffBoard);
  const sessions = sessionsQuery.data?.rows ?? [];
  const prompts = useBoardPromptSessions(sessions);
  const attention = boardAttention(
    tasksQuery.data?.tasks ?? [],
    prompts.sessions,
    EMPTY_SILENT_IDS,
    undefined,
    preferences.replyTier,
    attentionList.data?.items ?? [],
  );
  const count = countWaitingRows(attention.waiting);
  if (count <= 0) return null;
  return (
    <span
      data-testid="task-board-nav-badge"
      className={cn(
        "ml-auto inline-flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[0.75em] font-medium text-[var(--sidebar-active-foreground)] tabular-nums",
        isTaskBoardPage ? "bg-transparent" : "bg-[var(--sidebar-active)]",
      )}
    >
      {count}
    </span>
  );
}
