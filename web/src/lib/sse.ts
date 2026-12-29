import { parseApprovalCommandReview } from "./approvalCommand";
import { parseNativePermissionDelivery } from "./nativePermissionDelivery";
import { parsePermissionReviewRecord } from "./permissionReview";
import { mcpAppFromItem } from "./mcpAppResource";
import { summaryFromItem } from "@/discussion/api";
import { parseTerminalAccess } from "./terminalAccess";
// Mirrors sdks/python-client/omnigent_client/_sse.py.
//
// Parses raw `text/event-stream` bytes into typed `StreamEvent`
// values. Output of this module is the input to `BlockStream.reduce()`.
//
// Hand-ported. When _sse.py changes (new event types, new shapes),
// update this file. There is no parity test here; bugs surface as the
// reducer never seeing certain events, which the reducer's tests can't
// catch — please add an SSE-parser test when you touch this.

import { assistantMessagePhase, terminalCommandSubmission } from "./conversationItems";
import type { MessageContentBlock } from "./blocks";
import type { JournalEntry } from "./sessionJournal";
import { readSubagentActivity } from "./subagentActivity";
import { codexPermissionObservationFromEvent } from "./codexApprovalMode";
import { readTaskActivity } from "./taskActivity";
import type {
  ArtifactOpenRequestEvent,
  BrowserActionRequestEvent,
  ClientTaskCancel,
  CompactionCompleted,
  CompactionFailed,
  CompactionInProgress,
  ElicitationRequest,
  ElicitationResolved,
  ErrorEvent,
  McpAppEvent,
  MessageDone,
  ReasoningDone,
  NativeToolCall,
  OutputFileDone,
  PermissionReviewEvent,
  PolicyDenied,
  ReasoningDelta,
  ReasoningStarted,
  ReasoningSummaryDelta,
  ResponseCancelled,
  ResponseCompleted,
  ResponseCreated,
  ResponseFailed,
  ResponseIncomplete,
  ResponseInProgress,
  ResponseQueued,
  RetryEvent,
  SessionBtwSidechatEvent,
  SessionChangedFilesInvalidatedEvent,
  SessionChildSessionUpdatedEvent,
  SessionStandingApprovalEvent,
  SessionJournalAppendedEvent,
  SessionModelOptionsEvent,
  SessionCreatedEvent,
  SessionInputConsumedEvent,
  SessionInputEditedEvent,
  SessionInterruptedEvent,
  SessionPresenceEvent,
  SessionResource,
  SessionResourceCreatedEvent,
  SessionResourceDeletedEvent,
  SessionSupersededEvent,
  SessionViewer,
  SessionTerminalActivityEvent,
  SessionStatusEvent,
  SessionModelEvent,
  SessionLaunchedModelEvent,
  SessionTitleEvent,
  SessionCollaborationModeEvent,
  SessionPermissionModeEvent,
  SessionBackgroundTasksEvent,
  SessionCodexApprovalModeEvent,
  SessionSpeedTierEvent,
  SessionReasoningEffortEvent,
  SessionAgentChangedEvent,
  SessionTodosEvent,
  SessionSandboxStatusEvent,
  McpServerStartup,
  SessionMcpStartupEvent,
  SessionTerminalPendingEvent,
  SessionUsageEvent,
  SlashCommand,
  RoutingDecision,
  TerminalCommandEvent,
  StreamEvent,
  TextDelta,
  ToolCall,
  ToolOutputDelta,
  ToolResult,
} from "./events";
import { NATIVE_TOOL_TYPES } from "./events";
import { fileEditRequestFromWire } from "./toolEditDiff";
import { routingExtrasFromWire } from "./routingDecision";
import { providerUsageLimitsFromWire } from "./providerUsageLimits";
import type {
  AgyPermission,
  ApprovalAdvice,
  ApprovalClassStamp,
  ApprovalExpiryStamp,
  ApprovalTriage,
  BackgroundTaskInfo,
  CodexPersistMode,
  ElicitationSource,
  ErrorInfo,
  ModelUsage,
  RememberScope,
  Response,
} from "./types";

/**
 * Out-param for `parseSseStream`: `sawDone` is set when the server's `[DONE]`
 * sentinel is consumed (a deliberate close), distinguishing it from a
 * transport drop (stream ended/errored without `[DONE]`) that callers reconnect on.
 */
export interface SseStreamResult {
  sawDone: boolean;
}

// The server heartbeats the session live-tail every 15 s of queue idleness
// (`_SESSION_STREAM_HEARTBEAT_INTERVAL_S`), so a healthy connection is never
// byte-silent for long. `fetch` has no read timeout: on a half-open socket
// (laptop sleep, network path change, a proxy reaping the connection without
// a close) `reader.read()` blocks forever and the transcript silently
// freezes. Three missed heartbeats in a row trip the guard; one late
// heartbeat doesn't.
export const SSE_STALL_TIMEOUT_MS = 45_000;

/**
 * Wrap an SSE byte stream with a silence watchdog.
 *
 * Chunks pass through unchanged; a stall timer is armed while a read is
 * pending on the wire. If no bytes arrive within `stallMs` the upstream
 * reader is cancelled, which ends the wrapped stream cleanly — consumers
 * see the same shape as a transport drop without `[DONE]`, so the chat
 * pump's reconnect loop answers with its usual re-subscribe + snapshot
 * reconcile.
 *
 * @param source The fetch response body to guard.
 * @param opts.stallMs Silence window before the stream is declared dead;
 *   defaults to {@link SSE_STALL_TIMEOUT_MS}.
 * @param opts.onActivity Called on every received chunk — a liveness stamp
 *   for callers that want to judge staleness on external signals (tab
 *   visibility, network regained) without waiting out the full window.
 * @param opts.onStall Called once when the guard trips.
 * @returns The guarded stream to consume in place of `source`.
 */
export function withStallGuard(
  source: ReadableStream<Uint8Array>,
  opts: { stallMs?: number; onActivity?: () => void; onStall?: () => void } = {},
): ReadableStream<Uint8Array> {
  const stallMs = opts.stallMs ?? SSE_STALL_TIMEOUT_MS;
  const reader = source.getReader();
  let timer: ReturnType<typeof setTimeout> | null = null;
  const clearTimer = (): void => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };
  return new ReadableStream<Uint8Array>({
    async pull(controller) {
      // Cancelling the reader resolves the pending read as `done`, which
      // closes the wrapped stream through the normal path below.
      timer = setTimeout(() => {
        timer = null;
        opts.onStall?.();
        reader.cancel().catch(() => {});
      }, stallMs);
      let result: ReadableStreamReadResult<Uint8Array>;
      try {
        result = await reader.read();
      } catch (err) {
        clearTimer();
        reader.releaseLock();
        controller.error(err);
        return;
      }
      clearTimer();
      if (result.done) {
        // Release the source on every terminal path: a consumer that
        // re-reads the same body (a rebind against a mocked response)
        // must find it unlocked, exactly as it did before the guard
        // sat between it and the raw stream.
        reader.releaseLock();
        controller.close();
        return;
      }
      opts.onActivity?.();
      controller.enqueue(result.value);
    },
    async cancel(reason) {
      clearTimer();
      await reader.cancel(reason);
      reader.releaseLock();
    },
  });
}

/**
 * Parse an SSE byte stream into typed events.
 *
 * The byte stream is the body of `fetch("/v1/sessions/{id}/stream")`
 * (the session live-tail) — exposed in the browser as
 * `response.body` (a `ReadableStream<Uint8Array>`). The parser is
 * agnostic to the upstream endpoint; events carry both the
 * `response.*` (task-scoped) and `session.*` (session-scoped)
 * vocabularies.
 *
 * Drains the stream with `getReader()` rather than `for await…of`.
 * The async-iterator protocol on `ReadableStream` only landed in
 * Safari 17.4 (March 2024) and iOS Safari < 17.4 throws on the
 * iteration — the chatStore's catch then quietly marks the response
 * failed and the user sees a blank reply. `getReader()` has been in
 * every modern browser (including iOS Safari ≥ 14.5) for years, so
 * we use it directly and emulate the iterator's early-cancel
 * behavior in a `finally` block.
 *
 * @param byteStream The fetch response body to drain.
 * @param result Optional out-param; `sawDone` is set to `true` when
 *   the `[DONE]` sentinel is consumed. Callers distinguish a clean
 *   server close (`sawDone`) from a transport drop (stream ended /
 *   threw without `[DONE]`) to decide whether to reconnect.
 */
