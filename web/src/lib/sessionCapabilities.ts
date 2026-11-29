/** UI-only session capability gates, derived from the live session snapshot. */
import { effortLevelsFor } from "./modelEffortOptions";
import { isAcpHarness } from "./agentLabels";
import type { NativeModelOption } from "./types";

export const SANDBOX_SWITCH_HOST_UNSUPPORTED =
  "Switching hosts is not supported for this sandbox session yet.";
export const SESSION_ACTIONS_LOADING = "Checking session capabilities…";
export const SESSION_ACTIONS_UNAVAILABLE =
  "Unable to check session capabilities. Reload to try again.";
export const PERMISSION_TIER_BLOCKED = "Permission switching needs recovery. Restart the session.";

/** The server owns both the switch capability and the confirmed revision. */
export function permissionTierSwitchDisabledReason(
  session:
    | {
        permissionTier?: string | null;
        permissionTierRevision?: number | null;
        permissionTierState?: "ready" | "switching" | "blocked" | null;
        permissionTiersCapability?: boolean;
        status?: string;
        activeResponseId?: string | null;
        queuedItems?: readonly unknown[];
        pendingInputs?: readonly unknown[];
        pendingElicitations?: readonly unknown[];
      }
    | null
    | undefined,
): string | undefined {
  if (session?.permissionTierState === "blocked") return PERMISSION_TIER_BLOCKED;
  if (session?.permissionTierState === "switching") return "Switching permissions. Please wait.";
  if (
    !session?.permissionTiersCapability ||
    session.permissionTierState !== "ready" ||
    session.permissionTierRevision == null
  )
    return "Permission switching is not yet confirmed for this session.";
  if (
    session.status !== "idle" ||
    session.activeResponseId ||
    session.queuedItems?.length ||
    session.pendingInputs?.length ||
    session.pendingElicitations?.length
  )
    return "Wait until the session is idle and pending approvals are resolved to switch permissions.";
  return undefined;
}

export interface SessionActionSource {
  labels?: Record<string, string | null> | null;
  /** Session snapshot shape. */
  hostId?: string | null;
  /** Sidebar ConversationSummary wire shape. */
  host_id?: string | null;
}

export function sessionActionRestrictions(
  session: SessionActionSource | null | undefined,
  host?: { sandbox_provider?: string | null },
): { switchHostDisabledReason?: string } {
  // The embedded deployment derives this marker regardless of provider. It is
  // distinct from core `host_type: managed` launches.
  const managedSource = session?.labels?.["omnigent.host_type"] === "managed";
  return {
    switchHostDisabledReason:
      managedSource || host?.sandbox_provider ? SANDBOX_SWITCH_HOST_UNSUPPORTED : undefined,
  };
}

const CLAUDE_NATIVE_WRAPPER = "claude-code-native-ui";
const CODEX_NATIVE_WRAPPER = "codex-native-ui";
const PI_NATIVE_WRAPPER = "pi-native-ui";
const DEVIN_NATIVE_WRAPPER = "devin-native-ui";

export function isSdkHarnessSession(
  session:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        inferenceConfigured?: boolean;
      }
    | null
    | undefined,
): boolean {
  return (
    !session?.inferenceConfigured &&
    session?.labels?.["omnigent.wrapper"] == null &&
    (session?.harness === "claude-sdk" || session?.harness === "codex")
  );
}

/** A Codex SDK override can be cleared even when its model has no effort ladder. */
export function supportsSdkEffortReset(
  session:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        inferenceConfigured?: boolean;
        parentSessionId?: string | null;
      }
    | null
    | undefined,
  effortFamily: string | null,
): boolean {
  return (
    effortFamily === "codex-native" &&
    isSdkHarnessSession(session) &&
    session?.parentSessionId == null &&
    session?.labels?.["omnigent.closed"] !== "true"
  );
}

// Reasoning-effort ladder per server ``EffortFamily`` (``/v1/harnesses`` →
// ``capabilities.effort``). Mirrors ``omnigent/util/reasoning_effort.py``;
// ``codex-native`` is per-model and ``none`` has no ladder, so neither is here.
// ``ultra`` is omitted from ``pi`` as it aliases to ``max``.
const EFFORT_FAMILY_LEVELS: Readonly<Record<string, readonly string[]>> = {
  anthropic: ["low", "medium", "high", "xhigh", "max"],
  openai: ["none", "minimal", "low", "medium", "high", "xhigh"],
  gemini: ["low", "medium", "high"],
  antigravity: ["low", "medium", "high", "xhigh"],
  copilot: ["low", "medium", "high", "xhigh"],
  pi: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
};

/**
 * The effort ladder a harness's declared effort family offers.
 *
 * :param family: ``capabilities.effort`` from ``/v1/harnesses``, e.g.
 *     ``"anthropic"``; ``null`` / unknown / ``"none"`` yield no ladder.
 * :returns: Ordered effort ids; per-model families require a resolved model.
 */
