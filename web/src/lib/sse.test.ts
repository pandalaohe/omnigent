// Vitest cases for `parseEvent` — the raw-SSE-JSON → typed-event mapping —
// and `withStallGuard` — the byte-level silence watchdog.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  isBlindApprovalParams,
  parseEvent,
  parseEventLines,
  parseSseStream,
  withStallGuard,
} from "./sse";
import { decodeCodexPermissionObservation } from "./codexApprovalMode";

describe("native permission SSE readback", () => {
  const observation = {
    version: 1,
    source: "native-settings",
    origin: "settings-updated",
    mode: "ask-for-approval",
    approval: "on-request",
    reviewer: "user",
    sandbox: "workspace-write",
    profile: "workspace",
    uncertainty: null,
    requested_mode: null,
    received_at: 1792749199,
    runner_id: "runner",
  };
  it("parses the actual byte-stream boundary into the same twelve fields as c1", async () => {
    const packet = `event: session.codex_approval_mode\ndata: ${JSON.stringify({ conversation_id: "permissions", approval_mode: "ask-for-approval", permission_observation: observation })}\n\n`;
    const stream = new Response(packet).body!;
    const events = [];
    for await (const event of parseSseStream(stream)) events.push(event);
    expect(events).toEqual([
      {
        type: "session_codex_approval_mode",
        conversationId: "permissions",
        approvalMode: "ask-for-approval",
        permissionObservation: decodeCodexPermissionObservation(
          "c1:0,1,2,1,1,2,2,0,0,1792749199,cnVubmVy",
        ),
      },
    ]);
  });
  it.each([
    null,
    undefined,
    { ...observation, version: 2 },
    { ...observation, received_at: Number("9223372036854775807") },
    { ...observation, mode: "full-access" },
  ])("keeps invalid/legacy frames as explicit cache-clearing events", (permission_observation) => {
    expect(
      parseEvent("session.codex_approval_mode", {
        conversation_id: "permissions",
        approval_mode: "",
        permission_observation,
      }),
    ).toEqual({
      type: "session_codex_approval_mode",
      conversationId: "permissions",
      approvalMode: "",
      permissionObservation: null,
    });
  });
  // Supplemental G1 literals, not captured server packets: the readable
  // timestamp is what a JS producer's JSON.stringify of the int63 maximum
  // prints, and the companion is the exact canonical decimal text.
  const maximumData = {
    conversation_id: "permissions",
    approval_mode: "ask-for-approval",
    permission_observation: { ...observation, received_at: Number("9223372036854775807") },
    permission_observation_c1: "c1:0,1,2,1,1,2,2,0,0,9223372036854775807,cnVubmVy",
  };
  const maximumEvent = {
    type: "session_codex_approval_mode",
    conversationId: "permissions",
    approvalMode: "ask-for-approval",
    permissionObservation: { ...observation, received_at: "9223372036854775807" },
  };
  const entries: [string, () => Promise<unknown[]>][] = [
    [
      "raw SSE",
      async () => {
        const packet = `event: session.codex_approval_mode\ndata: ${JSON.stringify(maximumData)}\n\n`;
        const events = [];
        for await (const event of parseSseStream(new Response(packet).body!)) events.push(event);
        return events;
      },
    ],
    [
      "JSONL",
      async () => [
        ...parseEventLines([
          JSON.stringify({ event: "session.codex_approval_mode", data: maximumData }),
        ]),
      ],
    ],
    ["direct object", async () => [parseEvent("session.codex_approval_mode", maximumData)]],
  ];
  it.each(entries)(
    "takes the exact companion over the readable projection through %s",
    async (_entry, read) => {
      expect(await read()).toEqual([maximumEvent]);
    },
  );
  it("separates an absent companion key from a present one whose value is undefined", () => {
    const frame = {
      conversation_id: "permissions",
      approval_mode: "ask-for-approval",
      permission_observation: observation,
    };
    // Only a missing key may fall back to the legacy readable route.
    expect(parseEvent("session.codex_approval_mode", frame)).toMatchObject({
      permissionObservation: { received_at: "1792749199" },
    });
    // Own key with undefined cannot come from JSON; the direct-object contract
    // still counts it as a malformed present field, so nothing is trusted.
    const ownUndefined = { ...frame, permission_observation_c1: undefined };
    expect(Object.hasOwn(ownUndefined, "permission_observation_c1")).toBe(true);
    expect(parseEvent("session.codex_approval_mode", ownUndefined)).toMatchObject({
      permissionObservation: null,
    });
  });
  it("refuses the readable projection when a present companion conflicts or is unknown", () => {
    const frame = { ...maximumData, permission_observation: observation };
    for (const permission_observation_c1 of [
      "c1:0,1,2,1,1,2,2,0,0,1792749200,cnVubmVy",
      "c2:0,1,2,1,1,2,2,0,0,1792749199,cnVubmVy",
      null,
    ]) {
      expect(
        parseEvent("session.codex_approval_mode", { ...frame, permission_observation_c1 }),
        String(permission_observation_c1),
      ).toEqual({
        type: "session_codex_approval_mode",
        conversationId: "permissions",
        approvalMode: "ask-for-approval",
        permissionObservation: null,
      });
    }
  });
});
import type {
  ElicitationResolved,
  MessageDone,
  ReasoningDone,
  SessionStatusEvent,
  SessionSupersededEvent,
  TextDelta,
} from "./events";