export async function* parseSseStream(
  byteStream: ReadableStream<Uint8Array>,
  result?: SseStreamResult,
): AsyncIterable<StreamEvent> {
  const decoder = new TextDecoder("utf-8");
  let buf = "";
  let currentEvent: string | null = null;
  const reader = byteStream.getReader();

  try {
    while (true) {
      // Sequential by design: each read waits for the next chunk
      // off the wire; chunks arrive serially. Promise.all does not
      // apply.
      // eslint-disable-next-line no-await-in-loop
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      while (buf.includes("\n")) {
        const idx = buf.indexOf("\n");
        let line = buf.slice(0, idx);
        buf = buf.slice(idx + 1);
        if (line.endsWith("\r")) line = line.slice(0, -1);

        if (line.startsWith("event: ")) {
          currentEvent = line.slice(7);
        } else if (line.startsWith("data: ")) {
          const dataStr = line.slice(6);
          if (dataStr.trim() === "[DONE]") {
            // The server's terminal sentinel is a bare `data: [DONE]` with
            // no preceding `event:` line (see `_stream_live_events`), so it
            // must be detected regardless of `currentEvent` — otherwise a
            // clean server close is indistinguishable from a transport drop.
            if (result) result.sawDone = true;
            return;
          }
          // A `data:` line is only a parseable event when an `event:` line
          // preceded it; a lone data line (other than [DONE]) is ignored.
          if (currentEvent !== null) {
            let data: Record<string, unknown>;
            try {
              data = JSON.parse(dataStr) as Record<string, unknown>;
            } catch {
              currentEvent = null;
              continue;
            }
            const event = parseEvent(currentEvent, data);
            if (event !== null) yield event;
            currentEvent = null;
          }
        } else if (line === "") {
          currentEvent = null;
        }
      }
    }
  } finally {
    // Emulate the async-iterator protocol's auto-cancel on early
    // termination: when a consumer breaks out (e.g. user hit Stop,
    // session switched), close the underlying connection rather
    // than leaving the fetch in flight until GC. cancel() also
    // releases the reader lock per spec, so no separate
    // releaseLock() call is needed.
    reader.cancel().catch(() => {});
  }
}

/**
 * Parse `{event, data}` JSONL lines into typed events. Convenience
 * for tests and offline replay — the wire-format streaming case uses
 * `parseSseStream` instead.
 */
export function* parseEventLines(lines: Iterable<string>): Iterable<StreamEvent> {
  for (const raw of lines) {
    const trimmed = raw.trim();
    if (!trimmed) continue;
    let parsed: { event?: string; data?: Record<string, unknown> };
    try {
      parsed = JSON.parse(trimmed) as typeof parsed;
    } catch {
      continue;
    }
    if (!parsed.event || !parsed.data) continue;
    const event = parseEvent(parsed.event, parsed.data);
    if (event !== null) yield event;
  }
}

function parseApprovalTriage(raw: unknown): ApprovalTriage | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const value = raw as Record<string, unknown>;
  if (
    typeof value.offer_id !== "string" ||
    !value.offer_id ||
    typeof value.root_session_id !== "string" ||
    !value.root_session_id ||
    (value.mode !== "answer" && value.mode !== "note_only") ||
    (value.state !== "offered" && value.state !== "passed" && value.state !== "unanswered")
  )
    return undefined;
  return {
    offerId: value.offer_id,
    rootSessionId: value.root_session_id,
    mode: value.mode,
    state: value.state,
    ...(typeof value.delegation_reason === "string"
      ? { delegationReason: value.delegation_reason }
      : {}),
    ...(typeof value.note === "string" ? { note: value.note } : {}),
    ...(value.recommend === "approve" || value.recommend === "decline"
      ? { recommend: value.recommend }
      : {}),
  };
}

export function parseApprovalClassStamp(raw: unknown): ApprovalClassStamp | undefined {
  const isCode = (v: unknown): v is ApprovalClassStamp["code"] =>
    v === "C1" || v === "C2" || v === "C3" || v === "C4" || v === "C5";
  if (isCode(raw)) return { code: raw };
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const value = raw as Record<string, unknown>;
  if (!isCode(value.code)) return undefined;
  return {
    code: value.code,
    ...(typeof value.key === "string" && value.key ? { key: value.key } : {}),
    ...(typeof value.hard_locked_no_auto === "boolean"
      ? { hardLockedNoAuto: value.hard_locked_no_auto }
      : {}),
    ...(typeof value.hard_locked_no_timeout_approve === "boolean"
      ? { hardLockedNoTimeoutApprove: value.hard_locked_no_timeout_approve }
      : {}),
  };
}

export function isBlindApprovalParams(params: Record<string, unknown> | undefined): boolean {
  if (!params) return false;
  if (params.approval_blind === true) return true;
  const advice = params.approval_advice;
  return (
    typeof advice === "object" &&
    advice !== null &&
    !Array.isArray(advice) &&
    ((advice as Record<string, unknown>).source === "blind" ||
      (advice as Record<string, unknown>).status === "blind")
  );
}

export function parseApprovalAdvice(raw: unknown): ApprovalAdvice | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const value = raw as Record<string, unknown>;
  const src = value.source;
  const st = value.status;
  if (src !== "mother" && src !== "self" && src !== "model" && src !== "off" && src !== "blind") {
    return undefined;
  }
  if (
    st !== "awaiting_self" &&
    st !== "loading" &&
    st !== "ready" &&
    st !== "fallback" &&
    st !== "unavailable" &&
    st !== "off" &&
    st !== "blind"
  ) {
    return undefined;
  }
  const recRaw = value.recommendation ?? value.recommend;
  const recommendation = recRaw === "approve" || recRaw === "decline" ? recRaw : null;
  const explanationRaw = value.explanation ?? value.note;
  return {
    source: src,
    status: st,
    ...(recommendation !== null ? { recommendation } : {}),
    ...(typeof explanationRaw === "string" && explanationRaw.trim()
      ? { explanation: explanationRaw.trim() }
      : {}),
    ...(typeof value.reason === "string" && value.reason.trim()
      ? { reason: value.reason.trim() }
      : {}),
    ...(typeof value.c4_redacted === "boolean" ? { c4Redacted: value.c4_redacted } : {}),
    ...(typeof value.model === "string" && value.model ? { model: value.model } : {}),
    ...(typeof value.updated_at === "number" ? { updatedAt: value.updated_at } : {}),
  };
}

export function parseApprovalExpiryStamp(raw: unknown): ApprovalExpiryStamp | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const value = raw as Record<string, unknown>;
  const action = value.timeout_action;
  const timeoutAction =
    action === "deny" || action === "approve" || action === "keep_waiting" ? action : undefined;
  if (
    typeof value.expires_at !== "number" &&
    typeof value.timeout_s !== "number" &&
    timeoutAction === undefined &&
    typeof value.window_label !== "string"
  ) {
    return undefined;
  }
  return {
    ...(typeof value.expires_at === "number" ? { expiresAt: value.expires_at } : {}),
    ...(typeof value.timeout_s === "number" ? { timeoutS: value.timeout_s } : {}),
    ...(timeoutAction ? { timeoutAction } : {}),
    ...(typeof value.window_label === "string" && value.window_label
      ? { windowLabel: value.window_label }
      : {}),
  };
}

/** Token/cost bucket keys on a `ModelUsage`, mapping wire (snake) to camel. */
const MODEL_USAGE_FIELDS: readonly { wire: string; camel: keyof ModelUsage }[] = [
  { wire: "input_tokens", camel: "inputTokens" },
  { wire: "output_tokens", camel: "outputTokens" },
  { wire: "total_tokens", camel: "totalTokens" },
  { wire: "cache_read_input_tokens", camel: "cacheReadInputTokens" },
  { wire: "cache_creation_input_tokens", camel: "cacheCreationInputTokens" },
  { wire: "total_cost_usd", camel: "totalCostUsd" },
];

/**
 * Parse the `usage_by_model` field of a `session.usage` event.
 *
 * Returns `undefined` when absent/null (the store keeps its cached map),
 * a `Record<string, ModelUsage>` when valid, or `null` when malformed —
 * which invalidates the whole event, matching the flat-field handling. The
 * server sends the complete merged per-model map when it changes, so a valid
 * value replaces the cached map wholesale. Each model's missing buckets
 * become `null` (the `ModelUsage` "not recorded" sentinel). A non-numeric or
 * negative bucket value, or a non-object entry, is treated as malformed.
 *
 * @param raw - The raw `usage_by_model` value off the event payload.
 */
function parseUsageByModel(raw: unknown): Record<string, ModelUsage> | undefined | null {
  if (raw === undefined || raw === null) return undefined;
  if (typeof raw !== "object" || Array.isArray(raw)) return null;
  const out: Record<string, ModelUsage> = {};
  for (const [model, entry] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry)) return null;
    const src = entry as Record<string, unknown>;
    const usage: ModelUsage = {
      inputTokens: null,
      outputTokens: null,
      totalTokens: null,
      cacheReadInputTokens: null,
      cacheCreationInputTokens: null,
      totalCostUsd: null,
    };
    for (const { wire, camel } of MODEL_USAGE_FIELDS) {
      const value = src[wire];
      if (value === undefined || value === null) continue;
      if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return null;
      usage[camel] = value;
    }
    out[model] = usage;
  }
  return out;
}

/**
 * Normalize event type to handle a server-side enum-rendering quirk.
 *
 * The server builds terminal events as `f"response.{task.status}"` where
 * `task.status` may be a Python enum (rendering as
 * `response.TaskStatus.COMPLETED`) instead of the expected
 * `response.completed`. Normalize by extracting and lowercasing the
 * enum value.
 */
function normalizeEventType(eventType: string): string {
  if (eventType.includes(".TaskStatus.")) {
    const parts = eventType.split(".");
    const status = (parts[parts.length - 1] ?? "").toLowerCase();
    return `response.${status}`;
  }
  return eventType;
}

const BACKGROUND_TASK_KEYS = ["id", "type", "status", "description", "command"] as const;

