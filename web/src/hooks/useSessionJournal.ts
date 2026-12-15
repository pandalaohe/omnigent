// A session's journal for the Tasks tab: one page of the newest entries,
// older pages only on request, kept live by `session.journal.appended` and
// caught up when the stream reopens. Every read is one bounded page; when
// older pages exist, the newest plan and statuses are read too, so every step
// of the plan shows where it stands.

import {
  QueryClientContext,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
  replaceEqualDeep,
  type InfiniteData,
  type Query,
  type QueryClient,
} from "@tanstack/react-query";
import { useContext, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
  fetchJournalEntryPosition,
  fetchJournalPage,
  currentPlan,
  currentRunEntries,
  mergeJournalEntries,
  planSteps,
  resolveStepLinks,
  sessionJournalKey,
  statusOf,
  type JournalEntry,
  type JournalPage,
  type LinkedSessionSummaryWire,
} from "@/lib/sessionJournal";
import { isSessionStreamOpen, subscribeSessionStreams } from "@/lib/sessionStreamSignals";
import { isTempConvId } from "@/lib/tempConversationId";

const PAGE_SIZE = "100";
/** How often the tab catches up while its stream is down or synchronization failed. */
export const JOURNAL_FALLBACK_REFETCH_MS = 30_000;
/** How often active non-child linked peers refresh their status summaries while visible. */
export const LINKED_SUMMARY_POLL_MS = 15_000;
// A catch-up reads at most this many pages; past that the tab refetches instead.
const CATCH_UP_MAX_PAGES = 5;
// Cursor cap for step dispatch history beyond the initial page.
const DISPATCH_MAX_PAGES = 10;

type JournalData = InfiniteData<JournalPage, string | null>;
// A response can predate live events received during its fetch. Keep those
// events until the response is installed; query GC releases abandoned buffers.
const liveEntriesDuringFetch = new WeakMap<Query, Map<string, JournalEntry>>();
// Live SSE entries that introduced unhydrated linked session IDs awaiting one summary fetch.
const liveLinkedEntriesPendingHydration = new WeakMap<Query, Set<string>>();
// Single-flight hydration guard per cached journal query so burst events never overlap GETs.
const liveHydrationInFlight = new WeakMap<Query, boolean>();

interface ExternalPollObserver {
  externalIds: Set<string>;
  externalSteps: Set<string>;
  olderExist: boolean;
}

interface ExternalPollSlot {
  observers: Set<ExternalPollObserver>;
  timer: number | null;
  inFlight: boolean;
}

// One session-keyed poll timer per (QueryClient, conversationId) shared across observers.
const externalPollSlots = new WeakMap<QueryClient, Map<string, ExternalPollSlot>>();

async function drainLiveLinkedHydration(
  queryClient: QueryClient,
  conversationId: string,
): Promise<void> {
  const key = sessionJournalKey(conversationId);
  const targetQuery = queryClient.getQueryCache().find({ queryKey: key, exact: true });
  if (!targetQuery || liveHydrationInFlight.get(targetQuery)) return;
  const initialSet = liveLinkedEntriesPendingHydration.get(targetQuery);
  if (!initialSet || initialSet.size === 0) return;

  liveHydrationInFlight.set(targetQuery, true);
  try {
    /* oxlint-disable no-await-in-loop -- bounded single-flight drain across burst entries */
    for (let pass = 0; pass < 3; pass += 1) {
      const currentSet = liveLinkedEntriesPendingHydration.get(targetQuery);
      if (!currentSet || currentSet.size === 0) break;
      const drainedIds = [...currentSet];
      for (const entryId of drainedIds) currentSet.delete(entryId);
      const page = await fetchJournalPage(conversationId, {
        order: "desc",
        limit: PAGE_SIZE,
      });
      const currentData = queryClient.getQueryData<JournalData>(key);
      if (currentData && page.linked_sessions) {
        queryClient.setQueryData<JournalData>(
          key,
          withEntries(currentData, [], page.linked_sessions),
        );
      }
    }
    /* oxlint-enable no-await-in-loop */
  } catch {
    // Best-effort live link summary hydration; next poll or stream update retries.
  } finally {
    liveHydrationInFlight.delete(targetQuery);
    const remaining = liveLinkedEntriesPendingHydration.get(targetQuery);
    if (remaining && remaining.size === 0) {
      liveLinkedEntriesPendingHydration.delete(targetQuery);
    }
  }
}