describe("withStallGuard", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  /** An upstream byte stream the test feeds, plus a cancel probe. */
  function upstream(): {
    stream: ReadableStream<Uint8Array>;
    push: (s: string) => void;
    cancelled: () => boolean;
  } {
    let ctrl: ReadableStreamDefaultController<Uint8Array> | null = null;
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        ctrl = c;
      },
      cancel() {
        cancelled = true;
      },
    });
    return {
      stream,
      push: (s) => ctrl!.enqueue(new TextEncoder().encode(s)),
      cancelled: () => cancelled,
    };
  }

  it("passes chunks through while bytes flow, then trips on silence", async () => {
    const up = upstream();
    let stalled = 0;
    const reader = withStallGuard(up.stream, {
      stallMs: 1_000,
      onStall: () => (stalled += 1),
    }).getReader();

    // Bytes inside the window pass through and re-arm the timer.
    up.push("a");
    expect(new TextDecoder().decode((await reader.read()).value)).toBe("a");
    await vi.advanceTimersByTimeAsync(900);
    up.push("b");
    expect(new TextDecoder().decode((await reader.read()).value)).toBe("b");
    expect(stalled).toBe(0);

    // Silence past the window: the upstream is cancelled and the guarded
    // stream ends cleanly (done, not an error) — the same shape as a
    // transport drop, which consumers answer with a reconnect.
    const pending = reader.read();
    await vi.advanceTimersByTimeAsync(1_100);
    expect((await pending).done).toBe(true);
    expect(stalled).toBe(1);
    expect(up.cancelled()).toBe(true);
  });

  it("propagates a consumer cancel upstream without tripping", async () => {
    const up = upstream();
    let stalled = 0;
    const guarded = withStallGuard(up.stream, { stallMs: 1_000, onStall: () => (stalled += 1) });

    await guarded.cancel();
    expect(up.cancelled()).toBe(true);

    // The armed timer was cleared: silence after cancel is not a stall.
    await vi.advanceTimersByTimeAsync(5_000);
    expect(stalled).toBe(0);
  });
});

describe("parseEvent — response.failed", () => {
  const response = {
    id: "resp_failed",
    status: "failed",
    model: "polly",
    error: { code: "ValueError", message: "The harness failed." },
  };

  it("preserves the failure source alongside the response's agent identity", () => {
    expect(parseEvent("response.failed", { source: "harness", response })).toMatchObject({
      type: "response_failed",
      source: "harness",
      response,
    });
  });

  it("does not invent a source when the server omits it", () => {
    const event = parseEvent("response.failed", { response });
    expect(event).toMatchObject({ type: "response_failed", response });
    expect(event).not.toHaveProperty("source");
  });
});

describe("parseEvent — session.input.consumed", () => {
  const envelope = (data: Record<string, unknown>) => ({
    type: "session.input.consumed",
    data: { item_id: "msg_mirror", type: "message", data },
  });

  it("surfaces the web send a native mirror delivered", () => {
    const event = parseEvent(
      "session.input.consumed",
      envelope({ role: "user", content: [], web_stable_id: "a".repeat(32) }),
    );
    expect(event).toMatchObject({ type: "session_input_consumed", webStableId: "a".repeat(32) });
  });

  it.each([undefined, "", 42])("names no send for web_stable_id %s", (webStableId) => {
    const event = parseEvent(
      "session.input.consumed",
      envelope({ role: "user", content: [], web_stable_id: webStableId }),
    );
    expect(event).not.toHaveProperty("webStableId");
  });
});