/**
 * Parse the `background_tasks` detail off a `session.status` payload.
 *
 * Keeps only the string display fields (see {@link BACKGROUND_TASK_KEYS}) and
 * drops non-object / field-less entries. Returns `undefined` when the value is
 * not an array or nothing usable survives, so callers can treat "no detail"
 * uniformly (the count alone still drives the pill).
 */
export function parseBackgroundTasks(raw: unknown): BackgroundTaskInfo[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const tasks: BackgroundTaskInfo[] = [];
  for (const entry of raw) {
    if (typeof entry !== "object" || entry === null) continue;
    const record = entry as Record<string, unknown>;
    const info: BackgroundTaskInfo = {};
    for (const key of BACKGROUND_TASK_KEYS) {
      const value = record[key];
      if (typeof value === "string" && value) info[key] = value;
    }
    if (Object.keys(info).length > 0) tasks.push(info);
  }
  return tasks.length > 0 ? tasks : undefined;
}

/**
 * Parse one raw SSE-shaped event payload (e.g. an entry from the
 * snapshot's `pending_elicitations` field) into a typed
 * `StreamEvent`. Exposed so cold-load paths can replay events
 * through the same reducer the live stream uses.
 *
 * @param rawType The event type string, e.g.
 *   `"response.elicitation_request"`.
 * @param data The raw `data` payload — the same JSON shape the
 *   server emits over SSE.
 * @returns A typed `StreamEvent`, or `null` for unknown types
 *   (forward-compatible — older clients ignore newer events).
 */
function parsePendingPreviewContent(rawContent: unknown): MessageContentBlock[] | undefined {
  if (!Array.isArray(rawContent) || rawContent.length === 0) return undefined;
  const blocks: MessageContentBlock[] = [];
  for (const raw of rawContent) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
    const b = raw as Record<string, unknown>;
    if (b.type === "input_text" || b.type === "output_text") {
      if (typeof b.text !== "string") return undefined;
      blocks.push({ type: b.type, text: b.text });
    } else if (b.type === "input_image") {
      const imageUrl = typeof b.image_url === "string" ? b.image_url : undefined;
      const fileId = typeof b.file_id === "string" ? b.file_id : undefined;
      const filename = typeof b.filename === "string" ? b.filename : undefined;
      if (
        (b.image_url !== undefined && imageUrl === undefined) ||
        (b.file_id !== undefined && fileId === undefined) ||
        (b.filename !== undefined && filename === undefined) ||
        (imageUrl === undefined && fileId === undefined)
      ) {
        return undefined;
      }
      blocks.push({
        type: "input_image",
        ...(imageUrl !== undefined ? { image_url: imageUrl } : {}),
        ...(fileId !== undefined ? { file_id: fileId } : {}),
        ...(filename !== undefined ? { filename } : {}),
      });
    } else if (b.type === "input_file") {
      const fileId = typeof b.file_id === "string" ? b.file_id : undefined;
      const filename = typeof b.filename === "string" ? b.filename : undefined;
      if (
        (b.file_id !== undefined && fileId === undefined) ||
        (b.filename !== undefined && filename === undefined) ||
        (fileId === undefined && filename === undefined)
      ) {
        return undefined;
      }
      blocks.push({
        type: "input_file",
        ...(fileId !== undefined ? { file_id: fileId } : {}),
        ...(filename !== undefined ? { filename } : {}),
      });
    } else {
      return undefined;
    }
  }
  return blocks;
}

