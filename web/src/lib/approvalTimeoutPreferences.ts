import { queueUserPreferencePatch } from "./userPreferencesSync";

export const APPROVAL_TIMEOUT_STORAGE_KEY = "omnigent:approval-timeout";
export const APPROVAL_TIMEOUT_CHANGED_EVENT = "omnigent:approval-timeout-changed";

/** Server-side defaults, mirrored here so an absent key means "server default". */
export const DEFAULT_APPROVAL_TIMEOUT_MINUTES = 60;
export const DEFAULT_STOP_TURN_ON_TIMEOUT = true;
export const DEFAULT_ASYNC_APPROVALS = true;
export const MIN_APPROVAL_TIMEOUT_MINUTES = 30;
/** Hard 24-hour ceiling matching server policy bounds. */
export const MAX_APPROVAL_TIMEOUT_MINUTES = 1440;

export const APPROVAL_CARD_MODE_LABEL_KEY = "omnigent.approval_card_mode";

export type ApprovalClass = "C1" | "C2" | "C3" | "C4" | "C5";
export type ApprovalDegree = "auto" | "advise" | "blind";
export type AdviceSource = "off" | "session_explanation" | "model";
export type ClassAdviceSource = "inherit" | AdviceSource;
export type TimeoutAction = "deny" | "keep_waiting" | "approve";
export type SimpleTimeoutAction = "deny" | "keep_waiting";
export type ApprovalPolicyMode = "simple" | "advanced";
export type SessionApprovalCardMode = "inherit" | "advise_only" | "blind_all";

export const APPROVAL_CLASSES: readonly ApprovalClass[] = ["C1", "C2", "C3", "C4", "C5"] as const;
export const HARD_LOCKED_APPROVAL_CLASSES: ReadonlySet<ApprovalClass> = new Set(["C4", "C5"]);

export interface ApprovalClassRule {
  degree: ApprovalDegree;
  advice_source: ClassAdviceSource;
  timeout_action: TimeoutAction;
}

export interface ApprovalCardPolicy {
  mode: ApprovalPolicyMode;
  timeout_minutes: number;
  stop_turn: boolean;
  async_approvals: boolean;
  mother_first_for_children: boolean;
  advice_source: AdviceSource;
  c4_redacted_advice: boolean;
  simple_timeout_action: SimpleTimeoutAction;
  classes: Record<ApprovalClass, ApprovalClassRule>;
}

export interface ProjectApprovalPolicyOverride {
  follow_account: boolean;
  mode?: ApprovalPolicyMode | null;
  timeout_minutes?: number | null;
  stop_turn?: boolean | null;
  async_approvals?: boolean | null;
  mother_first_for_children?: boolean | null;
  advice_source?: AdviceSource | null;
  c4_redacted_advice?: boolean | null;
  simple_timeout_action?: SimpleTimeoutAction | null;
  classes?: Record<ApprovalClass, ApprovalClassRule> | null;
}

export interface ApprovalTimeoutPreferences {
  /** Minutes an approval card may wait before expiry fires (30..1440, default 60). */
  timeoutMinutes: number;
  /** ON: the deadline stops the turn; OFF: fallback/expiry outcome runs cleanly. */
  stopTurn: boolean;
  /** ON: eligible harness approvals defer immediately and return control to the session. */
  asyncApprovals: boolean;
  /** Normalized approval classification, advice, mother-first, and expiry policy. */
  policy: ApprovalCardPolicy;
}

export interface ApprovalTimeoutPreferencesInput {
  timeoutMinutes?: number;
  stopTurn?: boolean;
  asyncApprovals?: boolean;
  policy?: Partial<ApprovalCardPolicy> | ApprovalCardPolicy;
}

export function effectiveSimpleClasses(
  c4RedactedAdvice: boolean,
  simpleTimeoutAction: SimpleTimeoutAction,
): Record<ApprovalClass, ApprovalClassRule> {
  return {
    C1: { degree: "auto", advice_source: "inherit", timeout_action: simpleTimeoutAction },
    C2: { degree: "advise", advice_source: "inherit", timeout_action: simpleTimeoutAction },
    C3: { degree: "advise", advice_source: "inherit", timeout_action: simpleTimeoutAction },
    C4: {
      degree: c4RedactedAdvice ? "advise" : "blind",
      advice_source: "inherit",
      timeout_action: simpleTimeoutAction,
    },
    C5: { degree: "advise", advice_source: "inherit", timeout_action: simpleTimeoutAction },
  };
}