describe("parseEvent — session.input.sending", () => {
  it.each([
    [true, { received: true, stableId: "a".repeat(32) }],
    [false, {}],
  ])("carries received=%s only when the agent accepted the input", (received, extra) => {
    const data = {
      pending_id: "pending_steer",
      since_ms: 1,
      received,
      ...(received ? { stable_id: "a".repeat(32) } : { stable_id: null }),
    };
    expect(parseEvent("session.input.sending", data)).toEqual({
      type: "session_input_sending",
      pendingId: "pending_steer",
      sinceMs: 1,
      ...extra,
    });
  });

  it("carries the display action and the dismissal by pending id", () => {
    expect(
      parseEvent("session.input.sending", {
        pending_id: "pending_steer",
        since_ms: null,
        can_dismiss: true,
      }),
    ).toEqual({
      type: "session_input_sending",
      pendingId: "pending_steer",
      sinceMs: null,
      canDismiss: true,
    });
    expect(parseEvent("session.input.dismissed", { pending_id: "pending_steer" })).toEqual({
      type: "session_input_dismissed",
      pendingId: "pending_steer",
    });
  });

  it("carries live pending preview fields when present on session.input.sending", () => {
    const content = [{ type: "input_text", text: "from phone" }];
    expect(
      parseEvent("session.input.sending", {
        pending_id: "pending_live",
        since_ms: null,
        stable_id: "b".repeat(32),
        content,
        created_by: "alice@example.com",
        origin: "loop",
      }),
    ).toEqual({
      type: "session_input_sending",
      pendingId: "pending_live",
      sinceMs: null,
      stableId: "b".repeat(32),
      content,
      createdBy: "alice@example.com",
      origin: "loop",
    });

    // Malformed preview block fields drop `content` without losing the lifecycle frame.
    expect(
      parseEvent("session.input.sending", {
        pending_id: "pending_bad",
        since_ms: null,
        content: [{ type: "input_text", text: 123 }],
      }),
    ).toEqual({
      type: "session_input_sending",
      pendingId: "pending_bad",
      sinceMs: null,
    });
  });
});

describe("parseEvent — response.output_text.delta", () => {
  it("parses a plain delta with no streaming identifiers", () => {
    // Ordinary in-process task streaming: only `delta` is present, and
    // the native-scoping fields stay undefined so downstream treats it
    // as response-scoped (not message-scoped) text.
    const ev = parseEvent("response.output_text.delta", { delta: "Hi" });
    expect(ev).toEqual({
      type: "text_delta",
      delta: "Hi",
      messageId: undefined,
      index: undefined,
      final: undefined,
    } satisfies TextDelta);
  });

  it("threads message_id / index / final for claude-native streaming", () => {
    const ev = parseEvent("response.output_text.delta", {
      delta: "Hel",
      message_id: "m1",
      index: 0,
      final: false,
    });
    // All three native fields surface so the store can scope, order, and
    // finalize the in-flight buffer. index 0 and final false must NOT be
    // coerced to undefined (they're meaningful falsy values).
    expect(ev).toEqual({
      type: "text_delta",
      delta: "Hel",
      messageId: "m1",
      index: 0,
      final: false,
    } satisfies TextDelta);
  });

  it("ignores wrong-typed streaming identifiers rather than poisoning the buffer", () => {
    const ev = parseEvent("response.output_text.delta", {
      delta: "x",
      message_id: 7,
      index: "0",
      final: "yes",
    });
    // A malformed field is dropped (left undefined), so the delta still
    // renders as plain text instead of keying a buffer on garbage.
    expect(ev).toEqual({
      type: "text_delta",
      delta: "x",
      messageId: undefined,
      index: undefined,
      final: undefined,
    } satisfies TextDelta);
  });

  it("returns null when delta is not a string", () => {
    expect(parseEvent("response.output_text.delta", { delta: { text: "bad" } })).toBeNull();
  });
});