export function parseEvent(rawType: string, data: Record<string, unknown>): StreamEvent | null {
  const eventType = normalizeEventType(rawType);

  // Response lifecycle.
  if (eventType === "response.created") {
    return { type: "response_created", response: parseResponse(data) } satisfies ResponseCreated;
  }
  if (eventType === "response.queued") {
    return { type: "response_queued", response: parseResponse(data) } satisfies ResponseQueued;
  }
  if (eventType === "response.in_progress") {
    return {
      type: "response_in_progress",
      response: parseResponse(data),
    } satisfies ResponseInProgress;
  }
  if (eventType === "response.completed") {
    return {
      type: "response_completed",
      response: parseResponse(data),
    } satisfies ResponseCompleted;
  }
  if (eventType === "response.failed") {
    return {
      type: "response_failed",
      response: parseResponse(data),
      ...(typeof data.source === "string" ? { source: data.source } : {}),
    } satisfies ResponseFailed;
  }
  if (eventType === "response.incomplete") {
    const resp = parseResponse(data);
    return {
      type: "response_incomplete",
      response: resp,
      reason: resp.incompleteDetails?.reason ?? "",
    } satisfies ResponseIncomplete;
  }
  if (eventType === "response.cancelled") {
    return {
      type: "response_cancelled",
      response: parseResponse(data),
    } satisfies ResponseCancelled;
  }

  // Text streaming.
  if (eventType === "response.output_text.delta") {
    const delta = data.delta;
    if (typeof delta !== "string") return null;
    // Terminal-observed live streaming (claude-native) carries a stable
    // per-message id plus chunk ordering; ordinary task streaming omits
    // them. Pass through only well-typed values so a malformed field
    // can't poison the in-flight buffer.
    const messageId = typeof data.message_id === "string" ? data.message_id : undefined;
    const index = typeof data.index === "number" ? data.index : undefined;
    const final = typeof data.final === "boolean" ? data.final : undefined;
    return { type: "text_delta", delta, messageId, index, final } satisfies TextDelta;
  }
  if (eventType === "response.function_call_output.delta") {
    const callId = data.call_id;
    const delta = data.delta;
    if (typeof callId !== "string" || !callId || typeof delta !== "string") return null;
    return { type: "tool_output_delta", callId, delta } satisfies ToolOutputDelta;
  }

  // Reasoning.
  if (eventType === "response.reasoning.started") {
    return { type: "reasoning_started" } satisfies ReasoningStarted;
  }
  if (eventType === "response.reasoning_text.delta") {
    const delta = data.delta;
    if (typeof delta === "string")
      return { type: "reasoning_delta", delta } satisfies ReasoningDelta;
    return null;
  }
  if (eventType === "response.reasoning_summary_text.delta") {
    const delta = data.delta;
    if (typeof delta === "string")
      return { type: "reasoning_summary_delta", delta } satisfies ReasoningSummaryDelta;
    return null;
  }

  // Output items.
  if (eventType === "response.output_item.done") return parseOutputItem(data);

  // File output.
  if (eventType === "response.output_file.done") {
    return {
      type: "output_file_done",
      fileId: String(data.file_id ?? ""),
      filename: data.filename != null ? String(data.filename) : null,
      contentType: data.content_type != null ? String(data.content_type) : null,
    } satisfies OutputFileDone;
  }

  // Retry.
  if (eventType === "response.retry") {
    return {
      type: "retry",
      source: String(data.source ?? ""),
      toolName: data.tool_name != null ? String(data.tool_name) : null,
      attempt: Number(data.attempt ?? 0),
      maxAttempts: Number(data.max_attempts ?? 0),
      delaySeconds: Number(data.delay_seconds ?? 0),
      error: parseErrorInfo(data.error),
    } satisfies RetryEvent;
  }

  // Error.
  if (eventType === "response.error") {
    return {
      type: "error",
      source: String(data.source ?? ""),
      toolName: data.tool_name != null ? String(data.tool_name) : null,
      error: parseErrorInfo(data.error),
    } satisfies ErrorEvent;
  }

  // Compaction.
  if (eventType === "response.compaction.in_progress") {
    const startedAt = data.started_at;
    return {
      type: "compaction_in_progress",
      ...(typeof startedAt === "number" ? { startedAtS: startedAt } : {}),
    } satisfies CompactionInProgress;
  }
  if (eventType === "response.compaction.completed") {
    const tt = data.total_tokens;
    return {
      type: "compaction_completed",
      totalTokens: typeof tt === "number" ? tt : null,
    } satisfies CompactionCompleted;
  }
  if (eventType === "response.compaction.failed") {
    return { type: "compaction_failed" } satisfies CompactionFailed;
  }
  if (eventType === "session.compaction_count.changed") {
    return { type: "session_compaction_count_changed" };
  }

  // Async client-tool cancel notification.
  if (eventType === "response.client_task.cancel") {
    const taskId = data.task_id;
    if (typeof taskId === "string" && taskId) {
      const rawCallId = data.call_id;
      const callId = typeof rawCallId === "string" && rawCallId ? rawCallId : null;
      return { type: "client_task_cancel", taskId, callId } satisfies ClientTaskCancel;
    }
    return null;
  }

  // Heartbeat — periodic keepalive, no payload. Explicit no-op so
  // it doesn't fall through the unknown-event branch and so a future
  // breaking rename surfaces here loudly.
  if (eventType === "response.heartbeat") {
    return null;
  }

  // Session lifecycle (session.*).
  if (eventType === "session.status") {
    const conversationId = data.conversation_id;
    const status = data.status;
    if (
      typeof conversationId === "string" &&
      conversationId &&
      (status === "idle" ||
        status === "launching" ||
        status === "running" ||
        status === "waiting" ||
        status === "failed")
    ) {
      const responseId = typeof data.response_id === "string" ? data.response_id : undefined;
      // `undefined` (field absent) = no information; the sticky tally is
      // left untouched. An explicit `0` from a Stop hook is authoritative
      // and clears it, so a finished background shell drops the indicator.
      const backgroundTaskCount =
        typeof data.background_task_count === "number" && data.background_task_count >= 0
          ? data.background_task_count
          : undefined;
      const backgroundTasks = parseBackgroundTasks(data.background_tasks);
      const backgroundAgents =
        status === "waiting" ? parseBackgroundTasks(data.background_agents) : undefined;
      const rawError = data.error;
      // Parse via parseErrorInfo so a classified failure's optional
      // title/cause/remediation flow through, but keep the guard that both
      // code and message are present (a bare/blank error object is dropped).
      const error =
        rawError != null &&
        typeof rawError === "object" &&
        typeof (rawError as Record<string, unknown>).code === "string" &&
        typeof (rawError as Record<string, unknown>).message === "string"
          ? parseErrorInfo(rawError)
          : undefined;
      // Absent = not parked. An empty string is treated the same, so a
      // blank reason never renders as a dangling parenthetical.
      const rawBlockedOn = data.blocked_on;
      const blockedOn = typeof rawBlockedOn === "string" && rawBlockedOn ? rawBlockedOn : undefined;
      return {
        type: "session_status",
        conversationId,
        status,
        responseId,
        backgroundTaskCount,
        ...(backgroundTasks !== undefined ? { backgroundTasks } : {}),
        ...(backgroundAgents !== undefined ? { backgroundAgents } : {}),
        ...(blockedOn !== undefined ? { blockedOn } : {}),
        ...(error !== undefined ? { error } : {}),
      } satisfies SessionStatusEvent;
    }
    return null;
  }
  if (eventType === "session.usage") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const raw = data as Record<string, unknown>;
    const rawTokens = raw.context_tokens;
    const rawWindow = raw.context_window;
    const rawAutoCompactTokenLimit = raw.auto_compact_token_limit;
    const hasProviderUsageLimits = Object.hasOwn(raw, "provider_usage_limits");
    const providerUsageLimits = hasProviderUsageLimits
      ? providerUsageLimitsFromWire(raw.provider_usage_limits)
      : undefined;
    if (
      hasProviderUsageLimits &&
      raw.provider_usage_limits !== null &&
      providerUsageLimits === null
    ) {
      return null;
    }
    // Validate present fields; absent fields fall through so the
    // store keeps the cached value.
    let contextTokens: number | undefined;
    if (rawTokens !== undefined && rawTokens !== null) {
      if (typeof rawTokens !== "number" || !Number.isFinite(rawTokens) || rawTokens < 0) {
        return null;
      }
      contextTokens = rawTokens;
    }
    let contextWindow: number | null | undefined;
    if (rawWindow === null) {
      contextWindow = null;
    } else if (rawWindow !== undefined) {
      if (typeof rawWindow !== "number" || !Number.isFinite(rawWindow) || rawWindow <= 0) {
        return null;
      }
      contextWindow = rawWindow;
    }
    let autoCompactTokenLimit: number | null | undefined;
    if (rawAutoCompactTokenLimit === null) {
      autoCompactTokenLimit = null;
    } else if (rawAutoCompactTokenLimit !== undefined) {
      if (
        typeof rawAutoCompactTokenLimit !== "number" ||
        !Number.isFinite(rawAutoCompactTokenLimit) ||
        rawAutoCompactTokenLimit <= 0
      ) {
        return null;
      }
      autoCompactTokenLimit = rawAutoCompactTokenLimit;
    }
    // Cumulative session cost (USD). Present only on a priced session;
    // absent fields fall through so the store keeps the cached value.
    const rawCost = raw.total_cost_usd;
    let totalCostUsd: number | undefined;
    if (rawCost !== undefined && rawCost !== null) {
      if (typeof rawCost !== "number" || !Number.isFinite(rawCost) || rawCost < 0) {
        return null;
      }
      totalCostUsd = rawCost;
    }
    const costHidden = raw.cost_hidden === true;
    // Per-model breakdown (cumulative subtree map). The server sends the full
    // merged map when it changes, so a present value replaces the cached map
    // wholesale. Absent → undefined (keep cached); a malformed entry/bucket
    // invalidates the whole event.
    const usageByModel = parseUsageByModel(raw.usage_by_model);
    if (usageByModel === null) {
      return null;
    }
    if (
      contextTokens === undefined &&
      contextWindow === undefined &&
      autoCompactTokenLimit === undefined &&
      providerUsageLimits === undefined &&
      totalCostUsd === undefined &&
      !costHidden &&
      usageByModel === undefined
    ) {
      return null;
    }
    return {
      type: "session_usage",
      conversationId,
      ...(contextTokens !== undefined ? { contextTokens } : {}),
      ...(contextWindow !== undefined ? { contextWindow } : {}),
      ...(autoCompactTokenLimit !== undefined ? { autoCompactTokenLimit } : {}),
      ...(raw.context_model === null ||
      (typeof raw.context_model === "string" && raw.context_model.trim())
        ? { contextModel: raw.context_model }
        : {}),
      ...(providerUsageLimits !== undefined ? { providerUsageLimits } : {}),
      ...(totalCostUsd !== undefined ? { totalCostUsd } : {}),
      ...(costHidden ? { costHidden } : {}),
      ...(usageByModel !== undefined ? { usageByModel } : {}),
    } satisfies SessionUsageEvent;
  }
  if (eventType === "session.model") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const model = data.model;
    if (typeof model !== "string" || !model) return null;
    return {
      type: "session_model",
      conversationId,
      model,
      ...(data.reported === true ? { reported: true } : {}),
    } satisfies SessionModelEvent;
  }
  if (eventType === "session.launched_model") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const rawLaunched = data.launched;
    if (rawLaunched !== null && rawLaunched !== undefined && typeof rawLaunched !== "string") {
      return null;
    }
    const launched =
      typeof rawLaunched === "string" && rawLaunched.trim() ? rawLaunched.trim() : null;
    return {
      type: "session_launched_model",
      conversationId,
      launched,
    } satisfies SessionLaunchedModelEvent;
  }
  if (eventType === "session.title") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const title = data.title;
    if (typeof title !== "string" || !title) return null;
    return { type: "session_title", conversationId, title } satisfies SessionTitleEvent;
  }
  if (eventType === "session.reasoning_effort") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const reasoningEffort = data.reasoning_effort;
    if (reasoningEffort !== null && typeof reasoningEffort !== "string") return null;
    return {
      type: "session_reasoning_effort",
      conversationId,
      reasoningEffort,
    } satisfies SessionReasoningEffortEvent;
  }
  if (eventType === "session.collaboration_mode") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const mode = data.mode;
    if (typeof mode !== "string") return null;
    return {
      type: "session_collaboration_mode",
      conversationId,
      mode,
    } satisfies SessionCollaborationModeEvent;
  }
  if (eventType === "session.permission_mode") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const permissionMode = data.permission_mode;
    if (typeof permissionMode !== "string" || !permissionMode) return null;
    return {
      type: "session_permission_mode",
      conversationId,
      permissionMode,
      ...(data.harness === "acp" ? { harness: "acp" as const } : {}),
      ...(typeof data.requested_mode === "string" ? { requestedMode: data.requested_mode } : {}),
      ...(typeof data.selection_id === "string" ? { selectionId: data.selection_id } : {}),
      ...(typeof data.permission_tier_revision === "number"
        ? { permissionTierRevision: data.permission_tier_revision }
        : {}),
      ...(data.permission_tier_state === "ready" ||
      data.permission_tier_state === "switching" ||
      data.permission_tier_state === "blocked"
        ? { permissionTierState: data.permission_tier_state }
        : {}),
      ...(typeof data.permission_tiers_capability === "boolean"
        ? { permissionTiersCapability: data.permission_tiers_capability }
        : {}),
      ...(typeof data.permission_entry === "string"
        ? { permissionEntry: data.permission_entry || null }
        : {}),
    } satisfies SessionPermissionModeEvent;
  }
  if (eventType === "session.background_tasks") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const backgroundTaskCount = data.background_task_count;
    if (
      typeof backgroundTaskCount !== "number" ||
      !Number.isInteger(backgroundTaskCount) ||
      backgroundTaskCount < 0
    ) {
      return null;
    }
    return {
      type: "session_background_tasks",
      conversationId,
      backgroundTaskCount,
      backgroundTasks: parseBackgroundTasks(data.background_tasks) ?? [],
    } satisfies SessionBackgroundTasksEvent;
  }
  if (eventType === "session.codex_approval_mode") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const approvalMode = data.approval_mode;
    if (typeof approvalMode !== "string") return null;
    return {
      type: "session_codex_approval_mode",
      conversationId,
      approvalMode,
      permissionObservation: codexPermissionObservationFromEvent(
        data.permission_observation,
        data.permission_observation_c1,
        approvalMode,
        // Own-key presence survives to the selector: `undefined` is a value, not absence.
        Object.hasOwn(data, "permission_observation_c1"),
      ),
    } satisfies SessionCodexApprovalModeEvent;
  }
  if (eventType === "session.speed_tier") {
    const conversationId = data.conversation_id;
    const speedTier = data.speed_tier;
    if (
      typeof conversationId !== "string" ||
      !conversationId ||
      typeof speedTier !== "string" ||
      !speedTier
    )
      return null;
    return {
      type: "session_speed_tier",
      conversationId,
      speedTier,
    } satisfies SessionSpeedTierEvent;
  }
  if (eventType === "session.agent_changed") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const agentId = data.agent_id;
    if (typeof agentId !== "string" || !agentId) return null;
    const agentName = data.agent_name;
    if (typeof agentName !== "string" || !agentName) return null;
    return {
      type: "session_agent_changed",
      conversationId,
      agentId,
      agentName,
    } satisfies SessionAgentChangedEvent;
  }
  if (eventType === "session.todos") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const rawTodos = data.todos;
    if (!Array.isArray(rawTodos)) return null;
    // Validate and filter to well-formed todo items; silently drop
    // malformed entries so a bad item doesn't blank the whole panel.
    const todos = rawTodos.filter(
      (
        t,
      ): t is {
        content: string;
        status: "pending" | "in_progress" | "completed";
        activeForm: string;
      } =>
        t !== null &&
        typeof t === "object" &&
        typeof t.content === "string" &&
        (t.status === "pending" || t.status === "in_progress" || t.status === "completed") &&
        typeof t.activeForm === "string",
    );
    return {
      type: "session_todos",
      conversationId,
      todos,
    } satisfies SessionTodosEvent;
  }
  if (eventType === "session.terminal_pending") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    // Coerce defensively: a malformed/absent `pending` is treated as
    // "not pending" so a bad frame can't strand the spinner on.
    const pending = data.pending === true;
    return {
      type: "session_terminal_pending",
      conversationId,
      pending,
    } satisfies SessionTerminalPendingEvent;
  }
  if (eventType === "session.sandbox_status") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const stage = data.stage;
    // Drop frames with an unknown stage rather than rendering a bogus
    // step — the snapshot re-seeds the indicator on the next load.
    if (
      stage !== "provisioning" &&
      stage !== "action_required" &&
      stage !== "cloning" &&
      stage !== "starting" &&
      stage !== "connecting" &&
      stage !== "ready" &&
      stage !== "failed"
    ) {
      return null;
    }
    return {
      type: "session_sandbox_status",
      conversationId,
      stage,
      error: typeof data.error === "string" ? data.error : null,
      provider: typeof data.provider === "string" ? data.provider : undefined,
      details: typeof data.details === "string" ? data.details : null,
    } satisfies SessionSandboxStatusEvent;
  }
  if (eventType === "session.mcp_startup") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const rawServers = data.servers;
    if (!rawServers || typeof rawServers !== "object" || Array.isArray(rawServers)) return null;
    // Skip malformed entries rather than dropping the frame — a partial
    // map still updates the startup band; unknown statuses are ignored.
    const servers: Record<string, McpServerStartup> = {};
    for (const [name, record] of Object.entries(rawServers as Record<string, unknown>)) {
      if (!name || !record || typeof record !== "object" || Array.isArray(record)) continue;
      const status = (record as Record<string, unknown>).status;
      if (
        status !== "starting" &&
        status !== "ready" &&
        status !== "failed" &&
        status !== "cancelled"
      ) {
        continue;
      }
      const error = (record as Record<string, unknown>).error;
      servers[name] = {
        status,
        error: typeof error === "string" && error ? error : null,
      };
    }
    return {
      type: "session_mcp_startup",
      conversationId,
      servers,
    } satisfies SessionMcpStartupEvent;
  }
  if (eventType === "session.input.sending") {
    const pendingId = data.pending_id;
    const sinceMs = data.since_ms;
    if (typeof pendingId !== "string" || (typeof sinceMs !== "number" && sinceMs !== null)) {
      return null;
    }
    const content = parsePendingPreviewContent(data.content);
    return {
      type: "session_input_sending",
      pendingId,
      sinceMs,
      ...(data.received === true ? { received: true } : {}),
      ...(data.can_dismiss === true ? { canDismiss: true } : {}),
      ...(typeof data.stable_id === "string" ? { stableId: data.stable_id } : {}),
      ...(content !== undefined ? { content } : {}),
      ...(typeof data.created_by === "string" ? { createdBy: data.created_by } : {}),
      ...(typeof data.origin === "string" ? { origin: data.origin } : {}),
    };
  }
  if (eventType === "session.input.dismissed") {
    const pendingId = data.pending_id;
    return typeof pendingId === "string" && pendingId
      ? { type: "session_input_dismissed", pendingId }
      : null;
  }
  if (eventType === "session.input.consumed") {
    // Nested envelope: `{type, data: {item_id, type, data}}`.
    const inner = data.data;
    if (!inner || typeof inner !== "object" || Array.isArray(inner)) return null;
    const p = inner as Record<string, unknown>;
    const itemId = p.item_id;
    const itemType = p.type;
    const itemData = p.data;
    if (typeof itemId !== "string" || !itemId) return null;
    if (typeof itemType !== "string" || !itemType) return null;
    const payload =
      itemData && typeof itemData === "object" && !Array.isArray(itemData)
        ? (itemData as Record<string, unknown>)
        : {};
    // created_by is at the payload level (beside item_id/type), not in
    // the nested item data. Keep only a real string so null carries no author.
    const createdBy = p.created_by;
    const clearedPendingId = p.cleared_pending_id;
    const webStableId = itemType === "message" && payload.role === "user" && payload.web_stable_id;
    return {
      type: "session_input_consumed",
      itemId,
      itemType,
      isMeta: payload.is_meta === true,
      ...(typeof createdBy === "string" ? { createdBy } : {}),
      ...(typeof webStableId === "string" && webStableId ? { webStableId } : {}),
      data: payload,
      clearedPendingId: typeof clearedPendingId === "string" ? clearedPendingId : null,
    } satisfies SessionInputConsumedEvent;
  }
  if (eventType === "session.input.edited") {
    // Nested envelope: `{type, data: {pending_id, content, merged_pending_ids}}`.
    const inner = data.data;
    if (!inner || typeof inner !== "object" || Array.isArray(inner)) return null;
    const p = inner as Record<string, unknown>;
    if (typeof p.pending_id !== "string" || !p.pending_id) return null;
    if (!Array.isArray(p.content)) return null;
    const merged = Array.isArray(p.merged_pending_ids) ? p.merged_pending_ids : [];
    return {
      type: "session_input_edited",
      pendingId: p.pending_id,
      content: p.content.filter(
        (block): block is Record<string, unknown> =>
          !!block && typeof block === "object" && !Array.isArray(block),
      ),
      mergedPendingIds: merged.filter((id): id is string => typeof id === "string"),
    } satisfies SessionInputEditedEvent;
  }
  if (eventType === "session.interrupted") {
    // Nested envelope: `{type, data: {requested_at}}`.
    const inner = data.data;
    if (!inner || typeof inner !== "object" || Array.isArray(inner)) return null;
    const p = inner as Record<string, unknown>;
    return {
      type: "session_interrupted",
      requestedAt: Number(p.requested_at ?? 0),
      responseId: typeof p.response_id === "string" ? p.response_id : undefined,
    } satisfies SessionInterruptedEvent;
  }
  if (eventType === "session.created") {
    const conversationId = data.conversation_id;
    const childSessionId = data.child_session_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    if (typeof childSessionId !== "string" || !childSessionId) return null;
    return {
      type: "session_created",
      conversationId,
      childSessionId,
      agentId: typeof data.agent_id === "string" ? data.agent_id : null,
      parentSessionId: typeof data.parent_session_id === "string" ? data.parent_session_id : null,
    } satisfies SessionCreatedEvent;
  }
  if (eventType === "session.superseded") {
    const conversationId = data.conversation_id;
    const targetConversationId = data.target_conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    if (typeof targetConversationId !== "string" || !targetConversationId) return null;
    return {
      type: "session_superseded",
      conversationId,
      targetConversationId,
      reason: data.reason === "rewind" ? "rewind" : "clear",
    } satisfies SessionSupersededEvent;
  }
  if (eventType === "session.btw_sidechat") {
    const conversationId = data.conversation_id;
    const question = data.question;
    const answer = data.answer;
    const truncated = data.truncated;
    if (typeof conversationId !== "string" || !conversationId) return null;
    if (typeof question !== "string") return null;
    if (typeof answer !== "string") return null;
    if (typeof truncated !== "boolean") return null;
    return {
      type: "session_btw_sidechat",
      conversationId,
      question,
      answer,
      truncated,
    } satisfies SessionBtwSidechatEvent;
  }
  if (eventType === "session.resource.created") {
    const resource = parseSessionResource(data.resource);
    if (resource === null) return null;
    return { type: "session_resource_created", resource } satisfies SessionResourceCreatedEvent;
  }
  if (eventType === "session.resource.deleted") {
    const resourceId = data.resource_id;
    const resourceType = data.resource_type;
    const sessionId = data.session_id;
    if (typeof resourceId !== "string" || !resourceId) return null;
    if (typeof resourceType !== "string" || !resourceType) return null;
    if (typeof sessionId !== "string" || !sessionId) return null;
    return {
      type: "session_resource_deleted",
      ...(typeof data.instance_id === "string" && data.instance_id
        ? { instanceId: data.instance_id }
        : {}),
      resourceId,
      resourceType,
      sessionId,
    } satisfies SessionResourceDeletedEvent;
  }
  if (eventType === "session.resource.changed") {
    const sessionId = data.session_id;
    return typeof sessionId === "string" && sessionId
      ? { type: "session_resource_changed", sessionId }
      : null;
  }
  if (eventType === "session.child_session.updated") {
    const conversationId = data.conversation_id;
    const childSessionId = data.child_session_id;
    const child = data.child;
    if (typeof conversationId !== "string" || !conversationId) return null;
    if (typeof childSessionId !== "string" || !childSessionId) return null;
    if (!child || typeof child !== "object" || Array.isArray(child)) return null;
    return {
      type: "session_child_session_updated",
      conversationId,
      childSessionId,
      child: child as Record<string, unknown>,
    } satisfies SessionChildSessionUpdatedEvent;
  }
  if (eventType === "session.standing_approval") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    return {
      type: "session_standing_approval",
      conversationId,
    } satisfies SessionStandingApprovalEvent;
  }

  if (eventType === "session.journal.appended") {
    const conversationId = data.conversation_id;
    const entry = data.entry;
    if (typeof conversationId !== "string" || !conversationId) return null;
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return null;
    const { id, position } = entry as Record<string, unknown>;
    if (typeof id !== "string" || typeof position !== "number") return null;
    return {
      type: "session_journal_appended",
      conversationId,
      entry: entry as JournalEntry,
    } satisfies SessionJournalAppendedEvent;
  }
  if (eventType === "session.changed_files.invalidated") {
    const sessionId = data.session_id;
    if (typeof sessionId !== "string" || !sessionId) return null;
    return {
      type: "session_changed_files_invalidated",
      sessionId,
      environmentId: typeof data.environment_id === "string" ? data.environment_id : "default",
    } satisfies SessionChangedFilesInvalidatedEvent;
  }
  if (eventType === "session.terminal.activity") {
    const sessionId = data.session_id;
    const terminalId = data.terminal_id;
    if (typeof sessionId !== "string" || !sessionId) return null;
    if (typeof terminalId !== "string" || !terminalId) return null;
    return {
      type: "session_terminal_activity",
      sessionId,
      terminalId,
    } satisfies SessionTerminalActivityEvent;
  }
  if (eventType === "session.model_options") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    return {
      type: "session_model_options",
      conversationId,
    } satisfies SessionModelOptionsEvent;
  }
  if (eventType === "session.presence") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const rawViewers = data.viewers;
    if (!Array.isArray(rawViewers)) return null;
    const viewers: SessionViewer[] = [];
    for (const raw of rawViewers) {
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
      const entry = raw as Record<string, unknown>;
      const userId = entry.user_id;
      if (typeof userId !== "string" || !userId) return null;
      viewers.push({
        userId,
        ...(typeof entry.joined_at === "string" ? { joinedAt: entry.joined_at } : {}),
        idle: entry.idle === true,
      });
    }
    return {
      type: "session_presence",
      conversationId,
      viewers,
    } satisfies SessionPresenceEvent;
  }

  if (eventType === "ui.open_file") {
    if (typeof data.path !== "string" || !data.path) return null;
    return { type: "ui_open_file", path: data.path };
  }

  if (eventType === "permission.review") {
    const conversationId = data.conversation_id;
    if (typeof conversationId !== "string" || !conversationId) return null;
    const review = parsePermissionReviewRecord(data);
    if (!review) return null;
    const responseId =
      typeof data.response_id === "string" && data.response_id ? data.response_id : undefined;
    return {
      type: "permission_review",
      conversationId,
      ...(responseId ? { responseId } : {}),
      review,
    } satisfies PermissionReviewEvent;
  }

  // Embedded-browser action request: asks the desktop relay to run the agent's
  // browser_* action against the view. Ignored by non-Electron renderers.
  if (eventType === "browser.action_request") {
    const actionId = data.action_id;
    const action = data.action;
    if (typeof actionId !== "string" || !actionId) return null;
    if (typeof action !== "string" || !action) return null;
    const rawArgs = data.args;
    return {
      type: "browser_action_request",
      actionId,
      action,
      args:
        rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)
          ? (rawArgs as Record<string, unknown>)
          : {},
    } satisfies BrowserActionRequestEvent;
  }

  // Agent panel-open request: asks the web UI to open a file in the preview
  // panel. The event carries no URL; each client mints its own artifact link.
  if (eventType === "artifact.open_request") {
    const path = data.path;
    if (typeof path !== "string" || !path) return null;
    return {
      type: "artifact_open_request",
      path,
      base: data.base === "host" ? "host" : "workspace",
    } satisfies ArtifactOpenRequestEvent;
  }

  // MCP-shape elicitation request.
  if (eventType === "response.elicitation_request") {
    const elicitationId = data.elicitation_id;
    if (typeof elicitationId !== "string" || !elicitationId) return null;
    const params = data.params;
    if (!params || typeof params !== "object" || Array.isArray(params)) return null;
    const p = params as Record<string, unknown>;
    const triage =
      parseApprovalTriage(p.triage) ??
      (p.approval_owner_reason === "user_only"
        ? ({ state: "user_only", reason: "user_only" } as const)
        : undefined);
    const requestedSchema = p.requestedSchema;
    const targetSessionId = p.target_session_id;
    const phase = String(p.phase ?? "");
    const policyName = String(p.policy_name ?? "");
    // The PermissionRequest endpoint stamps an `ask_user_question`
    // extra onto params when Claude is gating the built-in
    // AskUserQuestion tool. Surface it on the event so the UI's
    // ApprovalCard can render an interactive form WITHOUT having
    // to parse a (truncated) JSON-string content_preview.
    const askUserQuestionRaw = p.ask_user_question;
    // The PermissionRequest endpoint stamps an `exit_plan_mode`
    // extra (the FULL ExitPlanMode tool_input, untruncated) when
    // Claude is gating the built-in ExitPlanMode tool. Surface it
    // so the ApprovalCard can render the plan-review card.
    const exitPlanModeRaw = p.exit_plan_mode;
    const command = p.command;
    const cwd = p.cwd;
    const reason = p.reason;
    const execPolicyAmendment = p.execpolicy_amendment;
    // Async card extras. `async_kind` marks a card that never parks the
    // session (async question / deferred approval); the rest carry the
    // question context and the mirrored-card source stamp.
    const asyncKindRaw = p.async_kind;
    const asyncKind =
      asyncKindRaw === "question" || asyncKindRaw === "approval" ? asyncKindRaw : null;
    const context = typeof p.context === "string" && p.context ? p.context : null;
    const approvalRef =
      typeof p.approval_ref === "string" && p.approval_ref ? p.approval_ref : null;
    const source = parseElicitationSource(p.source);
    const toolName = typeof p.tool_name === "string" && p.tool_name ? p.tool_name : null;
    // claude-native edit-tool prompts stamp this so the ApprovalCard
    // offers the "Accept & allow all edits" button (switches the
    // session to acceptEdits mode on accept).
    const allowAllEdits = p.allow_all_edits === true;
    const interruptible = p.interruptible === true;
    const allowAutoMode = p.allow_auto_mode === true;
    const permissionDirectories =
      Array.isArray(p.permission_directories) &&
      p.permission_directories.every(
        (directory): directory is string => typeof directory === "string" && directory.length > 0,
      )
        ? p.permission_directories
        : undefined;
    // claude-native non-edit tool prompts stamp this so the ApprovalCard
    // offers the persistent "don't ask again" button (installs a
    // session-scoped allow rule on accept). `tool` is the gated tool;
    // `host` is the WebFetch request domain when present (drives the
    // button label and the rule scope).
    const rememberScopeRaw = p.remember_scope;
    const rememberScope: RememberScope | null =
      rememberScopeRaw &&
      typeof rememberScopeRaw === "object" &&
      !Array.isArray(rememberScopeRaw) &&
      typeof (rememberScopeRaw as Record<string, unknown>).tool === "string"
        ? {
            tool: (rememberScopeRaw as Record<string, unknown>).tool as string,
            host:
              typeof (rememberScopeRaw as Record<string, unknown>).host === "string"
                ? ((rememberScopeRaw as Record<string, unknown>).host as string)
                : undefined,
          }
        : null;
    // The agy permission mapper stamps the action description and, when agy's
    // prompt offers an always-allow choice, the advertised persist pattern.
    // Surface both so the card shows agy's full prompt, not a bare Approve/Reject.
    const actionDescriptionRaw = p.action_description;
    const alwaysAllowPatternRaw = p.always_allow_pattern;
    const agyPermission: AgyPermission | null =
      phase === "agy_permission"
        ? {
            actionDescription:
              typeof actionDescriptionRaw === "string" && actionDescriptionRaw
                ? actionDescriptionRaw
                : null,
            alwaysAllowPattern:
              typeof alwaysAllowPatternRaw === "string" && alwaysAllowPatternRaw
                ? alwaysAllowPatternRaw
                : null,
          }
        : null;
    const codexMetaRaw = p["_meta"];
    const codexMeta =
      codexMetaRaw && typeof codexMetaRaw === "object" && !Array.isArray(codexMetaRaw)
        ? (codexMetaRaw as Record<string, unknown>)
        : null;
    const codexPersistRaw =
      codexMeta?.codex_approval_kind === "mcp_tool_call" ? codexMeta.persist : null;
    const codexPersistCandidates = Array.isArray(codexPersistRaw)
      ? codexPersistRaw
      : [codexPersistRaw];
    const codexPersistModes = [
      ...new Set(
        codexPersistCandidates.filter(
          (value): value is CodexPersistMode => value === "session" || value === "always",
        ),
      ),
    ];
    const approvalClass = parseApprovalClassStamp(p.approval_class);
    const approvalAdvice = parseApprovalAdvice(p.approval_advice);
    const approvalExpiry = parseApprovalExpiryStamp(p.approval_expiry);
    const approvalBlind = isBlindApprovalParams(p);
    const declineGuidanceFingerprint =
      asyncKind === "approval" &&
      !approvalBlind &&
      p.decline_guidance_v1 === true &&
      typeof p.decline_guidance_fingerprint === "string" &&
      p.decline_guidance_fingerprint.trim()
        ? p.decline_guidance_fingerprint
        : undefined;
    const declineGuidanceStructured =
      Boolean(declineGuidanceFingerprint) && p.decline_guidance_structured === true;
    const adviceUpdate = data.advice_update === true;
    const commandReview = parseApprovalCommandReview({
      phase,
      toolName,
      command: typeof command === "string" ? command : null,
      fullCommand: typeof p.full_command === "string" ? p.full_command : null,
      commandIncomplete: p.command_incomplete === true,
      toolInput: p.tool_input,
      contentPreview: String(p.content_preview ?? ""),
      askUserQuestion:
        askUserQuestionRaw &&
        typeof askUserQuestionRaw === "object" &&
        !Array.isArray(askUserQuestionRaw)
          ? askUserQuestionRaw
          : null,
      exitPlanMode:
        exitPlanModeRaw && typeof exitPlanModeRaw === "object" && !Array.isArray(exitPlanModeRaw)
          ? exitPlanModeRaw
          : null,
      fileEdit: fileEditRequestFromWire(p.file_edit),
      terminalAccess: parseTerminalAccess(p),
      requestedSchema:
        requestedSchema && typeof requestedSchema === "object" && !Array.isArray(requestedSchema)
          ? (requestedSchema as Record<string, unknown>)
          : {},
    });
    return {
      type: "elicitation_request",
      ...(typeof data.created_at === "number" ? { createdAtS: data.created_at } : {}),
      ...(triage ? { triage } : {}),
      ...(approvalClass ? { approvalClass } : {}),
      ...(approvalAdvice ? { approvalAdvice } : {}),
      ...(approvalExpiry ? { approvalExpiry } : {}),
      ...(approvalBlind ? { approvalBlind: true } : {}),
      ...(declineGuidanceFingerprint ? { declineGuidanceFingerprint } : {}),
      ...(declineGuidanceStructured ? { declineGuidanceStructured: true } : {}),
      ...(adviceUpdate ? { adviceUpdate: true } : {}),
      ...(typeof p.reviewer_reason === "string" && p.reviewer_reason.trim()
        ? { reviewerReason: p.reviewer_reason.trim() }
        : {}),
      ...(parseTerminalAccess(p) ? { terminalAccess: parseTerminalAccess(p) } : {}),
      ...(p.native_delivery
        ? { nativeDelivery: parseNativePermissionDelivery(p.native_delivery) }
        : {}),
      ...(p.is_blocking === false ? { isBlocking: false as const } : {}),
      elicitationId,
      ...(typeof p.interaction_id === "string" && p.interaction_id
        ? { interactionId: p.interaction_id }
        : {}),
      targetSessionId:
        typeof targetSessionId === "string" && targetSessionId ? targetSessionId : null,
      message: String(p.message ?? ""),
      requestedSchema:
        requestedSchema && typeof requestedSchema === "object" && !Array.isArray(requestedSchema)
          ? (requestedSchema as Record<string, unknown>)
          : {},
      mode: String(p.mode ?? "form"),
      url: typeof p.url === "string" && p.url ? p.url : null,
      phase,
      policyName,
      contentPreview: String(p.content_preview ?? ""),
      askUserQuestion:
        askUserQuestionRaw &&
        typeof askUserQuestionRaw === "object" &&
        !Array.isArray(askUserQuestionRaw)
          ? (askUserQuestionRaw as Record<string, unknown>)
          : null,
      ...(typeof p.journal_entry_id === "string" && p.journal_entry_id
        ? { journalEntryId: p.journal_entry_id }
        : {}),
      ...(typeof p.journal_step === "string" && p.journal_step
        ? { journalStep: p.journal_step }
        : {}),
      exitPlanMode:
        exitPlanModeRaw && typeof exitPlanModeRaw === "object" && !Array.isArray(exitPlanModeRaw)
          ? (exitPlanModeRaw as Record<string, unknown>)
          : null,
      fileEdit: fileEditRequestFromWire(p.file_edit),
      codexCommand:
        phase === "codex_command_approval" &&
        ((typeof command === "string" && command) ||
          typeof p.approval_request_fingerprint === "string")
          ? {
              command: typeof command === "string" && command ? command : null,
              cwd: typeof cwd === "string" && cwd ? cwd : null,
              reason: typeof reason === "string" && reason ? reason : null,
              execPolicyAmendment:
                Array.isArray(execPolicyAmendment) &&
                execPolicyAmendment.every((entry): entry is string => typeof entry === "string")
                  ? execPolicyAmendment
                  : null,
              ...(typeof p.approval_request_fingerprint === "string"
                ? { requestFingerprint: p.approval_request_fingerprint }
                : {}),
            }
          : null,
      allowAllEdits,
      interruptible,
      allowAutoMode,
      permissionDirectories,
      rememberScope,
      codexPersistModes,
      asyncKind,
      context,
      approvalRef,
      source,
      toolName,
      cwd: typeof cwd === "string" && cwd ? cwd : null,
      ...(commandReview ? { commandReview } : {}),
      agyPermission,
    } satisfies ElicitationRequest;
  }

  if (eventType === "response.elicitation_resolved") {
    const elicitationId = data.elicitation_id;
    if (typeof elicitationId !== "string" || !elicitationId) return null;
    const action = data.action;
    const hasVerdict = action === "accept" || action === "decline" || action === "cancel";
    const rawActor = data.answered_by;
    const actor =
      rawActor && typeof rawActor === "object" && !Array.isArray(rawActor)
        ? (rawActor as Record<string, unknown>)
        : undefined;
    const answerReason = actor?.reason ?? data.reason;
    const answeredBy =
      hasVerdict && typeof actor?.session_id === "string" && typeof actor.title === "string"
        ? {
            sessionId: actor.session_id,
            title: actor.title,
            reason: typeof answerReason === "string" ? answerReason : "",
          }
        : undefined;
    return {
      type: "elicitation_resolved",
      elicitationId,
      ...(typeof data.target_session_id === "string" && data.target_session_id
        ? { targetSessionId: data.target_session_id }
        : {}),
      ...(answeredBy ? { answeredBy } : {}),
      // Keep the verdict when present so the card can show it instead
      // of the ambiguous "Resolved elsewhere" pill.
      ...(hasVerdict ? { action } : {}),
      // Only a verdict-less clear may say why: "unanswered" means the
      // prompt expired and "timed_out" means the deadline stopped the
      // turn, so the card can tell the user what happened.
      ...(!hasVerdict &&
      (data.reason === "unanswered" || data.reason === "timed_out" || data.reason === "carried")
        ? { reason: data.reason }
        : {}),
    } satisfies ElicitationResolved;
  }

  // Policy denied a user input or LLM call.
  if (eventType === "response.policy_denied") {
    return {
      type: "policy_denied",
      reason: String(data.reason ?? "Denied by policy"),
      phase: String(data.phase ?? ""),
    } satisfies PolicyDenied;
  }

  // Unknown event — skip gracefully for forward-compatibility.
  return null;
}

