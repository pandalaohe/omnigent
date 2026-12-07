import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseEvent } from "./sse";
import { BlockStream } from "./blockStream";
import { itemsToBlocks } from "./itemsToBlocks";
import { buildBubbles, createBubbleCache } from "./renderItems";
import type { FunctionCallItem, FunctionCallOutputItem } from "./conversationItems";
import { ToolCard } from "@/components/blocks/ToolCard";
import { ApprovalCard } from "@/components/blocks/ApprovalCard";
import { effectivePermissionOptions, type AgentControlsSnapshot } from "./agentControlsApi";
import { collectInboxItems } from "./inbox";
import { PI_PERMISSION_TIERS } from "./nativeHarnessModes";
import { TooltipProvider } from "@/components/ui/tooltip";
import { MemoryRouter } from "react-router-dom";

function renderWithProviders(node: React.ReactElement) {
  return render(
    <MemoryRouter>
      <TooltipProvider>{node}</TooltipProvider>
    </MemoryRouter>,
  );
}

describe("permission.review SSE, reload hydration, tool marks, and approval card note", () => {
  afterEach(() => {
    cleanup();
  });

  it("parses permission.review SSE events and attaches distinct marks to same-name tool calls", () => {
    const reviewA = parseEvent("permission.review", {
      type: "permission.review",
      conversation_id: "conv_1",
      binding: { call_id: "call_1", tier_revision: 2, elicitation_id: null, step_id: null },
      tool: "bash",
      decision: "allow",
      reason: "Temporary directory cleanup inside worktree.",
      model: "ark-seed-2.0-mini-nothink",
      latency_ms: 880,
      prompt_digest: "deadbeef",
    });
    expect(reviewA?.type).toBe("permission_review");

    const callA = parseEvent("response.output_item.done", {
      type: "response.output_item.done",
      response_id: "resp_1",
      item: {
        id: "item_1",
        type: "function_call",
        name: "bash",
        call_id: "call_1",
        arguments: '{"command":"rm -rf tmp/pytest-runs"}',
        status: "completed",
      },
    });
    const callB = parseEvent("response.output_item.done", {
      type: "response.output_item.done",
      response_id: "resp_1",
      item: {
        id: "item_2",
        type: "function_call",
        name: "bash",
        call_id: "call_2",
        arguments: '{"command":"git push --force origin main"}',
        status: "completed",
      },
    });
    const reviewB = parseEvent("permission.review", {
      type: "permission.review",
      conversation_id: "conv_1",
      binding: { call_id: "call_2", tier_revision: 2, elicitation_id: null, step_id: null },
      tool: "bash",
      decision: "block",
      reason: "Force push rewrites shared history.",
      model: "ark-seed-2.0-mini-nothink",
      latency_ms: 950,
      prompt_digest: "deadbeef",
    });
    // reviewA arrives BEFORE callA, reviewB arrives AFTER callB.
    const events = [reviewA, callA, callB, reviewB].filter((e): e is NonNullable<typeof e> =>
      Boolean(e),
    );
    const blocks = new BlockStream().reduceSync(events);
    const bubbles = buildBubbles(blocks, null);
    expect(bubbles).toHaveLength(1);
    const assistant = bubbles[0];
    expect(assistant?.kind).toBe("assistant");
    if (assistant?.kind !== "assistant") return;
    const tools = assistant.items.filter((item) => item.kind === "tool");
    expect(tools).toHaveLength(2);
    expect(tools[0]?.execution.callId).toBe("call_1");
    expect(tools[0]?.permissionReview?.decision).toBe("allow");
    expect(tools[0]?.permissionReview?.latencyMs).toBe(880);
    expect(tools[1]?.execution.callId).toBe("call_2");
    expect(tools[1]?.permissionReview?.decision).toBe("block");
    expect(tools[1]?.permissionReview?.reason).toBe("Force push rewrites shared history.");
  });

  it("preserves distinct per-call reviewer marks for two same-name calls after reload", () => {
    const items: (FunctionCallItem | FunctionCallOutputItem)[] = [
      {
        id: "item_1",
        type: "function_call",
        status: "completed",
        response_id: "resp_reload",
        name: "bash",
        call_id: "call_allow",
        arguments: '{"command":"rm -rf tmp/build"}',
        permission_review: {
          binding: { call_id: "call_allow", tier_revision: 1, elicitation_id: null, step_id: null },
          decision: "allow",
          reason: "Build cache cleanup.",
          model: "ark-seed-2.0-mini-nothink",
          latency_ms: 900,
          prompt_digest: "abc",
        },
      },
      {
        id: "item_1_out",
        type: "function_call_output",
        status: "completed",
        response_id: "resp_reload",
        call_id: "call_allow",
        output: "ok",
      },
      {
        id: "item_2",
        type: "function_call",
        status: "completed",
        response_id: "resp_reload",
        name: "bash",
        call_id: "call_block",
        arguments: '{"command":"git push --force origin main"}',
        permission_review: {
          binding: { call_id: "call_block", tier_revision: 1, elicitation_id: null, step_id: null },
          decision: "block",
          reason: "Force push to main is blocked.",
          model: "ark-seed-2.0-mini-nothink",
          latency_ms: 820,
          prompt_digest: "abc",
        },
      },
      {
        id: "item_2_out",
        type: "function_call_output",
        status: "completed",
        response_id: "resp_reload",
        call_id: "call_block",
        output: "Auto reviewer blocked this call.",
      },
      {
        id: "item_3",
        type: "function_call",
        status: "completed",
        response_id: "resp_reload",
        name: "bash",
        call_id: "call_plain",
        arguments: '{"command":"ls -la"}',
      },
    ];

    const bubbles = buildBubbles(itemsToBlocks(items), null);
    expect(bubbles).toHaveLength(1);
    const assistant = bubbles[0];
    if (assistant?.kind !== "assistant") throw new Error("expected assistant bubble");
    const tools = assistant.items.filter((item) => item.kind === "tool");
    expect(tools).toHaveLength(3);
    expect(tools[0]?.permissionReview?.decision).toBe("allow");
    expect(tools[1]?.permissionReview?.decision).toBe("block");
    expect(tools[2]?.permissionReview).toBeUndefined();
  });

  it("renders all five reviewer mark variants on ToolCard and expands the reviewer detail", () => {
    const cases = [
      {
        decision: "allow" as const,
        reason: "Own worktree cleanup.",
        latencyMs: 900,
        expectedText: "Reviewer allowed · 0.9s",
        expectedKind: "allow",
      },
      {
        decision: "block" as const,
        reason: "Force push rejected.",
        latencyMs: 800,
        expectedText: "Reviewer blocked",
        expectedKind: "block",
      },
      {
        decision: "ask" as const,
        reason: "Needs explicit confirmation.",
        latencyMs: 700,
        expectedText: "Reviewer asked",
        expectedKind: "ask",
      },
      {
        decision: "unavailable" as const,
        reason: "Auto reviewer timed out; asking for approval.",
        latencyMs: 7000,
        expectedText: "Reviewer unavailable · handed to you",
        expectedKind: "unavailable",
      },
      {
        decision: "unavailable" as const,
        reason: "Auto reviewer circuit breaker tripped; asking for approval.",
        latencyMs: 12,
        expectedText: "Blocked 3× · handed to you",
        expectedKind: "breaker",
      },
    ];

    for (const c of cases) {
      cleanup();
      renderWithProviders(
        <ToolCard
          name="bash"
          arguments={{ command: "rm -rf tmp/test" }}
          output="done"
          state="output-available"
          permissionReview={{
            binding: { callId: "call_x", tierRevision: 1, elicitationId: null, stepId: null },
            decision: c.decision,
            reason: c.reason,
            model: "ark-seed-2.0-mini-nothink",
            latencyMs: c.latencyMs,
            promptDigest: "digest",
          }}
        />,
      );
      const mark = screen.getByTestId("tool-permission-review-mark");
      expect(mark).toHaveTextContent(c.expectedText);
      expect(mark).toHaveAttribute("data-review-kind", c.expectedKind);

      // Expand the tool card to verify reason & model detail.
      fireEvent.click(mark);
      const detail = screen.getByTestId("tool-permission-review-detail");
      expect(detail).toHaveTextContent(c.reason);
      expect(detail).toHaveTextContent("ark-seed-2.0-mini-nothink");
    }
  });

  it("parses reviewer_reason on elicitation_request and displays it on ApprovalCard", () => {
    const parsed = parseEvent("response.elicitation_request", {
      type: "response.elicitation_request",
      elicitation_id: "el_1",
      params: {
        mode: "form",
        message: "Approve this tool call once?",
        phase: "permission_tier",
        policy_name: "permission_tier_once",
        content_preview: '{"command":"git push origin --delete feature/old"}',
        reviewer_reason: "Deletes an unmerged remote branch not mentioned in the task.",
      },
    });
    expect(parsed?.type).toBe("elicitation_request");
    if (parsed?.type !== "elicitation_request") return;
    expect(parsed.reviewerReason).toBe(
      "Deletes an unmerged remote branch not mentioned in the task.",
    );

    renderWithProviders(
      <ApprovalCard
        elicitationId="el_1"
        message="Approve this tool call once?"
        phase="permission_tier"
        policyName="permission_tier_once"
        contentPreview='{"command":"git push origin --delete feature/old"}'
        requestedSchema={{}}
        status="pending"
        response={null}
        reviewerReason={parsed.reviewerReason}
        onSubmit={vi.fn()}
      />,
    );
    expect(screen.getByTestId("approval-card-reviewer-reason")).toHaveTextContent(
      "Reviewer note: Deletes an unmerged remote branch not mentioned in the task.",
    );
  });

  it("isolates reused callIds across turns and never lets a later verdict overwrite an earlier hydrated card", () => {
    const hydratedTurn1 = itemsToBlocks([
      {
        id: "item_t1",
        type: "function_call",
        status: "completed",
        response_id: "resp_1",
        name: "bash",
        call_id: "shared_call",
        arguments: '{"command":"rm -rf tmp/a"}',
        permission_review: {
          binding: {
            call_id: "shared_call",
            tier_revision: 1,
            elicitation_id: null,
            step_id: null,
          },
          decision: "allow",
          reason: "Turn 1 safe cleanup.",
          model: "ark-seed-2.0-mini-nothink",
          latency_ms: 400,
          prompt_digest: "p1",
        },
      },
      {
        id: "item_t1_out",
        type: "function_call_output",
        status: "completed",
        response_id: "resp_1",
        call_id: "shared_call",
        output: "ok",
      },
    ]);

    const liveTurn2 = new BlockStream().reduceSync(
      [
        parseEvent("response.created", {
          type: "response.created",
          response: { id: "resp_2", status: "in_progress" },
        }),
        parseEvent("response.output_item.done", {
          type: "response.output_item.done",
          response_id: "resp_2",
          item: {
            id: "item_t2",
            type: "function_call",
            name: "bash",
            call_id: "shared_call",
            arguments: '{"command":"git push --force origin main"}',
            status: "completed",
          },
        }),
        parseEvent("permission.review", {
          type: "permission.review",
          conversation_id: "conv_1",
          response_id: "resp_2",
          binding: {
            call_id: "shared_call",
            tier_revision: 1,
            elicitation_id: null,
            step_id: null,
          },
          tool: "bash",
          decision: "block",
          reason: "Turn 2 force push blocked.",
          model: "ark-seed-2.0-mini-nothink",
          latency_ms: 820,
          prompt_digest: "p2",
        }),
      ].filter((e): e is NonNullable<typeof e> => Boolean(e)),
    );

    const userBetween = itemsToBlocks([
      {
        id: "msg_u2",
        type: "message",
        role: "user",
        status: "completed",
        response_id: "resp_2",
        content: [{ type: "input_text", text: "Now push it" }],
      },
    ]);

    const bubbles = buildBubbles([...hydratedTurn1, ...userBetween, ...liveTurn2], null);
    const assistants = bubbles.filter(
      (b): b is Extract<typeof b, { kind: "assistant" }> => b.kind === "assistant",
    );
    expect(assistants).toHaveLength(2);
    const turn1Tool = assistants[0]!.items.find((i) => i.kind === "tool");
    const turn2Tool = assistants[1]!.items.find((i) => i.kind === "tool");
    expect(turn1Tool?.kind === "tool" && turn1Tool.permissionReview?.decision).toBe("allow");
    expect(turn1Tool?.kind === "tool" && turn1Tool.permissionReview?.reason).toBe(
      "Turn 1 safe cleanup.",
    );
    expect(turn2Tool?.kind === "tool" && turn2Tool.permissionReview?.decision).toBe("block");
    expect(turn2Tool?.kind === "tool" && turn2Tool.permissionReview?.reason).toBe(
      "Turn 2 force push blocked.",
    );
  });

  it("localizes built-in Pi permission options from populated agent-controls while keeping server metadata", () => {
    const snapshot: AgentControlsSnapshot = {
      version: 1,
      unreadable: false,
      warnings: [],
      document: { version: 1 },
      tiers: {},
      agents: {
        "pi-native": {
          harness: "pi-native",
          customized: false,
          supports_composite: true,
          composite_relabel_only: false,
          known_modes: [],
          entries: [
            {
              id: "plan",
              label: "Plan",
              description: "Read-only",
              concept: "read-only",
              contexts: ["create", "default"],
              mode: "plan",
              launch_args: null,
              base: null,
              answerer: "user",
              live_switch: true,
              source: "builtin",
              hidden: false,
              stance: "read",
              marks: [],
              default_mode: "plan",
              default_launch_args: null,
              recipe_digest: null,
              failure: null,
            },
            {
              id: "auto",
              label: "Omni auto",
              description: "Auto reviewer",
              concept: "omni-automatic",
              contexts: ["create", "default"],
              mode: "auto",
              launch_args: null,
              base: null,
              answerer: "rules",
              live_switch: true,
              source: "builtin",
              hidden: false,
              stance: "auto",
              marks: [],
              default_mode: "auto",
              default_launch_args: null,
              recipe_digest: null,
              failure: null,
            },
            {
              id: "full",
              label: "Full access",
              description: "Unrestricted",
              concept: "full-access",
              contexts: ["create", "default"],
              mode: "full",
              launch_args: null,
              base: null,
              answerer: "user",
              live_switch: true,
              source: "builtin",
              hidden: false,
              stance: "full",
              marks: [],
              default_mode: "full",
              default_launch_args: null,
              recipe_digest: null,
              failure: null,
            },
          ],
        },
      },
    };

    const options = effectivePermissionOptions(
      "pi-native",
      snapshot,
      PI_PERMISSION_TIERS,
      "create",
    );
    // Built-in server "Omni auto" uses the localized PI_PERMISSION_TIERS label ("Auto" in en)
    // while keeping server-provided ids and omni-automatic concept.
    expect(options.map((o) => [o.value, o.label, o.concept])).toEqual([
      ["plan", PI_PERMISSION_TIERS[0]!.label, "read-only"],
      ["auto", PI_PERMISSION_TIERS[1]!.label, "omni-automatic"],
      ["full", PI_PERMISSION_TIERS[2]!.label, "full-access"],
    ]);
  });

  it("preserves reviewerReason when collecting Inbox approval items", () => {
    const inbox = collectInboxItems([
      {
        row: {
          id: "conv_inbox",
          title: "Pi session",
          updated_at: 100,
          created_at: 100,
          object: "conversation",
          archived: false,
          pending_approval_ids: ["el_inbox_1"],
        } as unknown as Parameters<typeof collectInboxItems>[0][number]["row"],
        pendingElicitations: [
          {
            type: "response.elicitation_request",
            elicitation_id: "el_inbox_1",
            params: {
              message: "Run `rm -rf /opt/work/other`?",
              reviewer_reason: "Targets a directory outside the workspace.",
            },
          },
        ],
      },
    ]);
    expect(inbox).toHaveLength(1);
    expect(inbox[0]?.elicitation.reviewerReason).toBe("Targets a directory outside the workspace.");
  });

  it("attaches live Pi permission.review without response_id even when session.status set another responseId", () => {
    const events = [
      parseEvent("session.status", {
        conversation_id: "conv_pi",
        status: "running",
        response_id: "status_rid",
      }),
      parseEvent("permission.review", {
        type: "permission.review",
        conversation_id: "conv_pi",
        binding: { call_id: "call_pi_live", tier_revision: 2, elicitation_id: null, step_id: null },
        tool: "bash",
        decision: "allow",
        reason: "Temp dir cleanup inside worktree.",
        model: "ark-seed-2.0-mini-nothink",
        latency_ms: 610,
        prompt_digest: "p_live",
      }),
      parseEvent("response.output_item.done", {
        type: "response.output_item.done",
        response_id: "tool_rid",
        item: {
          id: "item_pi_1",
          type: "function_call",
          name: "bash",
          call_id: "call_pi_live",
          arguments: '{"command":"rm -rf tmp/build"}',
          status: "completed",
        },
      }),
    ].filter((e): e is NonNullable<typeof e> => Boolean(e));

    const blocks = new BlockStream().reduceSync(events);
    const bubbles = buildBubbles(blocks, null);
    const assistant = bubbles.find((b) => b.kind === "assistant");
    expect(assistant?.kind).toBe("assistant");
    if (assistant?.kind !== "assistant") return;
    const tool = assistant.items.find((i) => i.kind === "tool");
    expect(tool?.kind === "tool" && tool.permissionReview?.decision).toBe("allow");
    expect(tool?.kind === "tool" && tool.permissionReview?.latencyMs).toBe(610);
  });

  it("invalidates BubbleCache prefix when an appended reused callId makes an earlier unscoped verdict ambiguous", () => {
    const cache = createBubbleCache();
    const turn1 = new BlockStream().reduceSync(
      [
        parseEvent("permission.review", {
          type: "permission.review",
          conversation_id: "conv_cache",
          binding: { call_id: "dup_call", tier_revision: 1, elicitation_id: null, step_id: null },
          tool: "bash",
          decision: "allow",
          reason: "Unscoped verdict.",
          model: "ark-seed-2.0-mini-nothink",
          latency_ms: 420,
          prompt_digest: "d1",
        }),
        parseEvent("response.output_item.done", {
          type: "response.output_item.done",
          response_id: "resp_1",
          item: {
            id: "fc_1",
            type: "function_call",
            name: "bash",
            call_id: "dup_call",
            arguments: '{"command":"rm -rf tmp/one"}',
            status: "completed",
          },
        }),
      ].filter((e): e is NonNullable<typeof e> => Boolean(e)),
    );

    const firstPass = buildBubbles(turn1, null, cache);
    const firstAssistant = firstPass.find((b) => b.kind === "assistant");
    expect(firstAssistant?.kind).toBe("assistant");
    if (firstAssistant?.kind === "assistant") {
      const tool1 = firstAssistant.items.find((i) => i.kind === "tool");
      expect(tool1?.kind === "tool" && tool1.permissionReview?.decision).toBe("allow");
    }

    const userBetween = itemsToBlocks([
      {
        id: "msg_u_cache",
        type: "message",
        role: "user",
        status: "completed",
        response_id: "resp_2",
        content: [{ type: "input_text", text: "Second turn" }],
      },
    ]);
    const turn2 = new BlockStream().reduceSync(
      [
        parseEvent("response.output_item.done", {
          type: "response.output_item.done",
          response_id: "resp_2",
          item: {
            id: "fc_2",
            type: "function_call",
            name: "bash",
            call_id: "dup_call",
            arguments: '{"command":"rm -rf tmp/two"}',
            status: "completed",
          },
        }),
      ].filter((e): e is NonNullable<typeof e> => Boolean(e)),
    );

    const secondPass = buildBubbles([...turn1, ...userBetween, ...turn2], null, cache);
    const assistants = secondPass.filter(
      (b): b is Extract<typeof b, { kind: "assistant" }> => b.kind === "assistant",
    );
    expect(assistants).toHaveLength(2);
    const t1 = assistants[0]!.items.find((i) => i.kind === "tool");
    const t2 = assistants[1]!.items.find((i) => i.kind === "tool");
    expect(t1?.kind === "tool" && t1.permissionReview).toBeUndefined();
    expect(t2?.kind === "tool" && t2.permissionReview).toBeUndefined();
  });
});