describe("parseEvent — response.output_item.done (message)", () => {
  it("carries the native preview id finalized by the item", () => {
    const ev = parseEvent("response.output_item.done", {
      message_id: "codex:thread_1:turn_1:agentMessage:item_1",
      item: {
        id: "it_1",
        type: "message",
        response_id: "resp_1",
        content: [{ type: "output_text", text: "done" }],
      },
    });
    expect(ev).toEqual({
      type: "message_done",
      content: [{ type: "output_text", text: "done" }],
      itemId: "it_1",
      responseId: "resp_1",
      messageId: "codex:thread_1:turn_1:agentMessage:item_1",
    } satisfies MessageDone);
  });

  it("carries a known assistant phase and drops an unknown one", () => {
    const item = { id: "it_1", type: "message", response_id: "resp_1", content: [] };
    const known = parseEvent("response.output_item.done", {
      item: { ...item, phase: "final_answer" },
    });
    expect(known).toMatchObject({ type: "message_done", phase: "final_answer" });
    const unknown = parseEvent("response.output_item.done", {
      item: { ...item, phase: "summary" },
    });
    expect(unknown).not.toHaveProperty("phase");
  });
});

describe("parseEvent — response.output_item.done (reasoning)", () => {
  it("parses a persisted reasoning item into reasoning_done", () => {
    // A settled thought mirrored by a native harness (claude-native
    // thinking blocks) or persisted by an SDK turn. Content/summary
    // blocks join with "\n\n", matching the history path
    // (`itemsToBlocks.reasoningToBlock`).
    const ev = parseEvent("response.output_item.done", {
      item: {
        id: "it_1",
        type: "reasoning",
        response_id: "resp_1",
        model: "claude-native-ui",
        summary: [{ type: "summary_text", text: "a summary" }],
        content: [
          { type: "reasoning_text", text: "first thought" },
          { type: "reasoning_text", text: "second thought" },
        ],
      },
    });
    expect(ev).toEqual({
      type: "reasoning_done",
      text: "first thought\n\nsecond thought",
      summary: "a summary",
      itemId: "it_1",
      responseId: "resp_1",
    } satisfies ReasoningDone);
  });

  it("drops a reasoning item with no readable text (redacted)", () => {
    // Redacted reasoning carries only encrypted content — nothing a
    // user could read on any surface, so no dead section is emitted.
    const ev = parseEvent("response.output_item.done", {
      item: {
        id: "it_1",
        type: "reasoning",
        response_id: "resp_1",
        summary: [],
        content: null,
        encrypted_content: "opaque",
      },
    });
    expect(ev).toBeNull();
  });
});

describe("parseEvent — session.superseded", () => {
  it("parses the carrier + redirect target", () => {
    const ev = parseEvent("session.superseded", {
      conversation_id: "conv_old",
      target_conversation_id: "conv_new",
      reason: "clear",
    });
    expect(ev).toEqual({
      type: "session_superseded",
      conversationId: "conv_old",
      targetConversationId: "conv_new",
      reason: "clear",
    } satisfies SessionSupersededEvent);
  });

  it("keeps a rewind reason", () => {
    const ev = parseEvent("session.superseded", {
      conversation_id: "conv_old",
      target_conversation_id: "conv_new",
      reason: "rewind",
    });
    expect(ev).toMatchObject({ type: "session_superseded", reason: "rewind" });
  });

  it("returns null when the target conversation id is missing", () => {
    expect(parseEvent("session.superseded", { conversation_id: "conv_old" })).toBeNull();
  });

  it("returns null when the carrier conversation id is missing", () => {
    expect(parseEvent("session.superseded", { target_conversation_id: "conv_new" })).toBeNull();
  });
});

