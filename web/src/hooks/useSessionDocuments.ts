import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSession } from "@/hooks/useSession";
import { useSessionDescendants, type SessionDescendant } from "@/hooks/useSessionDescendants";
import {
  isFunctionCallItem,
  isFunctionCallOutputItem,
  type ConversationItem,
  type FunctionCallOutputItem,
} from "@/lib/conversationItems";
import { panelOpenItemPath, panelOpenPath } from "@/lib/panelOpenItem";
import { fetchSessionItemsPage } from "@/lib/sessionsApi";
import { statusText } from "@/lib/statusFormat";
import { isTempConvId } from "@/lib/tempConversationId";
import { FILE_EDIT_TOOL_NAMES } from "@/lib/toolEditDiff";
import { editApplied } from "@/lib/toolResultSummary";
import { stripOmnigentPrefix } from "@/lib/toolTitle";
import { editErrorMessage, isRecord, parseToolOutput } from "@/lib/toolValue";

export interface SessionDocument {
  sessionId: string;
  title: string;
  path: string;
  itemId: string;
  createdAt: number;
  source: "open" | "write";
}

type DocumentEvent = Omit<SessionDocument, "title">;

const PAGE_SIZE = 64;
const SESSIONS_PER_LOAD = 4;
const EMPTY_ROWS: SessionDescendant[] = [];
const FILE_EDIT_TOOLS = new Set(FILE_EDIT_TOOL_NAMES);
const FAILED_TOOL_STATUSES = [
  "failed",
  "incomplete",
  "error",
  "cancelled",
  "canceled",
  "denied",
  "rejected",
];
const DOCUMENT_EXTENSION =
  /\.(?:html?|xhtml|md|markdown|rst|adoc|pdf|text|txt|rtf|docx?|odt|pptx?|odp|avif|bmp|gif|heic|heif|ico|jpe?g|png|svg|tiff?|webp|csv|db|jsonl?|ndjson|parquet|sqlite3?|tsv|xlsx?|ods|xml|ya?ml)$/i;
const GENERATED_DIRECTORY =
  /(?:^|\/)(?:\.git|\.cache|\.next|node_modules|vendor|dist|build|target)\//;

interface ToolOutcome {
  failed: boolean;
  createdAt?: number;
  applied?: Set<string>;
  patchSummary?: Set<string>;
}

interface SessionPages {
  olderThan?: string;
  outcomes: Map<string, ToolOutcome>;
  headIds?: Set<string>;
}

interface History {
  rootId: string;
  generation: number;
  controller: AbortController;
  // Insertion order also tracks which histories were paged least recently.
  sessions: Map<string, SessionPages>;
  events: DocumentEvent[];
  started: boolean;
  fetching: boolean;
  refreshPending: boolean;
  headsToRefresh: Set<string>;
  failed: Set<string>;
}

function eventTime(item: ConversationItem): number | undefined {
  const time = item.created_at;
  return typeof time === "number" && Number.isFinite(time) && time >= 0 ? time : undefined;
}

function outputOutcome(item: FunctionCallOutputItem): ToolOutcome | undefined {
  const pending = "is_async" in item && item.is_async === true;
  const status = "tool_status" in item ? item.tool_status : undefined;
  if (
    pending ||
    status === "running" ||
    status === "in_progress" ||
    item.status === "in_progress"
  ) {
    return undefined;
  }
  if (
    FAILED_TOOL_STATUSES.includes(item.status) ||
    (typeof status === "string" && FAILED_TOOL_STATUSES.includes(status)) ||
    ("is_error" in item && item.is_error === true)
  ) {
    return { failed: true };
  }
  if (typeof item.output !== "string") return undefined;
  const parsed = parseToolOutput(item.output);
  const value = parsed.kind === "json" && isRecord(parsed.value) ? parsed.value : null;
  if (
    value?.is_error === true ||
    value?.success === false ||
    value?.ok === false ||
    (typeof value?.status === "string" && FAILED_TOOL_STATUSES.includes(value.status)) ||
    editErrorMessage(item.output) !== null
  ) {
    return { failed: true };
  }
  // Keep only the evidence required to match the call on a possibly older page.
  // Write/Edit/MultiEdit and Pi's write/edit share editApplied's default branch.
  const applied = new Set(
    ["Edit", "sys_os_edit", "sys_os_write", "apply_patch"].filter((tool) =>
      editApplied(tool, item.output),
    ),
  );
  const summary = parsed.text.replace(/\n$/, "").split("\n");
  const patchSummary =
    summary.length > 0 && summary.every((line) => /^(?:add|update|delete) .+/.test(line))
      ? new Set(summary)
      : undefined;
  return { failed: false, createdAt: eventTime(item), applied, patchSummary };
}