export function createDefaultApprovalCardPolicy(): ApprovalCardPolicy {
  return {
    mode: "simple",
    timeout_minutes: DEFAULT_APPROVAL_TIMEOUT_MINUTES,
    stop_turn: DEFAULT_STOP_TURN_ON_TIMEOUT,
    async_approvals: DEFAULT_ASYNC_APPROVALS,
    mother_first_for_children: true,
    advice_source: "session_explanation",
    c4_redacted_advice: false,
    simple_timeout_action: "deny",
    classes: effectiveSimpleClasses(false, "deny"),
  };
}

export const DEFAULT_APPROVAL_CARD_POLICY: ApprovalCardPolicy = createDefaultApprovalCardPolicy();

const DEFAULT_PREFERENCES: ApprovalTimeoutPreferences = {
  timeoutMinutes: DEFAULT_APPROVAL_TIMEOUT_MINUTES,
  stopTurn: DEFAULT_STOP_TURN_ON_TIMEOUT,
  asyncApprovals: DEFAULT_ASYNC_APPROVALS,
  policy: DEFAULT_APPROVAL_CARD_POLICY,
};

export function normalizeTimeoutMinutes(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_APPROVAL_TIMEOUT_MINUTES;
  }
  const minutes = Math.round(value);
  if (minutes < MIN_APPROVAL_TIMEOUT_MINUTES) return MIN_APPROVAL_TIMEOUT_MINUTES;
  return Math.min(minutes, MAX_APPROVAL_TIMEOUT_MINUTES);
}

function asAdviceSource(value: unknown): AdviceSource {
  return value === "off" || value === "session_explanation" || value === "model"
    ? value
    : "session_explanation";
}

function asClassAdviceSource(value: unknown): ClassAdviceSource {
  return value === "inherit" ||
    value === "off" ||
    value === "session_explanation" ||
    value === "model"
    ? value
    : "inherit";
}

function asDegree(value: unknown): ApprovalDegree | undefined {
  return value === "auto" || value === "advise" || value === "blind" ? value : undefined;
}

function asTimeoutAction(value: unknown): TimeoutAction | undefined {
  return value === "deny" || value === "keep_waiting" || value === "approve" ? value : undefined;
}

export function clampApprovalClassRule(
  cls: ApprovalClass,
  raw: Partial<ApprovalClassRule> | undefined,
  fallback: ApprovalClassRule,
): ApprovalClassRule {
  let degree = asDegree(raw?.degree) ?? fallback.degree;
  const advice_source = asClassAdviceSource(raw?.advice_source ?? fallback.advice_source);
  let timeout_action = asTimeoutAction(raw?.timeout_action) ?? fallback.timeout_action;
  if (HARD_LOCKED_APPROVAL_CLASSES.has(cls)) {
    if (degree === "auto") degree = "advise";
    if (timeout_action === "approve") timeout_action = "deny";
  }
  return { degree, advice_source, timeout_action };
}