describe("parseEvent — session.status (blocked_on)", () => {
  function blockedOn(data: Record<string, unknown>): string | undefined {
    const ev = parseEvent("session.status", {
      conversation_id: "conv_a",
      status: "running",
      ...data,
    });
    return (ev as SessionStatusEvent | null)?.blockedOn;
  }

  it("threads the reason so the indicator can name what the agent is parked on", () => {
    expect(blockedOn({ blocked_on: "permission prompt" })).toBe("permission prompt");
  });

  it("leaves it undefined when absent (the session is not parked)", () => {
    expect(blockedOn({})).toBeUndefined();
  });

  it("ignores an empty or non-string reason rather than rendering a blank one", () => {
    expect(blockedOn({ blocked_on: "" })).toBeUndefined();
    expect(blockedOn({ blocked_on: 7 })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_task_count)", () => {
  function bgCount(data: Record<string, unknown>): number | undefined {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status: "idle", ...data });
    return (ev as SessionStatusEvent | null)?.backgroundTaskCount;
  }

  it("threads a positive count so the indicator can show 'N background tasks still running'", () => {
    expect(bgCount({ background_task_count: 3 })).toBe(3);
  });

  it("keeps an explicit 0 (authoritative clear) rather than collapsing it to undefined", () => {
    // A Stop hook reporting zero remaining shells must reach the store as `0`
    // so the sticky tally clears; `undefined` would leave a finished shell's
    // indicator stuck on screen.
    expect(bgCount({ background_task_count: 0 })).toBe(0);
  });

  it("leaves the count undefined when the field is absent (no information)", () => {
    // The PTY-activity `idle` carries no count; absent must stay sticky-safe
    // (undefined), distinct from an authoritative 0.
    expect(bgCount({})).toBeUndefined();
  });

  it("ignores a non-numeric or negative count", () => {
    expect(bgCount({ background_task_count: "2" })).toBeUndefined();
    expect(bgCount({ background_task_count: -1 })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_tasks detail)", () => {
  function bgTasks(data: Record<string, unknown>) {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status: "idle", ...data });
    return (ev as SessionStatusEvent | null)?.backgroundTasks;
  }

  it("threads the per-shell detail so the UI can list the shells", () => {
    expect(
      bgTasks({
        background_task_count: 2,
        background_tasks: [
          {
            id: "a",
            type: "shell",
            status: "running",
            description: "Wait for CI",
            command: "sleep 120",
          },
          { description: "Build check" },
        ],
      }),
    ).toEqual([
      {
        id: "a",
        type: "shell",
        status: "running",
        description: "Wait for CI",
        command: "sleep 120",
      },
      { description: "Build check" },
    ]);
  });

  it("drops non-object entries and entries with no usable string field", () => {
    expect(
      bgTasks({ background_tasks: ["garbage", 5, null, { description: "keep me" }, { id: 42 }] }),
    ).toEqual([{ description: "keep me" }]);
  });

  it("leaves detail undefined when absent, not an array, or empty after filtering", () => {
    expect(bgTasks({})).toBeUndefined();
    expect(bgTasks({ background_tasks: "nope" })).toBeUndefined();
    expect(bgTasks({ background_tasks: [] })).toBeUndefined();
    expect(bgTasks({ background_tasks: ["junk", 1] })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_agents)", () => {
  function agents(status: string, data: Record<string, unknown>) {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status, ...data });
    return (ev as SessionStatusEvent | null)?.backgroundAgents;
  }

  it("names the agents a claude-native waiting edge waits on", () => {
    expect(
      agents("waiting", {
        background_agents: [{ id: "a1", type: "subagent", description: "Audit" }, "junk"],
      }),
    ).toEqual([{ id: "a1", type: "subagent", description: "Audit" }]);
  });

  it("ignores agents on any edge other than waiting", () => {
    expect(agents("running", { background_agents: [{ id: "a1" }] })).toBeUndefined();
    expect(agents("waiting", {})).toBeUndefined();
  });
});

describe("parseEvent — session.mcp_startup", () => {
  it("parses a per-server startup map for the MCP startup band", () => {
    const ev = parseEvent("session.mcp_startup", {
      conversation_id: "conv_a",
      servers: {
        safe: { status: "failed", error: "handshake failed" },
        "storage-console": { status: "starting", error: null },
      },
    });
    expect(ev).toEqual({
      type: "session_mcp_startup",
      conversationId: "conv_a",
      servers: {
        safe: { status: "failed", error: "handshake failed" },
        "storage-console": { status: "starting", error: null },
      },
    });
  });

  it("skips entries with unknown statuses instead of dropping the frame", () => {
    // A partial map still updates the band; a bogus status must not reach
    // the store where it would render an unknown state.
    const ev = parseEvent("session.mcp_startup", {
      conversation_id: "conv_a",
      servers: {
        ok: { status: "ready" },
        bad: { status: "exploded" },
      },
    });
    expect(ev).toEqual({
      type: "session_mcp_startup",
      conversationId: "conv_a",
      servers: { ok: { status: "ready", error: null } },
    });
  });

  it("rejects frames without a conversation id or servers map", () => {
    expect(parseEvent("session.mcp_startup", { servers: {} })).toBeNull();
    expect(
      parseEvent("session.mcp_startup", { conversation_id: "conv_a", servers: "nope" }),
    ).toBeNull();
  });
});