/**
 * Parse the system-stamped `source` extra on a mirrored elicitation.
 *
 * The server always stamps `session_id` and a resolved `label`; the
 * agent / host / cwd are omitted when they can't be resolved. A
 * malformed source yields `null` rather than dropping the whole card —
 * the card still renders, just without provenance.
 *
 * @param raw - The raw `source` value off the elicitation params.
 */
function parseElicitationSource(raw: unknown): ElicitationSource | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  const sessionId = rec.session_id;
  const label = rec.label;
  if (typeof sessionId !== "string" || !sessionId) return null;
  if (typeof label !== "string") return null;
  return {
    sessionId,
    label,
    ...(typeof rec.agent === "string" && rec.agent ? { agent: rec.agent } : {}),
    ...(typeof rec.host === "string" && rec.host ? { host: rec.host } : {}),
    ...(typeof rec.cwd === "string" && rec.cwd ? { cwd: rec.cwd } : {}),
  };
}

function parseSessionResource(raw: unknown): SessionResource | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  const id = rec.id;
  const type = rec.type;
  const name = rec.name;
  const sessionId = rec.session_id;
  const metadata = rec.metadata;
  if (typeof id !== "string" || !id) return null;
  if (typeof type !== "string" || !type) return null;
  if (typeof name !== "string") return null;
  // The owning session id is required to route the resource to the right
  // session's terminal cache; the runner always populates it on the wire.
  if (typeof sessionId !== "string" || !sessionId) return null;
  if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) return null;
  return {
    id,
    type,
    name,
    session_id: sessionId,
    metadata: metadata as Record<string, unknown>,
  };
}