function argumentsRecord(value: unknown): Record<string, unknown> | null {
  if (typeof value !== "string") return null;
  try {
    const args: unknown = JSON.parse(value);
    return isRecord(args) ? args : null;
  } catch {
    return null;
  }
}

function writtenPaths(
  tool: string,
  args: Record<string, unknown>,
  outcome: ToolOutcome | undefined,
): string[] {
  if (!outcome || outcome.failed) return [];
  if (tool === "apply_patch") {
    if (!Array.isArray(args.changes)) return [];
    return args.changes.flatMap((change) => {
      if (!isRecord(change) || typeof change.path !== "string") return [];
      const kind = isRecord(change.kind) ? change.kind.type : change.kind;
      if (kind !== "add" && kind !== "update") return [];
      if (!outcome.applied?.has(tool) && !outcome.patchSummary?.has(`${kind} ${change.path}`)) {
        return [];
      }
      const moved = isRecord(change.kind) ? (change.kind.move_path ?? change.kind.movePath) : null;
      return [typeof moved === "string" && moved ? moved : change.path];
    });
  }
  const evidence = tool === "sys_os_write" || tool === "sys_os_edit" ? tool : "Edit";
  if (!outcome.applied?.has(evidence)) return [];
  const path = args.file_path ?? args.path ?? args.filePath;
  return typeof path === "string" ? [path] : [];
}

function readPage(
  sessionId: string,
  items: ConversationItem[],
  outcomes: Map<string, ToolOutcome>,
): DocumentEvent[] {
  const events: DocumentEvent[] = [];
  // Pages arrive newest first, with the items in each page oldest first. This
  // walk sees a result before its call even if a page boundary separates them.
  for (let index = items.length - 1; index >= 0; index--) {
    const item = items[index];
    if (isFunctionCallOutputItem(item)) {
      if (typeof item.call_id === "string" && item.call_id && !outcomes.has(item.call_id)) {
        const outcome = outputOutcome(item);
        if (outcome) outcomes.set(item.call_id, outcome);
      }
      continue;
    }

    const createdAt = eventTime(item);
    if (!item.id || createdAt === undefined) continue;
    const openPath = panelOpenItemPath(item);
    if (openPath !== null) {
      events.push({ sessionId, path: openPath, itemId: item.id, createdAt, source: "open" });
      continue;
    }
    if (!isFunctionCallItem(item) || typeof item.call_id !== "string" || !item.call_id) continue;
    const outcome = outcomes.get(item.call_id);
    outcomes.delete(item.call_id);
    if (typeof item.name !== "string" || FAILED_TOOL_STATUSES.includes(item.status)) {
      continue;
    }
    const tool = stripOmnigentPrefix(item.name);
    if (tool !== "open_in_panel" && !FILE_EDIT_TOOLS.has(tool)) continue;
    const args = argumentsRecord(item.arguments);
    if (!args) continue;
    if (tool === "open_in_panel") {
      const path = panelOpenPath(args.path, args.base);
      if (path !== null && !outcome?.failed) {
        events.push({ sessionId, path, itemId: item.id, createdAt, source: "open" });
      }
      continue;
    }
    for (const rawPath of writtenPaths(tool, args, outcome)) {
      const path = panelOpenPath(rawPath.replace(/^(?:\.\/)+/, ""));
      if (path && DOCUMENT_EXTENSION.test(path) && !GENERATED_DIRECTORY.test(path)) {
        events.push({
          sessionId,
          path,
          itemId: item.id,
          createdAt: outcome?.createdAt ?? createdAt,
          source: "write",
        });
      }
    }
  }
  return events;
}