export function normalizeApprovalCardPolicy(
  raw: unknown,
  topLevel?: { timeoutMinutes?: unknown; stopTurn?: unknown; asyncApprovals?: unknown },
): ApprovalCardPolicy {
  const src = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
  const mode: ApprovalPolicyMode = src.mode === "advanced" ? "advanced" : "simple";
  const timeout_minutes = normalizeTimeoutMinutes(
    src.timeout_minutes ?? src.timeoutMinutes ?? topLevel?.timeoutMinutes,
  );
  const stop_turn =
    typeof src.stop_turn === "boolean"
      ? src.stop_turn
      : typeof src.stopTurn === "boolean"
        ? src.stopTurn
        : typeof topLevel?.stopTurn === "boolean"
          ? topLevel.stopTurn
          : DEFAULT_STOP_TURN_ON_TIMEOUT;
  const async_approvals =
    typeof src.async_approvals === "boolean"
      ? src.async_approvals
      : typeof src.asyncApprovals === "boolean"
        ? src.asyncApprovals
        : typeof topLevel?.asyncApprovals === "boolean"
          ? topLevel.asyncApprovals
          : DEFAULT_ASYNC_APPROVALS;
  const mother_first_for_children =
    typeof src.mother_first_for_children === "boolean"
      ? src.mother_first_for_children
      : typeof src.motherFirstForChildren === "boolean"
        ? src.motherFirstForChildren
        : true;
  const advice_source = asAdviceSource(src.advice_source ?? src.adviceSource);
  const c4_redacted_advice = Boolean(src.c4_redacted_advice ?? src.c4RedactedAdvice ?? false);
  const simple_timeout_action: SimpleTimeoutAction =
    (src.simple_timeout_action ?? src.simpleTimeoutAction) === "keep_waiting"
      ? "keep_waiting"
      : "deny";

  if (mode === "simple") {
    return {
      mode,
      timeout_minutes,
      stop_turn,
      async_approvals,
      mother_first_for_children,
      advice_source,
      c4_redacted_advice,
      simple_timeout_action,
      classes: effectiveSimpleClasses(c4_redacted_advice, simple_timeout_action),
    };
  }

  const baseDefaults = effectiveSimpleClasses(c4_redacted_advice, simple_timeout_action);
  const rawClasses =
    src.classes && typeof src.classes === "object" ? (src.classes as Record<string, unknown>) : {};
  const classes = {} as Record<ApprovalClass, ApprovalClassRule>;
  for (const cls of APPROVAL_CLASSES) {
    const candidate = rawClasses[cls];
    classes[cls] = clampApprovalClassRule(
      cls,
      candidate && typeof candidate === "object"
        ? (candidate as Partial<ApprovalClassRule>)
        : undefined,
      baseDefaults[cls],
    );
  }
  return {
    mode,
    timeout_minutes,
    stop_turn,
    async_approvals,
    mother_first_for_children,
    advice_source,
    c4_redacted_advice,
    simple_timeout_action,
    classes,
  };
}

function normalizePreferences(value: unknown): ApprovalTimeoutPreferences {
  if (!value || typeof value !== "object") {
    return {
      ...DEFAULT_PREFERENCES,
      policy: createDefaultApprovalCardPolicy(),
    };
  }
  const candidate = value as Record<string, unknown>;
  const policyInput =
    candidate.policy && typeof candidate.policy === "object"
      ? {
          ...(candidate.policy as Record<string, unknown>),
          ...(candidate.timeoutMinutes !== undefined
            ? { timeout_minutes: candidate.timeoutMinutes }
            : {}),
          ...(candidate.stopTurn !== undefined ? { stop_turn: candidate.stopTurn } : {}),
          ...(candidate.asyncApprovals !== undefined
            ? { async_approvals: candidate.asyncApprovals }
            : {}),
        }
      : {
          timeout_minutes: candidate.timeoutMinutes,
          stop_turn: candidate.stopTurn,
          async_approvals: candidate.asyncApprovals,
        };
  const policy = normalizeApprovalCardPolicy(policyInput, {
    timeoutMinutes: candidate.timeoutMinutes,
    stopTurn: candidate.stopTurn,
    asyncApprovals: candidate.asyncApprovals,
  });
  return {
    timeoutMinutes: policy.timeout_minutes,
    stopTurn: policy.stop_turn,
    asyncApprovals: policy.async_approvals,
    policy,
  };
}

function policiesEqual(a: ApprovalCardPolicy, b: ApprovalCardPolicy): boolean {
  if (
    a.mode !== b.mode ||
    a.timeout_minutes !== b.timeout_minutes ||
    a.stop_turn !== b.stop_turn ||
    a.async_approvals !== b.async_approvals ||
    a.mother_first_for_children !== b.mother_first_for_children ||
    a.advice_source !== b.advice_source ||
    a.c4_redacted_advice !== b.c4_redacted_advice ||
    a.simple_timeout_action !== b.simple_timeout_action
  ) {
    return false;
  }
  return APPROVAL_CLASSES.every(
    (cls) =>
      a.classes[cls].degree === b.classes[cls].degree &&
      a.classes[cls].advice_source === b.classes[cls].advice_source &&
      a.classes[cls].timeout_action === b.classes[cls].timeout_action,
  );
}