function referencedSessionIds(entry: JournalEntry): string[] {
  if (entry.kind === "dispatch") {
    const sid = entry.content.session_id;
    return typeof sid === "string" && sid.trim() ? [sid] : [];
  }
  if (entry.kind === "status" && Array.isArray(entry.content.linked_sessions)) {
    return entry.content.linked_sessions.filter(
      (sid): sid is string => typeof sid === "string" && sid.trim().length > 0,
    );
  }
  return [];
}

function mergeLinkedMaps(
  pages: readonly JournalPage[] | undefined,
): Record<string, LinkedSessionSummaryWire> {
  const merged: Record<string, LinkedSessionSummaryWire> = {};
  if (!pages) return merged;
  for (const page of [...pages].reverse()) {
    if (page.linked_sessions) Object.assign(merged, page.linked_sessions);
  }
  return merged;
}

function newestEntry(data: JournalData | undefined): JournalEntry | undefined {
  let newest: JournalEntry | undefined;
  for (const page of data?.pages ?? []) {
    for (const entry of page.data) {
      if (!newest || entry.position > newest.position) newest = entry;
    }
  }
  return newest;
}

/**
 * Whether entries in position order hold every entry from the journal's start
 * through a position. Positions run 0, 1, 2, … without gaps.
 */
function holdsJournalThrough(entries: readonly JournalEntry[], position: number): boolean {
  if (entries.length <= position) return false;
  for (let index = 0; index <= position; index += 1) {
    if (entries[index].position !== index) return false;
  }
  return true;
}

function withEntries(
  data: JournalData,
  entries: JournalEntry[],
  linkedSessions?: Record<string, LinkedSessionSummaryWire>,
): JournalData {
  const known = new Set(data.pages.flatMap((page) => page.data.map((entry) => entry.id)));
  const fresh = entries.filter((entry) => !known.has(entry.id));
  const hasLinked = linkedSessions !== undefined && Object.keys(linkedSessions).length > 0;
  if (fresh.length === 0 && !hasLinked) return data;
  const [first, ...rest] = data.pages;
  // Pages are newest first, so new entries go to the front of the first page.
  const data0 = fresh.length > 0 ? mergeJournalEntries(first.data, fresh).reverse() : first.data;
  const mergedLinked = hasLinked
    ? { ...(first.linked_sessions ?? {}), ...linkedSessions }
    : first.linked_sessions;
  return {
    ...data,
    pages: [
      { ...first, data: data0, ...(mergedLinked ? { linked_sessions: mergedLinked } : {}) },
      ...rest,
    ],
  };
}

/** Start over from the newest page, dropping older pages the user had loaded. */
function reloadNewestPage(queryClient: QueryClient, conversationId: string): Promise<void> {
  return queryClient.resetQueries({ queryKey: sessionJournalKey(conversationId) });
}

/** Add a live entry to the session's cached journal, once. */
export function applyJournalEntry(
  queryClient: QueryClient,
  conversationId: string,
  entry: JournalEntry,
): void {
  const key = sessionJournalKey(conversationId);
  const query = queryClient.getQueryCache().find({ queryKey: key, exact: true });
  const data = queryClient.getQueryData<JournalData>(key);
  const refs = referencedSessionIds(entry);
  if (query && refs.length > 0) {
    const knownSummaries = data ? mergeLinkedMaps(data.pages) : {};
    if (refs.some((id) => !Object.hasOwn(knownSummaries, id))) {
      const pendingIds = liveLinkedEntriesPendingHydration.get(query) ?? new Set<string>();
      pendingIds.add(entry.id);
      liveLinkedEntriesPendingHydration.set(query, pendingIds);
    }
  }
  if (query?.state.fetchStatus === "fetching") {
    const pending = liveEntriesDuringFetch.get(query) ?? new Map<string, JournalEntry>();
    pending.set(entry.id, entry);
    liveEntriesDuringFetch.set(query, pending);
  }
  if (!data || data.pages.length === 0) return;
  queryClient.setQueryData<JournalData>(key, withEntries(data, [entry]));
}