describe("parseEvent — response.output_item.done error level", () => {
  it("lifts level: info onto the error event and omits it otherwise", () => {
    const item = {
      id: "err_1",
      response_id: "resp_1",
      type: "error",
      source: "harness",
      code: "codex_thread_reset",
      message: "Codex started a fresh thread.",
    };
    const info = parseEvent("response.output_item.done", { item: { ...item, level: "info" } });
    expect(info).toMatchObject({
      type: "error",
      error: { code: "codex_thread_reset", level: "info" },
    });
    const plain = parseEvent("response.output_item.done", { item });
    const plainError = plain?.type === "error" ? plain.error : null;
    expect(plainError).not.toBeNull();
    expect(plainError).not.toHaveProperty("level");
  });

  it("keeps a classified item's title, cause and remediation for the live card", () => {
    const message =
      'Pi model error: 404 {"type":"error","error":{"type":"not_found_error",' +
      '"message":"model: anthropic/claude-opus-4-8"}}';
    const item = {
      id: "err_2",
      response_id: "resp_2",
      type: "error",
      source: "execution",
      code: "RuntimeError",
      message,
      title: "Model unavailable",
      cause: message,
      remediation: "Choose a different model with the model picker or /model.",
    };
    const ev = parseEvent("response.output_item.done", { item });
    expect(ev).toMatchObject({
      type: "error",
      source: "execution",
      itemId: "err_2",
      responseId: "resp_2",
      error: {
        code: "RuntimeError",
        message,
        title: "Model unavailable",
        cause: message,
        remediation: item.remediation,
      },
    });
    const error = ev?.type === "error" ? ev.error : null;
    expect(error).not.toHaveProperty("level");
  });
});

describe("parseEvent — response.compaction.in_progress", () => {
  it("threads started_at so the elapsed counter anchors to the true start", () => {
    // The server stamps every re-announcement of a long compaction with the
    // FIRST report's wall-clock time; parse must surface it or the spinner
    // restarts from each event's receive time (and from ~0 after a reload).
    const ev = parseEvent("response.compaction.in_progress", { started_at: 1_700_000_123 });
    expect(ev).toEqual({ type: "compaction_in_progress", startedAtS: 1_700_000_123 });
  });

  it("omits startedAtS when the emitter does not track a start", () => {
    const ev = parseEvent("response.compaction.in_progress", {});
    expect(ev).toEqual({ type: "compaction_in_progress" });
  });
});

