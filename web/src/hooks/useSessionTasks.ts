// A session's tasks for the Tasks tab and the chat's task preview: its plan's
// steps when it has a plan, otherwise the agent's own task list.

import { QueryClient, QueryClientContext, skipToken, useQuery } from "@tanstack/react-query";
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { useChildSessions } from "@/hooks/useChildSessions";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useOptionalHosts } from "@/hooks/useHosts";
import {
  useExternalLinkedSummaryPolling,
  useSessionJournal,
  type SessionJournalView,
} from "@/hooks/useSessionJournal";
import { useSessionWorking } from "@/hooks/useSessionWorking";
import { useOptionalLoadedConversations } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { hasPendingOwnElicitation } from "@/lib/blocks";
import { nativeCodingAgentForSubagentWrapper, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { parentIdFromLabels } from "@/lib/sessionHost";
import {
  currentPlan,
  pausedLabel,
  planSteps,
  planWorkflowId,
  resolveStepLinks,
  sessionTaskList,
  WORKFLOW_QUESTION_PHASE,
  type JournalEntry,
  type LinkedSessionLive,
  type PausedLabel,
  type SessionTaskList,
  type StepWaitSummaryWire,
} from "@/lib/sessionJournal";
import type { Session } from "@/lib/types";
import { currentWorkProgress } from "@/lib/workBlocks";

const NO_ENTRIES: JournalEntry[] = [];
const NO_STEP_WAITS: Record<string, StepWaitSummaryWire[]> = {};
const TIMER_BACKOFF_MS = [5_000, 10_000, 15_000] as const;
const NO_SESSION_QUERY_CLIENT = new QueryClient();

export interface SessionTasksView extends SessionTaskList {
  /** The session's journal; empty on servers that keep none. */
  journal: SessionJournalView;
  /** Whether the server keeps session journals. */
  journalSupported: boolean;
  /** True until it's known whether the session has a plan. */
  loading: boolean;
  /**
   * Whether the session's work is in flight, so a started task is running: its
   * turn, a background task (such as a shell the agent left running between
   * turns) or a sub-agent it started.
   */
  sessionWorking: boolean;
  /**
   * What the list says while the session is idle with tasks the agent could
   * run and none waiting for the user: "Stopped", or "Run ended" after an
   * automation run. Null otherwise.
   */
  paused: PausedLabel | null;
}

/**
 * @param conversationId - The session; undefined while it has none.
 * @param enabled - Whether to load the journal now, e.g. while the tab shows.
 * @param surface - Only the open Tasks panel schedules automatic wait refreshes.
 */
export function useSessionTasks(
  conversationId: string | undefined,
  enabled: boolean,
  surface: "preview" | "panel" = "preview",
): SessionTasksView {
  const serverInfo = useServerInfo();
  const workflowsEnabled = isFeatureEnabled(serverInfo, "workflows");
  const journalSupported =
    workflowsEnabled && serverInfo !== "loading" && serverInfo.session_journal === true;
  const { children } = useChildSessions(conversationId ?? null);
  const childIds = useMemo(() => new Set(children.map((child) => child.id)), [children]);
  const journal = useSessionJournal(conversationId, enabled && journalSupported);
  const queryClient = useContext(QueryClientContext);
  const { data: currentSession } = useQuery<Session>(
    {
      queryKey: ["session", queryClient && conversationId ? conversationId : null],
      queryFn: skipToken,
      enabled: false,
    },
    queryClient ?? NO_SESSION_QUERY_CLIENT,
  );
  const nativeTasks = useConversationEntryValue(conversationId ?? null, (state) => state.todos);
  // The same list the Agents rail reads. A side chat isn't delegated work.
  const loadedPages = useOptionalLoadedConversations();
  const { data: hosts } = useOptionalHosts();
  const workersRunning = children.some(
    (child) => child.busy && parentIdFromLabels(child.labels) === null,
  );
  const selfWorking = useSessionWorking(conversationId ?? null);
  const sessionWorking = selfWorking || workersRunning;
  // A question or permission prompt in the chat waiting for the user's answer. A
  // workflow question marks only its own task, which the journal already shows.
  const awaitingUser = useConversationEntryValue(conversationId ?? null, (state) =>
    hasPendingOwnElicitation(
      state.blocks.filter(
        (block) => block.type === "elicitation" && block.phase !== WORKFLOW_QUESTION_PHASE,
      ),
      conversationId ?? null,
    ),
  );
  const entries = journalSupported ? journal.entries : NO_ENTRIES;
  const journalLinked = journalSupported ? journal.linkedSessions : undefined;
  const stepWaits = journalSupported ? (journal.stepWaits ?? NO_STEP_WAITS) : NO_STEP_WAITS;
  const panelActive = enabled && journalSupported && surface === "panel";
  const refreshWaits = panelActive ? journal.refreshWaits : undefined;
  useExternalLinkedSummaryPolling(
    conversationId,
    enabled && journalSupported && journal.hydrated === true,
    entries,
    journalLinked,
    journal.hasOlder,
    childIds,
    panelActive ? stepWaits : undefined,
  );
  const respondedElicitationIdsJson = useConversationEntryValue(conversationId ?? null, (state) =>
    JSON.stringify(
      state.blocks
        .flatMap((block) =>
          block.type === "elicitation" && block.status === "responded" ? [block.elicitationId] : [],
        )
        .sort(),
    ),
  );
  const respondedElicitationIds = useMemo(
    () => new Set<string>(JSON.parse(respondedElicitationIdsJson) as string[]),
    [respondedElicitationIdsJson],
  );
  const invalidatedCardsRef = useRef<{ conv: string | undefined; ids: Set<string> }>({
    conv: conversationId,
    ids: new Set(),
  });
  if (invalidatedCardsRef.current.conv !== conversationId) {
    invalidatedCardsRef.current = { conv: conversationId, ids: new Set() };
  }
  useEffect(() => {
    if (!refreshWaits) return;
    let newlyAnswered = false;
    for (const waits of Object.values(stepWaits)) {
      for (const wait of waits) {
        if (
          wait.kind === "user_card" &&
          wait.active &&
          wait.elicitation_id &&
          respondedElicitationIds.has(wait.elicitation_id) &&
          !invalidatedCardsRef.current.ids.has(wait.elicitation_id)
        ) {
          invalidatedCardsRef.current.ids.add(wait.elicitation_id);
          newlyAnswered = true;
        }
      }
    }
    if (newlyAnswered) {
      refreshWaits();
    }
  }, [refreshWaits, stepWaits, respondedElicitationIds]);
  const plan = useMemo(() => currentPlan(entries), [entries]);
  const activeStepIds = useMemo(
    () => (plan ? new Set(planSteps(plan).map((step) => step.id)) : null),
    [plan],
  );
  const stepLinks = useMemo(() => resolveStepLinks(entries), [entries]);
  const allLinkedIds = useMemo(() => {
    const set = new Set<string>();
    for (const [stepId, ids] of stepLinks) {
      if (activeStepIds && !activeStepIds.has(stepId)) continue;
      for (const id of ids) set.add(id);
    }
    return set;
  }, [stepLinks, activeStepIds]);
  const allHydratableSessionIds = useMemo(() => {
    const set = new Set<string>(allLinkedIds);
    for (const [stepId, waits] of Object.entries(stepWaits)) {
      if (activeStepIds && !activeStepIds.has(stepId)) continue;
      for (const wait of waits) {
        if (wait.kind === "peer_message" && wait.peer_session_id) {
          set.add(wait.peer_session_id);
        }
      }
    }
    return set;
  }, [allLinkedIds, stepWaits, activeStepIds]);
  const hasDelegatedChildren = children.some(
    (child) =>
      nativeCodingAgentForSubagentWrapper(child.labels?.[WRAPPER_LABEL_KEY]) == null &&
      parentIdFromLabels(child.labels) === null,
  );
  const parentIdentityKnown = queryClient == null || currentSession !== undefined;
  const isChildSession = Boolean(currentSession?.parentSessionId);
  const isWorkflowPlan = Boolean(planWorkflowId(entries));
  const motherPlan =
    parentIdentityKnown &&
    !isChildSession &&
    !isWorkflowPlan &&
    (hasDelegatedChildren || allLinkedIds.size > 0);
  const earliestTimer = useMemo(() => {
    if (isWorkflowPlan) return null;
    let earliest: { fireAt: number; durable: boolean } | null = null;
    for (const [stepId, waits] of Object.entries(stepWaits)) {
      if (activeStepIds && !activeStepIds.has(stepId)) continue;
      for (const wait of waits) {
        if (wait.kind === "timer" && wait.active && typeof wait.fire_at === "number") {
          const isDurable = wait.durable === true;
          if (
            earliest === null ||
            wait.fire_at < earliest.fireAt ||
            (wait.fire_at === earliest.fireAt && isDurable && !earliest.durable)
          ) {
            earliest = { fireAt: wait.fire_at, durable: isDurable };
          }
        }
      }
    }
    return earliest;
  }, [stepWaits, activeStepIds, isWorkflowPlan]);
  const [timerRetryNonce, setTimerRetryNonce] = useState(0);
  const [nowSeconds, setNowSeconds] = useState(() => Math.floor(Date.now() / 1000));
  const timerRetryRef = useRef<{ key: string | null; attempt: number }>({
    key: null,
    attempt: 0,
  });
  useEffect(() => {
    if (!refreshWaits || !conversationId || earliestTimer === null) {
      timerRetryRef.current = { key: null, attempt: 0 };
      return;
    }
    const slotKey = `${conversationId}:${earliestTimer.fireAt}:${earliestTimer.durable ? "d" : "m"}`;
    if (timerRetryRef.current.key !== slotKey) {
      timerRetryRef.current = { key: slotKey, attempt: 0 };
    }
    const nowSec = Math.floor(Date.now() / 1000);
    setNowSeconds(nowSec);
    if (!earliestTimer.durable && nowSec > earliestTimer.fireAt + 35) return;
    const attempt = timerRetryRef.current.attempt;
    const delayMs =
      attempt === 0 && nowSec <= earliestTimer.fireAt
        ? Math.max(1_000, (earliestTimer.fireAt + 1) * 1000 - Date.now())
        : TIMER_BACKOFF_MS[Math.min(Math.max(0, attempt - 1), TIMER_BACKOFF_MS.length - 1)];
    const timer = window.setTimeout(() => {
      const nextNow = Math.floor(Date.now() / 1000);
      setNowSeconds(nextNow);
      refreshWaits();
      if (
        earliestTimer.durable ||
        (nextNow <= earliestTimer.fireAt + 35 && attempt < TIMER_BACKOFF_MS.length)
      ) {
        timerRetryRef.current = {
          key: slotKey,
          attempt: Math.min(attempt + 1, TIMER_BACKOFF_MS.length),
        };
        setTimerRetryNonce((value) => value + 1);
      }
    }, delayMs);
    return () => window.clearTimeout(timer);
  }, [refreshWaits, conversationId, earliestTimer, timerRetryNonce]);

  const linkedSessions = useMemo(() => {
    const map = new Map<string, LinkedSessionLive>();
    if (journalLinked) {
      for (const [id, summary] of Object.entries(journalLinked)) {
        map.set(id, { ...summary });
      }
    }
    const hostOfflineById = new Map<string, boolean>();
    for (const host of hosts ?? []) {
      hostOfflineById.set(host.host_id, host.status === "offline");
    }
    for (const child of children) {
      const prev = map.get(child.id);
      map.set(child.id, {
        ...prev,
        id: child.id,
        title: child.title ?? prev?.title ?? null,
        archived: child.archived ?? prev?.archived ?? false,
        busy: child.busy,
        current_task_status: child.current_task_status,
        pending_elicitations_count: child.pending_elicitations_count,
        last_task_error: child.last_task_error ?? null,
        activity_unverified: child.activity_unverified ?? false,
        host_id: child.host_id ?? prev?.host_id ?? null,
        sessionName: child.session_name,
        tool: child.tool,
      });
    }
    const childIdsLocal = childIds;
    if (allHydratableSessionIds.size > 0 && loadedPages) {
      for (const page of loadedPages.pages) {
        for (const conv of page.data) {
          if (!allHydratableSessionIds.has(conv.id)) continue;
          const prev = map.get(conv.id);
          if (childIdsLocal.has(conv.id)) {
            if (conv.host_online === false && prev) {
              map.set(conv.id, { ...prev, hostOffline: true });
            }
            continue;
          }
          const ownStatus =
            prev?.current_task_status ?? conv.foreground_status ?? conv.status ?? null;
          map.set(conv.id, {
            ...prev,
            id: conv.id,
            title: prev?.title ?? conv.title ?? null,
            archived: prev?.archived ?? conv.archived ?? false,
            busy: prev !== undefined ? Boolean(prev.busy) : ownStatus === "running",
            current_task_status: ownStatus,
            pending_elicitations_count:
              prev?.pending_elicitations_count ?? conv.pending_elicitations_count ?? 0,
            host_id: prev?.host_id ?? conv.host_id ?? null,
            hostOffline: conv.host_online === false ? true : prev?.hostOffline,
          });
        }
      }
    }
    for (const [id, entry] of map) {
      if (entry.host_id && hostOfflineById.get(entry.host_id) === true) {
        map.set(id, { ...entry, hostOffline: true });
      }
    }
    return map;
  }, [journalLinked, children, childIds, loadedPages, hosts, allHydratableSessionIds]);

  // Plans without step links keep upstream's sub-agent activity contract;
  // linked mother plans isolate unlinked started steps to foreground work.
  const effectiveSelfWorking = allLinkedIds.size === 0 ? sessionWorking : selfWorking;
  const tasks = sessionTaskList(
    entries,
    journal.error ? [] : nativeTasks,
    sessionWorking,
    awaitingUser,
    {
      motherPlan,
      selfWorking: effectiveSelfWorking,
      linkedSessions,
      stepWaits,
      respondedElicitationIds,
      nowSeconds,
    },
  );
  const progress = currentWorkProgress(tasks.plan, tasks.progress);
  return {
    ...tasks,
    progress,
    journal,
    journalSupported,
    loading: serverInfo === "loading" || journal.isLoading,
    sessionWorking,
    paused: pausedLabel(progress, entries, sessionWorking, undefined, motherPlan),
  };
}