/** Fetch what the cached journal missed, e.g. while the stream was down. */
export async function catchUpSessionJournal(
  queryClient: QueryClient,
  conversationId: string,
): Promise<void> {
  const key = sessionJournalKey(conversationId);
  const after = newestEntry(queryClient.getQueryData<JournalData>(key));
  if (!after) {
    await reloadNewestPage(queryClient, conversationId);
    return;
  }
  const entries: JournalEntry[] = [];
  const mergedLinked: Record<string, LinkedSessionSummaryWire> = {};
  let cursor = after.id;
  /* oxlint-disable no-await-in-loop -- each page needs the previous page's last entry */
  for (let page = 0; page < CATCH_UP_MAX_PAGES; page += 1) {
    const next = await fetchJournalPage(conversationId, {
      order: "asc",
      after: cursor,
      limit: PAGE_SIZE,
    });
    entries.push(...next.data);
    if (next.linked_sessions) Object.assign(mergedLinked, next.linked_sessions);
    if (!next.has_more || !next.last_id) {
      const data = queryClient.getQueryData<JournalData>(key);
      if (data)
        queryClient.setQueryData<JournalData>(key, withEntries(data, entries, mergedLinked));
      return;
    }
    cursor = next.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  // Too far behind to merge: show the newest page again.
  await reloadNewestPage(queryClient, conversationId);
}

export interface SessionJournalView {
  /** Safe to reconcile wait anchors only after all dependent reads settle. */
  hydrated?: boolean;
  /** Position order, oldest first. */
  entries: JournalEntry[];
  /** Live/archived summaries hydrated by GET /journal for referenced session IDs. */
  linkedSessions?: Record<string, LinkedSessionSummaryWire>;
  isLoading: boolean;
  error: Error | null;
  hasOlder: boolean;
  loadingOlder: boolean;
  loadOlder: () => void;
  retry: () => void;
}

/**
 * The session's journal, newest page first, with older pages on demand.
 *
 * @param enabled - False on servers without journals, or while the tab is hidden.
 */
export function useSessionJournal(
  rawConversationId: string | undefined,
  enabled: boolean,
): SessionJournalView {
  const queryClient = useQueryClient();
  const conversationId =
    rawConversationId && !isTempConvId(rawConversationId) ? rawConversationId : undefined;
  const active = enabled && conversationId !== undefined;
  const query = useInfiniteQuery({
    queryKey: sessionJournalKey(conversationId),
    queryFn: ({ pageParam }) =>
      fetchJournalPage(conversationId!, {
        order: "desc",
        limit: PAGE_SIZE,
        ...(pageParam ? { after: pageParam } : {}),
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => (last.has_more && last.last_id ? last.last_id : undefined),
    enabled: active,
    // The session stream keeps it current; see the catch-up below.
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
    structuralSharing: (previous, incoming) => {
      const cached = queryClient.getQueryCache().find({
        queryKey: sessionJournalKey(conversationId),
        exact: true,
      });
      const pending = cached && liveEntriesDuringFetch.get(cached);
      return replaceEqualDeep(
        previous,
        pending ? withEntries(incoming as JournalData, [...pending.values()]) : incoming,
      );
    },
  });
  useEffect(() => {
    const cached = queryClient.getQueryCache().find({
      queryKey: sessionJournalKey(conversationId),
      exact: true,
    });
    if (cached?.state.status === "success" && cached.state.fetchStatus === "idle") {
      liveEntriesDuringFetch.delete(cached);
    }
  }, [queryClient, conversationId, query.isFetching, query.status]);

  const streamOpen = useSyncExternalStore(
    (notify) => subscribeSessionStreams(notify),
    () => (conversationId ? isSessionStreamOpen(conversationId) : false),
    () => false,
  );
  const { error: catchUpError, refetch: catchUp } = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "catch-up"],
    queryFn: async () => {
      await catchUpSessionJournal(queryClient, conversationId!);
      return true;
    },
    enabled: false,
  });
  useEffect(() => {
    if (!active) return;
    const synchronizeCached = () => {
      if (queryClient.getQueryData(sessionJournalKey(conversationId))) {
        void catchUp({ cancelRefetch: false });
      }
    };
    synchronizeCached();
    return subscribeSessionStreams((id) => {
      if (id === conversationId && isSessionStreamOpen(id)) synchronizeCached();
    });
  }, [active, conversationId, queryClient, catchUp]);
  useEffect(() => {
    if (!active || (streamOpen && !catchUpError) || query.status !== "success") return;
    const timer = window.setInterval(() => void catchUp(), JOURNAL_FALLBACK_REFETCH_MS);
    return () => window.clearInterval(timer);
  }, [active, streamOpen, catchUpError, catchUp, query.status]);

  // When older pages exist, the current plan and its steps' statuses may be
  // among them, so read those two kinds on their own. Shares the journal's key
  // prefix, so reloading the newest page resets it too.
  const olderExist = query.hasNextPage;
  const visiblePlanId = query.data?.pages
    .flatMap((page) => page.data)
    .find((entry) => entry.kind === "plan")?.id;
  const planAndStatuses = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "plan-and-statuses", visiblePlanId],
    queryFn: async () => {
      const plan = await fetchJournalPage(conversationId!, {
        kind: "plan",
        order: "desc",
        limit: "1",
      });
      // A busy step must not crowd another step's last status or dispatch links out.
      const steps = plan.data[0] ? planSteps(plan.data[0]) : [];
      const statuses = await Promise.all(
        steps.map(({ id }) =>
          fetchJournalPage(conversationId!, {
            kind: "status",
            step: id,
            order: "desc",
            limit: "1",
          }),
        ),
      );
      const manualRelinkPosByStep = new Map<string, number>();
      for (let index = 0; index < steps.length; index += 1) {
        const latestStatus = statuses[index]?.data[0];
        if (latestStatus && Array.isArray(latestStatus.content.linked_sessions)) {
          manualRelinkPosByStep.set(steps[index].id, latestStatus.position);
        }
      }
      const fetchDispatches = async (stepId?: string, stopPos = -1): Promise<JournalPage[]> => {
        const collected: JournalPage[] = [];
        let cursor: string | null = null;
        /* oxlint-disable no-await-in-loop -- cursor pagination requires each page's last_id */
        for (let pageIndex = 0; pageIndex < DISPATCH_MAX_PAGES; pageIndex += 1) {
          const page = await fetchJournalPage(conversationId!, {
            kind: "dispatch",
            ...(stepId ? { step: stepId } : {}),
            order: "desc",
            limit: PAGE_SIZE,
            ...(cursor ? { after: cursor } : {}),
          });
          collected.push(page);
          const oldest = page.data.at(-1);
          if (
            !page.has_more ||
            !page.last_id ||
            !oldest ||
            (stopPos >= 0 && oldest.position <= stopPos)
          ) {
            break;
          }
          cursor = page.last_id;
        }
        /* oxlint-enable no-await-in-loop */
        return collected;
      };
      const dispatchPages =
        steps.length > 0
          ? (
              await Promise.all(
                steps.map(({ id }) => fetchDispatches(id, manualRelinkPosByStep.get(id) ?? -1)),
              )
            ).flat()
          : await fetchDispatches();
      return [plan, ...statuses, ...dispatchPages];
    },
    enabled: active && olderExist,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
  });

  const pages = query.data?.pages;
  const extraPages = olderExist ? planAndStatuses.data : undefined;
  const journalEntries = useMemo(
    () =>
      mergeJournalEntries(
        ...(extraPages ?? []).map((page) => page.data),
        ...(pages ?? []).map((page) => page.data),
      ),
    [pages, extraPages],
  );
  const plan = currentPlan(journalEntries);
  const planId = plan?.id;
  // Run boundaries aren't in the live plan event and can predate the newest page.
  // Read the current one per plan unless the whole journal through it is loaded.
  const boundaryLoaded = useMemo(
    () => !olderExist && plan !== null && holdsJournalThrough(journalEntries, plan.position),
    [olderExist, journalEntries, plan],
  );
  const readBoundary = planId !== undefined && !boundaryLoaded;
  const runBoundary = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "run-boundary", planId],
    queryFn: async () => {
      const boundary = await fetchJournalPage(conversationId!, {
        kind: "plan_status",
        order: "desc",
        limit: "1",
      });
      const start = boundary.data[0];
      if (!start?.workflow_id) return boundary.data;
      // The run's original plan carries its saved identity across later replans.
      const origin = await fetchJournalPage(conversationId!, {
        kind: "plan",
        order: "asc",
        after: start.id,
        limit: "1",
      });
      return mergeJournalEntries(boundary.data, origin.data);
    },
    enabled: active && readBoundary,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
  });
  const entries = useMemo(
    () => mergeJournalEntries(journalEntries, runBoundary.data ?? []),
    [journalEntries, runBoundary.data],
  );
  const linkedSessions = useMemo(() => {
    const merged: Record<string, LinkedSessionSummaryWire> = {};
    const ordered = [...(extraPages ?? []), ...(pages ? [...pages].reverse() : [])];
    for (const page of ordered) {
      if (page.linked_sessions) Object.assign(merged, page.linked_sessions);
    }
    return merged;
  }, [pages, extraPages]);

  const cachedJournalQuery = queryClient.getQueryCache().find({
    queryKey: sessionJournalKey(conversationId),
    exact: true,
  });
  const pendingHydrationCount = cachedJournalQuery
    ? (liveLinkedEntriesPendingHydration.get(cachedJournalQuery)?.size ?? 0)
    : 0;
  useEffect(() => {
    if (!active || !conversationId || query.status !== "success" || pendingHydrationCount === 0) {
      return;
    }
    void drainLiveLinkedHydration(queryClient, conversationId);
  }, [active, conversationId, query.status, queryClient, pendingHydrationCount]);
  const error =
    query.error ??
    (olderExist ? planAndStatuses.error : null) ??
    (readBoundary ? runBoundary.error : null);
  return {
    entries: error ? [] : entries,
    linkedSessions: error ? {} : linkedSessions,
    hydrated:
      active &&
      query.isSuccess &&
      !query.isFetching &&
      (!olderExist || planAndStatuses.isSuccess) &&
      (!readBoundary || runBoundary.isSuccess),
    isLoading:
      active &&
      (query.isPending ||
        (olderExist && planAndStatuses.isPending) ||
        (readBoundary && runBoundary.isPending)),
    error: error ?? catchUpError,
    hasOlder: query.hasNextPage,
    loadingOlder: query.isFetchingNextPage,
    loadOlder: () => void query.fetchNextPage(),
    retry: () => {
      if (!active) return;
      if (catchUpError && !error) void catchUp();
      else void reloadNewestPage(queryClient, conversationId);
    },
  };
}