describe("parseEvent — response.elicitation_request", () => {
  it("carries a validated parent offer through the block and render layers", () => {
    const event = parseEvent("response.elicitation_request", {
      elicitation_id: "offered",
      params: {
        triage: {
          offer_id: "offer",
          root_session_id: "parent",
          mode: "answer",
          state: "passed",
          note: "请确认",
          recommend: "approve",
        },
      },
    });
    expect(event).toMatchObject({
      triage: {
        offerId: "offer",
        rootSessionId: "parent",
        mode: "answer",
        state: "passed",
        note: "请确认",
        recommend: "approve",
      },
    });
    const malformed = parseEvent("response.elicitation_request", {
      elicitation_id: "offered",
      params: { triage: { state: "offered" } },
    });
    expect(malformed).not.toHaveProperty("triage");
    expect(
      parseEvent("response.elicitation_resolved", {
        elicitation_id: "offered",
        action: "accept",
        reason: "Inside the brief",
        answered_by: { session_id: "parent", title: "Parent review" },
      }),
    ).toMatchObject({
      action: "accept",
      answeredBy: {
        sessionId: "parent",
        title: "Parent review",
        reason: "Inside the brief",
      },
    });
  });
  it("carries the async-card fields off params", () => {
    // The card kind, context, approval ref, tool/cwd and mirrored-source
    // stamp ride on params extras; the renderer reads them from the event,
    // never from the truncated content_preview.
    const ev = parseEvent("response.elicitation_request", {
      type: "response.elicitation_request",
      elicitation_id: "elic_async",
      params: {
        mode: "form",
        message: "Claude has questions",
        requestedSchema: {},
        phase: "async_question",
        policy_name: "claude_async_question",
        async_kind: "question",
        context: "See [r](/abs/report.html)",
        approval_ref: "a1b2c3",
        tool_name: "Bash",
        cwd: "/tmp/ws",
        source: {
          session_id: "conv_child",
          label: "child task",
          agent: "Claude Code",
          host: "mac",
          cwd: "/tmp/ws",
        },
        ask_user_question: {
          questions: [{ question: "?", header: "", options: [], multiSelect: false }],
        },
      },
    });
    expect(ev).toMatchObject({
      type: "elicitation_request",
      asyncKind: "question",
      context: "See [r](/abs/report.html)",
      approvalRef: "a1b2c3",
      toolName: "Bash",
      cwd: "/tmp/ws",
      source: {
        sessionId: "conv_child",
        label: "child task",
        agent: "Claude Code",
        host: "mac",
        cwd: "/tmp/ws",
      },
    });
  });

  it.each([
    ["approval", true, "bound-request", false, "bound-request"],
    ["approval", "true", "bound-request", false, undefined],
    ["approval", true, "", false, undefined],
    ["approval", true, "bound-request", true, undefined],
    ["question", true, "bound-request", false, undefined],
  ])(
    "keeps only a bound, supported guidance capability (%s, %j, %s, %j)",
    (kind, capability, fingerprint, blind, expected) => {
      const event = parseEvent("response.elicitation_request", {
        elicitation_id: "elic_guidance",
        params: {
          async_kind: kind,
          decline_guidance_v1: capability,
          decline_guidance_fingerprint: fingerprint,
          approval_blind: blind,
        },
      });
      expect(event?.type === "elicitation_request" && event.declineGuidanceFingerprint).toBe(
        expected,
      );
      expect(event?.type === "elicitation_request" && event.declineGuidanceStructured).toBe(
        undefined,
      );
    },
  );

  it.each([
    ["approval", true, "bound-request", false, true, true],
    ["approval", true, "bound-request", false, false, undefined],
    ["approval", true, "bound-request", false, "true", undefined],
    ["approval", true, "bound-request", true, true, undefined],
    ["approval", false, "bound-request", false, true, undefined],
    ["approval", true, "", false, true, undefined],
  ])(
    "parses structured guidance flag only on bound non-blind approvals (%s, %j, %s, %j, %j)",
    (kind, capability, fingerprint, blind, structured, expected) => {
      const event = parseEvent("response.elicitation_request", {
        elicitation_id: "elic_guidance",
        params: {
          async_kind: kind,
          decline_guidance_v1: capability,
          decline_guidance_structured: structured,
          decline_guidance_fingerprint: fingerprint,
          approval_blind: blind,
        },
      });
      expect(event?.type === "elicitation_request" && event.declineGuidanceStructured).toBe(
        expected,
      );
    },
  );

  it.each([
    ["approval_blind flag", { approval_blind: true }, false],
    ["raw source-only blind", { approval_advice: { source: "blind" } }, true],
    ["raw status-only blind", { approval_advice: { status: "blind" } }, true],
    [
      "mixed source blind + ready",
      { approval_advice: { source: "blind", status: "ready", note: "Secret note" } },
      false,
    ],
    [
      "mixed mother + status blind",
      { approval_advice: { source: "mother", status: "blind", note: "Secret note" } },
      false,
    ],
  ] as const)(
    "marks approvalBlind and suppresses decline guidance for %s (offered and non-offered)",
    (_label, blindPatch, expectAdviceUndefined) => {
      expect(isBlindApprovalParams(blindPatch)).toBe(true);
      for (const triage of [
        undefined,
        { offer_id: "off-1", root_session_id: "parent", mode: "answer", state: "offered" },
      ]) {
        const event = parseEvent("response.elicitation_request", {
          elicitation_id: "elic_blind_signal",
          params: {
            async_kind: "approval",
            decline_guidance_v1: true,
            decline_guidance_structured: true,
            decline_guidance_fingerprint: "bound-blind-request",
            ...blindPatch,
            ...(triage ? { triage } : {}),
          },
        });
        expect(event?.type).toBe("elicitation_request");
        if (event?.type !== "elicitation_request") continue;
        expect(event.approvalBlind).toBe(true);
        expect(event.declineGuidanceFingerprint).toBeUndefined();
        expect(event.declineGuidanceStructured).toBeUndefined();
        if (expectAdviceUndefined) expect(event.approvalAdvice).toBeUndefined();
      }
    },
  );

  it("preserves decline guidance on non-blind bound approvals", () => {
    expect(isBlindApprovalParams({ approval_advice: { source: "mother", status: "ready" } })).toBe(
      false,
    );
    const event = parseEvent("response.elicitation_request", {
      elicitation_id: "elic_ordinary_bound",
      params: {
        async_kind: "approval",
        decline_guidance_v1: true,
        decline_guidance_structured: true,
        decline_guidance_fingerprint: "bound-ordinary",
        approval_advice: { source: "mother", status: "ready", recommend: "approve" },
      },
    });
    expect(event?.type).toBe("elicitation_request");
    if (event?.type !== "elicitation_request") return;
    expect(event.approvalBlind).toBeUndefined();
    expect(event.declineGuidanceFingerprint).toBe("bound-ordinary");
    expect(event.declineGuidanceStructured).toBe(true);
  });

  it("drops an unknown async kind and a malformed source without dropping the card", () => {
    // An unrecognized kind must not exempt the card from the Send lock, and
    // a source missing its session id has no usable provenance; either way
    // the card itself still renders.
    const ev = parseEvent("response.elicitation_request", {
      elicitation_id: "elic_async_bad",
      params: {
        mode: "form",
        message: "Approval required",
        requestedSchema: {},
        async_kind: "later",
        source: { label: "no-session-id" },
      },
    });
    expect(ev).toMatchObject({
      type: "elicitation_request",
      asyncKind: null,
      source: null,
      context: null,
      toolName: null,
      cwd: null,
    });
  });
});