export function effortLevelsForFamily(
  family: string | null | undefined,
  models: readonly NativeModelOption[] = [],
  model: string | null | undefined = null,
): readonly string[] {
  if (family === "codex-native") return effortLevelsFor("codex", models, model) ?? [];
  return (family && EFFORT_FAMILY_LEVELS[family]) || [];
}

/**
 * Fail-closed gate for Web UI reasoning-effort controls.
 *
 * :param session: Session or sidebar row carrying labels. ``null`` or missing
 *     labels fail closed.
 * :param effortFamily: The declared effort family of the session's harness,
 *     supplied only for a NON-native harness (claude-sdk, codex, …) whose
 *     effort rides the session's ``reasoning_effort`` into the SDK executor.
 *     Native harnesses keep the wrapper-label gate below and must pass
 *     ``null`` so a label-less native session does not gain a control its
 *     bridge cannot honor.
 * :returns: True for native sessions with Web UI effort controls, and for a
 *     top-level label-less session whose harness family has an effort ladder.
 *     cursor-native is intentionally excluded: its effort lives on the /model
 *     picker's per-model "Tab to modify" axis and a model switch resets it to
 *     that model's default, so a Web UI effort dial would silently diverge from
 *     the TUI. cursor-native supports model switching only for now.
 */
export function supportsEffortControl(
  session:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        inferenceConfigured?: boolean;
        parentSessionId?: string | null;
        codexModelOptions?: readonly NativeModelOption[];
        modelOverride?: string | null;
        llmModel?: string | null;
      }
    | null
    | undefined,
  effortFamily: string | null = null,
  models?: readonly NativeModelOption[],
  currentModel?: string | null,
): boolean {
  if (session != null && isAcpHarness(session.harness)) {
    const rows = models ?? session.codexModelOptions ?? [];
    const active = rows.find((row) => row.isActive);
    return (effortLevelsFor(session.harness, rows, active?.id)?.length ?? 0) > 0;
  }
  if (session?.harness === "pi") {
    return (
      session.parentSessionId == null &&
      (effortLevelsFor(
        "pi",
        models ?? session.codexModelOptions ?? [],
        currentModel ?? session.modelOverride ?? session.llmModel,
      )?.length ?? 0) > 0
    );
  }
  const wrapper = session?.labels?.["omnigent.wrapper"];
  if (
    wrapper === CLAUDE_NATIVE_WRAPPER ||
    wrapper === CODEX_NATIVE_WRAPPER ||
    wrapper === PI_NATIVE_WRAPPER ||
    // Devin has no --effort flag: effort is a model-variant suffix the executor
    // recombines and re-applies via /model, so the in-chat effort dial is live.
    wrapper === DEVIN_NATIVE_WRAPPER ||
    wrapper === "antigravity-native-ui" ||
    (wrapper == null && session?.harness === "antigravity-native") ||
    (wrapper == null && session?.harness === "codex-native")
  ) {
    return true;
  }
  // A sub-agent child takes no input of its own, so it gets no dial even when
  // its harness family has a ladder; a missing session stays fail-closed.
  return (
    session != null &&
    wrapper == null &&
    !session.inferenceConfigured &&
    session.parentSessionId == null &&
    effortLevelsForFamily(
      effortFamily,
      models ?? session.codexModelOptions ?? [],
      currentModel ?? session.modelOverride ?? session.llmModel,
    ).length > 0
  );
}

type LabelSource = { labels?: Record<string, string | null> | null } | null | undefined;

/**
 * Resolve a structural read-only reason from session labels.
 *
 * The live session snapshot is checked first because child sessions do
 * not appear in the sidebar list and because labels can change after
 * initial navigation (for example ``sys_session_close`` marks a child
 * ``omnigent.closed=true``). The sidebar row is only a fallback.
 *
 * @param activeSession - Live session snapshot, if loaded.
 * @param activeConv - Sidebar/session-list row fallback.
 * @returns Placeholder text for the composer when the session is
 *   structurally read-only, or ``null`` when normal permissions apply.
 */
export function readOnlyReasonForSessionLabels(
  activeSession: LabelSource,
  activeConv: LabelSource,
): string | null {
  const wrapper =
    activeSession?.labels?.["omnigent.wrapper"] ?? activeConv?.labels?.["omnigent.wrapper"];
  const closed =
    activeSession?.labels?.["omnigent.closed"] ?? activeConv?.labels?.["omnigent.closed"];
  if (closed === "true") {
    const nickname =
      activeSession?.labels?.["omnigent.codex_native.agent_nickname"] ??
      activeConv?.labels?.["omnigent.codex_native.agent_nickname"];
    const resumeSupported =
      (activeSession ?? activeConv)?.labels?.["omnigent.codex_native.side_chat_resume"] === "true";
    if (wrapper === "codex-native-ui-subagent" && nickname === "Side chat") {
      return resumeSupported ? null : "This side chat has ended and can't receive new messages";
    }
    return "This sub-agent session is closed";
  }
  if (wrapper === "claude-code-native-ui-subagent") {
    return "Claude Code sub-agents are read-only";
  }
  return null;
}