/**
 * Periodically refresh journal linked-session summaries when active external
 * (non-child, unarchived) linked sessions are referenced on open steps.
 */
export function useExternalLinkedSummaryPolling(
  rawConversationId: string | undefined,
  enabled: boolean,
  entries: readonly JournalEntry[],
  linkedSessions: Record<string, LinkedSessionSummaryWire> | undefined,
  olderExist: boolean,
  liveChildIds?: ReadonlySet<string>,
): void {
  const queryClient = useContext(QueryClientContext);
  const conversationId =
    rawConversationId && !isTempConvId(rawConversationId) ? rawConversationId : undefined;
  const active = enabled && conversationId !== undefined && queryClient != null;
  const plan = useMemo(() => currentPlan(entries), [entries]);

  const externalLinks = useMemo(() => {
    const ids = new Set<string>();
    const steps = new Set<string>();
    if (!active) return { ids, steps };
    const runEntries = currentRunEntries(entries);
    const stepLinks = resolveStepLinks(runEntries);
    if (stepLinks.size === 0) return { ids, steps };
    const activeStepIds = plan ? new Set(planSteps(plan).map((step) => step.id)) : null;
    const latestStepStatus = new Map<string, string>();
    for (const entry of runEntries) {
      if (entry.kind === "status" && entry.step) {
        const st = statusOf(entry);
        if (st) latestStepStatus.set(entry.step, st);
      }
    }
    for (const [stepId, linkIds] of stepLinks) {
      if (activeStepIds && !activeStepIds.has(stepId)) continue;
      const st = latestStepStatus.get(stepId);
      if (st === "done" || st === "failed") continue;
      for (const sid of linkIds) {
        if (sid.startsWith("redacted:")) continue;
        if (liveChildIds?.has(sid)) continue;
        if (linkedSessions?.[sid]?.archived === true) continue;
        ids.add(sid);
        steps.add(stepId);
      }
    }
    return { ids, steps };
  }, [active, entries, plan, linkedSessions, liveChildIds]);

  const observerRef = useRef<ExternalPollObserver>({
    externalIds: new Set(),
    externalSteps: new Set(),
    olderExist: false,
  });
  useEffect(() => {
    observerRef.current.externalIds = externalLinks.ids;
    observerRef.current.externalSteps = externalLinks.steps;
    observerRef.current.olderExist = olderExist;
  }, [externalLinks, olderExist]);

  const hasActiveExternalLinks = externalLinks.ids.size > 0;
  useEffect(() => {
    if (!active || !hasActiveExternalLinks || !queryClient || !conversationId) return;
    const observer = observerRef.current;
    observer.externalIds = externalLinks.ids;
    observer.externalSteps = externalLinks.steps;
    observer.olderExist = olderExist;

    let byConv = externalPollSlots.get(queryClient);
    if (!byConv) {
      byConv = new Map();
      externalPollSlots.set(queryClient, byConv);
    }
    let slot = byConv.get(conversationId);
    if (!slot) {
      slot = { observers: new Set(), timer: null, inFlight: false };
      byConv.set(conversationId, slot);
    }
    slot.observers.add(observer);
    if (slot.timer === null) {
      slot.timer = window.setInterval(() => {
        const activeSlot = slot!;
        if (
          activeSlot.inFlight ||
          (typeof document !== "undefined" && document.visibilityState === "hidden")
        ) {
          return;
        }
        const unionIds = new Set<string>();
        const unionSteps = new Set<string>();
        let anyOlder = false;
        for (const item of activeSlot.observers) {
          for (const id of item.externalIds) unionIds.add(id);
          for (const step of item.externalSteps) unionSteps.add(step);
          if (item.olderExist) anyOlder = true;
        }
        if (unionIds.size === 0) return;

        activeSlot.inFlight = true;
        void (async () => {
          try {
            const page = await fetchJournalPage(conversationId, {
              order: "desc",
              limit: PAGE_SIZE,
            });
            const mergedLinked: Record<string, LinkedSessionSummaryWire> = {
              ...(page.linked_sessions ?? {}),
            };
            if (anyOlder && [...unionIds].some((id) => !Object.hasOwn(mergedLinked, id))) {
              const dispatchPages = await Promise.all(
                [...unionSteps].map((step) =>
                  fetchJournalPage(conversationId, {
                    kind: "dispatch",
                    step,
                    order: "desc",
                    limit: PAGE_SIZE,
                  }),
                ),
              );
              for (const extra of dispatchPages) {
                if (extra.linked_sessions) Object.assign(mergedLinked, extra.linked_sessions);
              }
              if ([...unionIds].some((id) => !Object.hasOwn(mergedLinked, id))) {
                const statusPages = await Promise.all(
                  [...unionSteps].map((step) =>
                    fetchJournalPage(conversationId, {
                      kind: "status",
                      step,
                      order: "desc",
                      limit: "1",
                    }),
                  ),
                );
                for (const extra of statusPages) {
                  if (extra.linked_sessions) Object.assign(mergedLinked, extra.linked_sessions);
                }
              }
            }
            if (Object.keys(mergedLinked).length > 0) {
              const key = sessionJournalKey(conversationId);
              queryClient.setQueryData<JournalData>(key, (prev) =>
                prev ? withEntries(prev, [], mergedLinked) : prev,
              );
            }
          } catch {
            // Best-effort linked peer summary refresh; next tick retries.
          } finally {
            activeSlot.inFlight = false;
          }
        })();
      }, LINKED_SUMMARY_POLL_MS);
    }
    return () => {
      slot.observers.delete(observer);
      if (slot.observers.size === 0) {
        if (slot.timer !== null) {
          window.clearInterval(slot.timer);
          slot.timer = null;
        }
        byConv.delete(conversationId);
      }
    };
    // observerRef syncs externalLinks/olderExist without resetting the shared interval timer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, hasActiveExternalLinks, conversationId, queryClient]);
}

/**
 * Where an entry outside the loaded pages sits in a session's journal.
 *
 * @param conversationId - The session, or undefined to skip the lookup.
 * @param entryId - e.g. the proposal a workflow's description was saved from.
 * @returns The query: the entry's position, or null when the journal doesn't hold it.
 */
export function useJournalEntryPosition(
  conversationId: string | undefined,
  entryId: string | undefined,
) {
  return useQuery({
    queryKey: ["session-journal-position", conversationId, entryId],
    queryFn: ({ signal }) =>
      conversationId && entryId
        ? fetchJournalEntryPosition(conversationId, entryId, signal)
        : Promise.resolve(null),
    enabled: !!conversationId && !!entryId,
    // An entry never moves.
    staleTime: Infinity,
  });
}
