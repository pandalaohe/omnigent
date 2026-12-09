import { interfaceText } from "./interfaceText";

export type ReviewerDecision = "allow" | "block" | "ask" | "unavailable";

export interface PermissionReviewBinding {
  callId: string | null;
  tierRevision: number | null;
  elicitationId: string | null;
  stepId: string | null;
}

export interface PermissionReviewRecord {
  binding: PermissionReviewBinding;
  tool?: string;
  decision: ReviewerDecision;
  reason: string;
  model: string | null;
  latencyMs: number;
  promptDigest: string;
}

export function reviewerDecisionText(decision: ReviewerDecision): string {
  switch (decision) {
    case "allow":
      return interfaceText("reviewerDecisionAllow");
    case "block":
      return interfaceText("reviewerDecisionBlock");
    case "ask":
      return interfaceText("reviewerDecisionAsk");
    default:
      return interfaceText("reviewerDecisionUnavailable");
  }
}

export function formatReviewerSeconds(latencyMs: number): string {
  if (!Number.isFinite(latencyMs) || latencyMs < 0) return "0.0";
  return (latencyMs / 1000).toFixed(1);
}

/** Parse wire permission review object (SSE event or session item read field). */
export function parsePermissionReviewRecord(raw: unknown): PermissionReviewRecord | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  const decision = rec.decision;
  if (
    decision !== "allow" &&
    decision !== "block" &&
    decision !== "ask" &&
    decision !== "unavailable"
  ) {
    return null;
  }
  const bindingRaw =
    rec.binding && typeof rec.binding === "object" && !Array.isArray(rec.binding)
      ? (rec.binding as Record<string, unknown>)
      : {};
  const callId =
    typeof bindingRaw.call_id === "string" && bindingRaw.call_id ? bindingRaw.call_id : null;
  const tierRevision =
    typeof bindingRaw.tier_revision === "number" && Number.isInteger(bindingRaw.tier_revision)
      ? bindingRaw.tier_revision
      : null;
  const elicitationId =
    typeof bindingRaw.elicitation_id === "string" && bindingRaw.elicitation_id
      ? bindingRaw.elicitation_id
      : null;
  const stepId =
    typeof bindingRaw.step_id === "string" && bindingRaw.step_id ? bindingRaw.step_id : null;
  const latencyMs =
    typeof rec.latency_ms === "number" && Number.isFinite(rec.latency_ms) && rec.latency_ms >= 0
      ? Math.round(rec.latency_ms)
      : 0;
  return {
    binding: { callId, tierRevision, elicitationId, stepId },
    ...(typeof rec.tool === "string" ? { tool: rec.tool } : {}),
    decision,
    reason: typeof rec.reason === "string" ? rec.reason : "",
    model: typeof rec.model === "string" && rec.model ? rec.model : null,
    latencyMs,
    promptDigest: typeof rec.prompt_digest === "string" ? rec.prompt_digest : "",
  };
}