describe("parseEvent — response.elicitation_resolved", () => {
  it("keeps a parent answer's reason separate from an expiry reason", () => {
    expect(
      parseEvent("response.elicitation_resolved", {
        elicitation_id: "offered",
        action: "decline",
        reason: null,
        answered_by: {
          session_id: "parent",
          title: "Parent review",
          reason: "Outside the assigned workspace",
        },
      }),
    ).toEqual({
      type: "elicitation_resolved",
      elicitationId: "offered",
      action: "decline",
      answeredBy: {
        sessionId: "parent",
        title: "Parent review",
        reason: "Outside the assigned workspace",
      },
    });
  });

  it("keeps the verdict the server delivered", () => {
    // A prompt answered on another surface (native terminal popup, second
    // tab, approve page) resolves with a real verdict. Dropping it here is
    // what forced every such card to the ambiguous "Resolved elsewhere"
    // pill instead of Approved/Rejected.
    const ev = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_1",
      action: "accept",
    });
    expect(ev).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_1",
      action: "accept",
    } satisfies ElicitationResolved);
  });

  it("omits a missing or unknown action rather than inventing one", () => {
    // Tool-result auto-resolves publish no action; a malformed value must
    // not leak through as a fake verdict.
    const noAction = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_2",
    });
    expect(noAction).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_2",
    } satisfies ElicitationResolved);
    const junkAction = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_3",
      action: "explode",
    });
    expect(junkAction).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_3",
    } satisfies ElicitationResolved);
  });

  it("keeps the unanswered reason on a verdict-less clear", () => {
    // The server's deferred clear (hook stopped waiting, nobody answered)
    // says why there is no verdict; dropping it rendered the same
    // "Resolved elsewhere" pill as an answer given on another surface.
    const ev = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_4",
      reason: "unanswered",
    });
    expect(ev).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_4",
      reason: "unanswered",
    } satisfies ElicitationResolved);
    const junkReason = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_5",
      reason: "because",
    });
    expect(junkReason).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_5",
    } satisfies ElicitationResolved);
    // A verdict and a no-verdict reason are exclusive: the verdict wins.
    const both = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_6",
      action: "decline",
      reason: "unanswered",
    });
    expect(both).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_6",
      action: "decline",
    } satisfies ElicitationResolved);
  });

  it("keeps the timed_out reason on a verdict-less clear", () => {
    // The deadline stop clears the prompt without a verdict and says
    // why. Losing the reason here would strand the card on the generic
    // "Resolved elsewhere" pill instead of hiding it for the notice.
    const ev = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_7",
      reason: "timed_out",
    });
    expect(ev).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_7",
      reason: "timed_out",
    } satisfies ElicitationResolved);
  });
});

describe("parseEvent — artifact.open_request", () => {
  it("maps the agent panel-open request with its base", () => {
    // The runner's open_in_panel tool asks the web UI to show a file; the
    // event carries path + base only (never a URL), so the consumer mints its
    // own link. Dropping the event here would make the tool a silent no-op.
    expect(
      parseEvent("artifact.open_request", {
        path: "reports/index.html",
        base: "workspace",
      }),
    ).toEqual({
      type: "artifact_open_request",
      path: "reports/index.html",
      base: "workspace",
    });
    expect(
      parseEvent("artifact.open_request", {
        path: "/opt/work/report.html",
        base: "host",
      }),
    ).toEqual({
      type: "artifact_open_request",
      path: "/opt/work/report.html",
      base: "host",
    });
  });

  it("rejects a request without a usable path", () => {
    expect(parseEvent("artifact.open_request", {})).toBeNull();
    expect(parseEvent("artifact.open_request", { path: "" })).toBeNull();
    expect(parseEvent("artifact.open_request", { path: 7 })).toBeNull();
  });
});