function nextSessions(history: History, sessionIds: string[]): string[] {
  const current = new Set(sessionIds);
  const pending = [...history.headsToRefresh].filter((id) => current.has(id));
  const unread = [...pending, ...sessionIds.filter((id) => !history.sessions.has(id))];
  if (unread.length >= SESSIONS_PER_LOAD) return unread.slice(0, SESSIONS_PER_LOAD);
  for (const [id, page] of history.sessions) {
    if (page.olderThan && current.has(id) && !history.headsToRefresh.has(id)) unread.push(id);
    if (unread.length === SESSIONS_PER_LOAD) break;
  }
  return unread;
}

export function useSessionDocuments(conversationId: string | undefined) {
  const rootId = conversationId && !isTempConvId(conversationId) ? conversationId : null;
  const { session } = useSession(rootId);
  const descendants = useSessionDescendants(rootId, { origin: "open" });
  const { refetch: refetchDescendants } = descendants;
  const rows = descendants.data?.rows ?? EMPTY_ROWS;
  const titles = useMemo(() => {
    const result = new Map<string, string>();
    if (rootId) {
      const untitled = statusText("Untitled session", "未命名会话");
      result.set(rootId, session?.title?.trim() || untitled);
      for (const { info } of rows) {
        if (info.id !== rootId) result.set(info.id, info.title?.trim() || untitled);
      }
    }
    return result;
  }, [rootId, rows, session?.title]);
  const sessionIds = useMemo(() => [...titles.keys()], [titles]);

  const [generation, setGeneration] = useState(0);
  const historyRef = useRef<History | null>(null);
  const [snapshot, setSnapshot] = useState<History | null>(null);
  const publish = useCallback((history: History) => {
    setSnapshot({
      ...history,
      sessions: new Map(history.sessions),
      headsToRefresh: new Set(history.headsToRefresh),
      failed: new Set(history.failed),
    });
  }, []);

  useEffect(() => {
    if (!rootId) return;
    const history: History = {
      rootId,
      generation,
      controller: new AbortController(),
      sessions: new Map(),
      events: [],
      started: false,
      fetching: false,
      refreshPending: false,
      headsToRefresh: new Set(),
      failed: new Set(),
    };
    historyRef.current = history;
    return () => {
      history.controller.abort();
      historyRef.current = null;
    };
  }, [generation, rootId]);

  const runBatch = useCallback(
    function fetchBatch(latest: boolean) {
      const history = historyRef.current;
      if (!history || history.rootId !== rootId || history.controller.signal.aborted) return;
      if (latest && !history.started) return;
      if (history.fetching) {
        if (latest) history.refreshPending = true;
        return;
      }
      const { headsToRefresh } = history;
      if (latest) {
        const current = new Set(sessionIds);
        for (const id of headsToRefresh) {
          if (!current.has(id)) headsToRefresh.delete(id);
        }
        for (const id of sessionIds) {
          if (id !== history.rootId && history.sessions.has(id)) headsToRefresh.add(id);
        }
      }
      const ids = latest
        ? [history.rootId, ...[...headsToRefresh].slice(0, SESSIONS_PER_LOAD - 1)]
        : nextSessions(history, sessionIds);
      if (!ids.length) return;
      const requests = ids.map((id) => ({ id, recheck: headsToRefresh.delete(id) || latest }));
      history.started = true;
      history.fetching = true;
      publish(history);
      const { signal } = history.controller;
      void Promise.all(
        requests.map(async ({ id, recheck }) => {
          const previous = history.sessions.get(id);
          const cursor = recheck ? undefined : previous?.olderThan;
          try {
            const page = await fetchSessionItemsPage(id, {
              olderThan: cursor,
              limit: PAGE_SIZE,
              signal,
            });
            if (signal.aborted) return;
            const itemIds = new Set(page.items.map((item) => item.id));
            const outcomes = (!recheck && previous?.outcomes) || new Map<string, ToolOutcome>();
            const events = readPage(id, page.items, outcomes);
            const oldest = page.items[0]?.id;
            let olderThan = page.hasMore && oldest !== cursor ? oldest : undefined;
            const needsEarlierCall =
              recheck &&
              [...outcomes].some(
                ([callId, outcome]) =>
                  !previous?.outcomes.has(callId) &&
                  (Boolean(outcome.applied?.size) || Boolean(outcome.patchSummary?.size)),
              );
            if (
              recheck &&
              page.hasMore &&
              !needsEarlierCall &&
              previous?.headIds &&
              page.items.some((item) => previous.headIds?.has(item.id))
            ) {
              // The new head joins the existing scan. Keep its older cursor and evidence.
              olderThan = previous.olderThan;
              for (const [callId, outcome] of previous.outcomes) {
                if (!outcomes.has(callId)) outcomes.set(callId, outcome);
              }
            }
            if (!olderThan) outcomes.clear();
            if (recheck) {
              history.events = [
                ...events,
                ...history.events.filter(
                  (event) => event.sessionId !== id || (page.hasMore && !itemIds.has(event.itemId)),
                ),
              ];
            } else {
              // A disjoint head refresh may have moved the cursor back into already-read items.
              const newKeys = new Set(events.map((event) => `${event.itemId}\0${event.path}`));
              history.events = [
                ...history.events.filter(
                  (event) =>
                    event.sessionId !== id || !newKeys.has(`${event.itemId}\0${event.path}`),
                ),
                ...events,
              ];
              history.sessions.delete(id);
            }
            history.sessions.set(id, {
              olderThan,
              outcomes,
              headIds: recheck || !previous ? itemIds : previous.headIds,
            });
            history.failed.delete(id);
          } catch (error) {
            if (signal.aborted) return;
            history.failed.add(id);
            if (
              isRecord(error) &&
              (error.status === 401 || error.status === 403 || error.status === 404)
            ) {
              history.events = history.events.filter((event) => event.sessionId !== id);
              history.sessions.set(id, { outcomes: new Map() });
            } else if (!recheck || !previous) {
              history.sessions.set(id, { outcomes: new Map() });
            }
          }
        }),
      ).then(() => {
        if (signal.aborted) return;
        history.fetching = false;
        if (history.refreshPending) {
          history.refreshPending = false;
          fetchBatch(true);
        } else {
          publish(history);
        }
      });
    },
    [publish, rootId, sessionIds],
  );
  const loadMore = useCallback(() => runBatch(false), [runBatch]);
  const refreshLatest = useCallback(() => runBatch(true), [runBatch]);

  useEffect(() => {
    if (!historyRef.current?.started && !descendants.isPending) loadMore();
  }, [descendants.isPending, generation, loadMore]);

  const refresh = useCallback(() => {
    if (!rootId) return;
    historyRef.current?.controller.abort();
    void refetchDescendants();
    setGeneration((previous) => previous + 1);
  }, [refetchDescendants, rootId]);

  const current =
    snapshot?.rootId === rootId && snapshot.generation === generation ? snapshot : null;
  const documents = useMemo(
    () =>
      (current?.events ?? []).flatMap((event) => {
        const title = titles.get(event.sessionId);
        return title === undefined ? [] : [{ ...event, title }];
      }),
    [current?.events, titles],
  );
  return {
    documents,
    isLoading: rootId !== null && (!current || (current.fetching && current.sessions.size === 0)),
    isError: rootId !== null && ((current?.failed.size ?? 0) > 0 || descendants.isError),
    isTruncated: descendants.data?.truncated ?? false,
    hasMore: current !== null && nextSessions(current, sessionIds).length > 0,
    isFetching: current?.fetching ?? false,
    loadMore,
    refresh,
    refreshLatest,
  };
}
