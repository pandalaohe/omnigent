import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseEvent } from "./sse";
import { BlockStream } from "./blockStream";
import { itemsToBlocks } from "./itemsToBlocks";
import { buildBubbles } from "./renderItems";
import type { FunctionCallItem, FunctionCallOutputItem } from "./conversationItems";
import { ToolCard } from "@/components/blocks/ToolCard";
import { ApprovalCard } from "@/components/blocks/ApprovalCard";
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
});