function parseOutputItem(data: Record<string, unknown>): StreamEvent | null {
  const item = data.item;
  if (!item || typeof item !== "object" || Array.isArray(item)) return null;
  const rec = item as Record<string, unknown>;
  const itemType = String(rec.type ?? "");
  const itemId = String(rec.id ?? "");
  const responseId = String(rec.response_id ?? "");
  const messageId = typeof data.message_id === "string" ? data.message_id : undefined;

  const app = mcpAppFromItem(rec);
  const discussion = summaryFromItem(rec);
  if (discussion && itemId && responseId) {
    return { type: "discussion_summary", summary: discussion, itemId, responseId };
  }
  if (app && itemId && responseId) {
    return { type: "mcp_app", app, itemId, responseId } satisfies McpAppEvent;
  }

  if (itemType === "function_call") {
    const argsStr = String(rec.arguments ?? "{}");
    let args: Record<string, unknown>;
    try {
      args = JSON.parse(argsStr) as Record<string, unknown>;
    } catch {
      args = {};
    }
    return {
      type: "tool_call",
      name: String(rec.name ?? ""),
      arguments: args,
      callId: String(rec.call_id ?? ""),
      status: String(rec.status ?? ""),
      agentName: String(rec.model ?? ""),
      itemId,
      responseId,
    } satisfies ToolCall;
  }

  if (itemType === "function_call_output") {
    return {
      type: "tool_result",
      callId: String(rec.call_id ?? ""),
      output: String(rec.output ?? ""),
      itemId,
      responseId,
    } satisfies ToolResult;
  }

  if (itemType === "message") {
    if (rec.is_meta === true) return null;
    const content = rec.content;
    const phase = assistantMessagePhase(rec.phase);
    return {
      type: "message_done",
      content: Array.isArray(content) ? (content as Record<string, unknown>[]) : [],
      itemId,
      responseId,
      ...(rec.role === "assistant" && rec.is_handover_note === true
        ? { isHandoverNote: true }
        : {}),
      ...(messageId !== undefined ? { messageId } : {}),
      ...(phase !== undefined ? { phase } : {}),
    } satisfies MessageDone;
  }

  if (itemType === "reasoning") {
    // Same join as the history path (`itemsToBlocks.reasoningToBlock`)
    // so live and reloaded transcripts render the thought identically.
    const text = joinedBlockText(rec.content);
    const summary = joinedBlockText(rec.summary);
    // Redacted/empty reasoning has no readable text anywhere — nothing
    // to render, so don't emit a dead reasoning section.
    if (!text && !summary) return null;
    return {
      type: "reasoning_done",
      text,
      summary,
      itemId,
      responseId,
    } satisfies ReasoningDone;
  }

  if (itemType === "error") {
    // Same parse as `response.error`, so a classified item's title / cause /
    // remediation render live exactly as they do after a reload.
    return {
      type: "error",
      source: String(rec.source ?? ""),
      toolName: null,
      error: parseErrorInfo(rec),
      itemId,
      responseId,
    } satisfies ErrorEvent;
  }

  if (itemType === "slash_command") {
    // Coerce a missing ``output`` (server-side exclude_none) to null
    // so downstream code branches on a single shape.
    const rawOutput = rec.output;
    const output = typeof rawOutput === "string" ? rawOutput : null;
    // Default to "skill" so server payloads predating the kind field
    // (older bridges, fixture replays) render as skills.
    const kind = rec.kind === "command" ? "command" : "skill";
    return {
      type: "slash_command",
      kind,
      name: String(rec.name ?? ""),
      arguments: String(rec.arguments ?? ""),
      output,
      agentName: String(rec.model ?? ""),
      // Present only on human-authored receipts (server exclude_none).
      ...(typeof rec.created_by === "string" ? { createdBy: rec.created_by } : {}),
      // A native command's receipt always says which pending entry it settles.
      ...("cleared_pending_id" in data
        ? {
            clearedPendingId:
              typeof data.cleared_pending_id === "string" ? data.cleared_pending_id : null,
          }
        : {}),
      itemId,
      responseId,
    } satisfies SlashCommand;
  }

  if (itemType === "routing_decision") {
    // Drop a malformed frame (empty model) rather than rendering a broken chip.
    const model = typeof rec.model === "string" ? rec.model : "";
    if (!model) {
      return null;
    }
    return {
      type: "routing_decision",
      model,
      applied: rec.applied === true,
      rationale: typeof rec.rationale === "string" ? rec.rationale : "",
      ...(typeof rec.agent === "string" && rec.agent.length > 0 && { agent: rec.agent }),
      routing: routingExtrasFromWire(rec),
      itemId,
      responseId,
    } satisfies RoutingDecision;
  }

  if (itemType === "terminal_command") {
    return {
      type: "terminal_command",
      submission: terminalCommandSubmission(rec.submission),
      kind: rec.kind === "output" ? "output" : "input",
      input: typeof rec.input === "string" ? rec.input : null,
      stdout: typeof rec.stdout === "string" ? rec.stdout : null,
      stderr: typeof rec.stderr === "string" ? rec.stderr : null,
      itemId,
      responseId,
    } satisfies TerminalCommandEvent;
  }

  // Task markers place and fold like sub-agent markers, so they share the notice kind.
  if (readSubagentActivity(rec) || readTaskActivity(rec)) {
    return {
      type: "native_tool_call",
      toolType: "subagent_activity",
      data: rec,
      itemId,
      responseId,
    } satisfies NativeToolCall;
  }

  if (NATIVE_TOOL_TYPES.has(itemType)) {
    return {
      type: "native_tool_call",
      toolType: itemType,
      data: rec,
      itemId,
      responseId,
    } satisfies NativeToolCall;
  }

  // Compaction items, etc. — skip.
  return null;
}