export function isDefaultApprovalPreferences(preferences: ApprovalTimeoutPreferences): boolean {
  return (
    preferences.timeoutMinutes === DEFAULT_APPROVAL_TIMEOUT_MINUTES &&
    preferences.stopTurn === DEFAULT_STOP_TURN_ON_TIMEOUT &&
    preferences.asyncApprovals === DEFAULT_ASYNC_APPROVALS &&
    policiesEqual(preferences.policy, DEFAULT_APPROVAL_CARD_POLICY)
  );
}

export function readApprovalTimeoutPreferences(): ApprovalTimeoutPreferences {
  if (typeof window === "undefined") {
    return {
      ...DEFAULT_PREFERENCES,
      policy: createDefaultApprovalCardPolicy(),
    };
  }
  try {
    const raw = window.localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY);
    return raw
      ? normalizePreferences(JSON.parse(raw))
      : { ...DEFAULT_PREFERENCES, policy: createDefaultApprovalCardPolicy() };
  } catch {
    return {
      ...DEFAULT_PREFERENCES,
      policy: createDefaultApprovalCardPolicy(),
    };
  }
}

export function writeApprovalTimeoutPreferences(
  preferences: ApprovalTimeoutPreferencesInput,
  editedClass?: ApprovalClass,
): void {
  if (typeof window === "undefined") return;
  const mergedPolicy = normalizeApprovalCardPolicy(
    {
      ...(preferences.policy ?? {}),
      ...(preferences.timeoutMinutes !== undefined
        ? { timeout_minutes: preferences.timeoutMinutes }
        : {}),
      ...(preferences.stopTurn !== undefined ? { stop_turn: preferences.stopTurn } : {}),
      ...(preferences.asyncApprovals !== undefined
        ? { async_approvals: preferences.asyncApprovals }
        : {}),
    },
    {
      timeoutMinutes: preferences.timeoutMinutes ?? preferences.policy?.timeout_minutes,
      stopTurn: preferences.stopTurn ?? preferences.policy?.stop_turn,
      asyncApprovals: preferences.asyncApprovals ?? preferences.policy?.async_approvals,
    },
  );
  const normalized: ApprovalTimeoutPreferences = {
    timeoutMinutes: mergedPolicy.timeout_minutes,
    stopTurn: mergedPolicy.stop_turn,
    asyncApprovals: mergedPolicy.async_approvals,
    policy: mergedPolicy,
  };
  const isDefault = isDefaultApprovalPreferences(normalized);
  const storedClasses: Partial<Record<ApprovalClass, ApprovalClassRule>> = {
    ...mergedPolicy.classes,
  };
  const stored = { ...normalized, policy: { ...mergedPolicy, classes: storedClasses } };
  try {
    if (mergedPolicy.mode === "advanced" && mergedPolicy.simple_timeout_action === "deny") {
      // Opening Advanced must not turn an inherited preset into a user-selected
      // advisory restriction. Older explicit rules remain explicit even if equal.
      const previous = JSON.parse(
        window.localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY) ?? "null",
      )?.policy;
      for (const cls of ["C2", "C3"] as const) {
        const rule = mergedPolicy.classes[cls];
        if (
          cls !== editedClass &&
          (previous?.mode !== "advanced" || !Object.hasOwn(previous.classes ?? {}, cls)) &&
          rule.degree === "advise" &&
          rule.advice_source === "inherit" &&
          rule.timeout_action === "deny"
        ) {
          if (cls === "C2") delete storedClasses.C2;
          else delete storedClasses.C3;
        }
      }
    }
  } catch {
    // Unknown provenance keeps the explicit rules.
  }
  try {
    if (isDefault) window.localStorage.removeItem(APPROVAL_TIMEOUT_STORAGE_KEY);
    else window.localStorage.setItem(APPROVAL_TIMEOUT_STORAGE_KEY, JSON.stringify(stored));
  } catch {
    // Storage denial or quota exhaustion must not break the settings page.
  }
  window.dispatchEvent(new Event(APPROVAL_TIMEOUT_CHANGED_EVENT));
  queueUserPreferencePatch("approval_timeout", isDefault ? null : stored);
}

export function sessionApprovalCardModeFromLabels(
  labels: Record<string, string> | undefined,
): SessionApprovalCardMode {
  const raw = labels?.[APPROVAL_CARD_MODE_LABEL_KEY];
  return raw === "advise_only" || raw === "blind_all" ? raw : "inherit";
}
