import { useEffect, useState } from "react";
import { authenticatedFetch } from "./identity";
import { interfaceText } from "./interfaceText";
import { MODEL_CONNECTIONS_CHANGED, type ModelConnection } from "./modelConnectionsApi";
import { apiErrorFromResponse } from "./sessionsApi";
import type { ReviewerDecision } from "./permissionReview";

export {
  formatReviewerSeconds,
  parsePermissionReviewRecord,
  reviewerDecisionText,
  type PermissionReviewBinding,
  type PermissionReviewRecord,
  type ReviewerDecision,
} from "./permissionReview";

export const PERMISSION_REVIEWER_CHANGED_EVENT = "omnigent:permission-reviewer-changed";

export type ReviewerEffort = "default" | "off" | "low" | "medium" | "high";
export type ReviewerStatusCode =
  "ready" | "not_configured" | "provider_unavailable" | "key_rejected";

export interface PermissionReviewerSettings {
  enabled: boolean;
  connection: string;
  row: string;
  model: string;
  fallback_row: string;
  fallback_model: string;
  effort: ReviewerEffort;
  policy: string;
}

export interface PermissionReviewerResponse extends PermissionReviewerSettings {
  resolved_model: string | null;
  resolved_fallback_model: string | null;
  default_policy: string;
  default_policy_version: string;
  prompt_digest: string;
  status: ReviewerStatusCode;
  status_label: string;
  providers: ModelConnection[];
}

export interface PermissionReviewerTestRequest {
  connection?: string;
  row?: string;
  model?: string;
  fallback_row?: string;
  fallback_model?: string;
  effort?: ReviewerEffort;
  policy?: string;
}

export interface PermissionReviewerTestResponse {
  ok: boolean;
  decision: ReviewerDecision;
  reason: string;
  model: string | null;
  latency_ms: number;
  prompt_digest: string;
  status: ReviewerStatusCode;
  status_label: string;
  error_kind: string | null;
}

export const defaultPermissionReviewerSettings: PermissionReviewerSettings = {
  enabled: false,
  connection: "",
  row: "",
  model: "",
  fallback_row: "",
  fallback_model: "",
  effort: "default",
  policy: "",
};

async function reviewerRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(path, init);
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json() as Promise<T>;
}

// A partial body (an older server or a stubbed route) reads as an unconfigured reviewer.
function completeReviewerResponse(
  raw: Partial<PermissionReviewerResponse>,
): PermissionReviewerResponse {
  const text = (value: unknown) => (typeof value === "string" ? value : "");
  return {
    ...raw,
    enabled: raw.enabled === true,
    connection: text(raw.connection),
    row: text(raw.row),
    model: text(raw.model),
    fallback_row: text(raw.fallback_row),
    fallback_model: text(raw.fallback_model),
    effort: raw.effort ?? "default",
    policy: text(raw.policy),
    resolved_model: raw.resolved_model ?? null,
    resolved_fallback_model: raw.resolved_fallback_model ?? null,
    default_policy: text(raw.default_policy),
    default_policy_version: text(raw.default_policy_version),
    prompt_digest: text(raw.prompt_digest),
    status: raw.status ?? "not_configured",
    status_label: text(raw.status_label),
    providers: Array.isArray(raw.providers) ? raw.providers : [],
  };
}

export async function getPermissionReviewerSettings(): Promise<PermissionReviewerResponse> {
  const raw = await reviewerRequest<Partial<PermissionReviewerResponse>>(
    "/v1/me/permission-reviewer",
    { cache: "no-store" },
  );
  return completeReviewerResponse(raw);
}

export async function savePermissionReviewerSettings(
  settings: PermissionReviewerSettings,
): Promise<PermissionReviewerResponse> {
  const saved = await reviewerRequest<PermissionReviewerResponse>("/v1/me/permission-reviewer", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(settings),
  });
  if (typeof window !== "undefined") {
    window.dispatchEvent(new Event(PERMISSION_REVIEWER_CHANGED_EVENT));
    window.dispatchEvent(new Event(MODEL_CONNECTIONS_CHANGED));
  }
  return saved;
}

export function testPermissionReviewer(
  draft?: PermissionReviewerTestRequest,
): Promise<PermissionReviewerTestResponse> {
  return reviewerRequest<PermissionReviewerTestResponse>("/v1/me/permission-reviewer/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(draft ?? {}),
  });
}

export function reviewerStatusText(status: ReviewerStatusCode): string {
  switch (status) {
    case "ready":
      return interfaceText("reviewerStatusReady");
    case "provider_unavailable":
      return interfaceText("reviewerStatusProviderUnavailable");
    case "key_rejected":
      return interfaceText("reviewerStatusKeyRejected");
    default:
      return interfaceText("reviewerStatusUnconfigured");
  }
}

/** Compact reviewer line shown under an Omni-auto option in the session permission menu. */
export function reviewerMenuSummaryText(
  response: PermissionReviewerResponse | null | undefined,
): string {
  if (!response) return interfaceText("reviewerMenuUnconfigured");
  if (response.status === "not_configured") {
    return interfaceText("reviewerMenuUnconfigured");
  }
  if (!response.enabled) {
    return interfaceText("reviewerMenuOff");
  }
  if (response.status === "provider_unavailable") {
    return interfaceText("reviewerMenuProviderUnavailable");
  }
  if (response.status === "key_rejected") {
    return interfaceText("reviewerMenuKeyRejected");
  }
  const provider = response.providers.find((entry) => entry.name === response.connection);
  const providerLabel = provider?.display_name || response.connection;
  const row = provider?.models.find((item) => item.key === response.row);
  const modelLabel = row?.display_name || response.resolved_model || response.model || response.row;
  if (!providerLabel || !modelLabel) return interfaceText("reviewerMenuUnconfigured");
  return interfaceText("reviewerMenuSummary", {
    provider: providerLabel,
    model: modelLabel,
  });
}

/** Live summary of the current user's auto-reviewer status (used by the permission menu). */
export function usePermissionReviewerSummary(enabled = true): {
  data: PermissionReviewerResponse | undefined;
} {
  const [data, setData] = useState<PermissionReviewerResponse | undefined>(undefined);

  useEffect(() => {
    if (!enabled) return;
    let active = true;
    const load = () => {
      void getPermissionReviewerSettings()
        .then((next) => {
          if (active) setData(next);
        })
        .catch(() => {
          // Non-fatal: the menu still works and offers the Settings link.
        });
    };
    load();
    if (typeof window === "undefined") {
      return () => {
        active = false;
      };
    }
    window.addEventListener(PERMISSION_REVIEWER_CHANGED_EVENT, load);
    window.addEventListener(MODEL_CONNECTIONS_CHANGED, load);
    return () => {
      active = false;
      window.removeEventListener(PERMISSION_REVIEWER_CHANGED_EVENT, load);
      window.removeEventListener(MODEL_CONNECTIONS_CHANGED, load);
    };
  }, [enabled]);

  return { data: enabled ? data : undefined };
}