/** Join `{text}` blocks the way `itemsToBlocks` does (`"\n\n"`). */
function joinedBlockText(raw: unknown): string {
  if (!Array.isArray(raw)) return "";
  return raw
    .map((b) =>
      b && typeof b === "object" && !Array.isArray(b)
        ? String((b as Record<string, unknown>).text ?? "")
        : "",
    )
    .filter(Boolean)
    .join("\n\n");
}

function parseResponse(data: Record<string, unknown>): Response {
  // Some events put fields at the top level; others nest under `response`.
  const respData =
    data.response && typeof data.response === "object" && !Array.isArray(data.response)
      ? (data.response as Record<string, unknown>)
      : data;
  return responseFromJson(respData);
}

function responseFromJson(d: Record<string, unknown>): Response {
  const incRaw = d.incomplete_details;
  const incompleteDetails =
    incRaw && typeof incRaw === "object" && !Array.isArray(incRaw)
      ? { reason: String((incRaw as Record<string, unknown>).reason ?? "") }
      : null;
  const usageRaw = d.usage;
  const usage =
    usageRaw && typeof usageRaw === "object" && !Array.isArray(usageRaw)
      ? {
          inputTokens: Number((usageRaw as Record<string, unknown>).input_tokens ?? 0),
          outputTokens: Number((usageRaw as Record<string, unknown>).output_tokens ?? 0),
          // null when total_tokens absent (legacy responses pre-dating the fix
          // that computes input + output server-side).
          totalTokens:
            (usageRaw as Record<string, unknown>).total_tokens != null
              ? Number((usageRaw as Record<string, unknown>).total_tokens)
              : null,
          // Set only for multi-call turns (e.g. openai-agents with tool calls).
          // Prefer over totalTokens for context-ring display — totalTokens is
          // the billing sum which inflates on tool-call turns.
          contextTokens:
            (usageRaw as Record<string, unknown>).context_tokens != null
              ? Number((usageRaw as Record<string, unknown>).context_tokens)
              : null,
        }
      : null;
  const errRaw = d.error;
  const error =
    errRaw && typeof errRaw === "object" && !Array.isArray(errRaw) ? parseErrorInfo(errRaw) : null;
  const convRaw = d.conversation;
  const conversation =
    convRaw && typeof convRaw === "object" && !Array.isArray(convRaw)
      ? { id: String((convRaw as Record<string, unknown>).id ?? "") }
      : null;
  return {
    id: String(d.id ?? ""),
    status: String(d.status ?? ""),
    model: String(d.model ?? ""),
    output: Array.isArray(d.output) ? (d.output as Record<string, unknown>[]) : [],
    createdAt: Number(d.created_at ?? 0),
    completedAt: d.completed_at != null ? Number(d.completed_at) : null,
    previousResponseId: d.previous_response_id != null ? String(d.previous_response_id) : null,
    conversation,
    usage,
    error,
    incompleteDetails,
    background: Boolean(d.background ?? false),
    instructions: d.instructions != null ? String(d.instructions) : null,
  };
}

function parseErrorInfo(raw: unknown): ErrorInfo {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    const r = raw as Record<string, unknown>;
    const info: ErrorInfo = { code: String(r.code ?? ""), message: String(r.message ?? "") };
    if (typeof r.title === "string" && r.title) info.title = r.title;
    if (typeof r.cause === "string" && r.cause) info.cause = r.cause;
    if (typeof r.remediation === "string" && r.remediation) info.remediation = r.remediation;
    if (typeof r.delivery_attempt_id === "string" && r.delivery_attempt_id) {
      info.delivery_attempt_id = r.delivery_attempt_id;
    }
    if (typeof r.input_stable_id === "string" && r.input_stable_id) {
      info.input_stable_id = r.input_stable_id;
    }
    if (r.level === "info" || r.level === "warning") info.level = r.level;
    return info;
  }
  return { code: "", message: String(raw ?? "") };
}
