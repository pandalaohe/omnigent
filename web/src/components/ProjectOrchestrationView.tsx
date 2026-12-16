import { PlusIcon, TriangleAlertIcon, XIcon } from "lucide-react";
import { useState } from "react";
import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import {
  APPROVAL_CLASSES,
  createDefaultApprovalCardPolicy,
  DEFAULT_APPROVAL_TIMEOUT_MINUTES,
  HARD_LOCKED_APPROVAL_CLASSES,
  MAX_APPROVAL_TIMEOUT_MINUTES,
  MIN_APPROVAL_TIMEOUT_MINUTES,
  clampApprovalClassRule,
  normalizeApprovalCardPolicy,
  normalizeTimeoutMinutes,
  type AdviceSource,
  type ApprovalClass,
  type ApprovalClassRule,
  type ApprovalDegree,
  type ClassAdviceSource,
  type ProjectApprovalPolicyOverride,
  type SimpleTimeoutAction,
  type TimeoutAction,
} from "@/lib/approvalTimeoutPreferences";
import { interfaceText } from "@/lib/interfaceText";
import type { ProjectConfig } from "@/lib/projectsApi";
import {
  STANDING_APPROVAL_ITEM_MAX_CHARS,
  STANDING_APPROVAL_MAX_EXCEPTIONS,
  STANDING_APPROVAL_MAX_KINDS,
} from "@/lib/sessionCollabPreferences";
import {
  ProjectSessionChoiceField,
  type ProjectChoiceOverride,
} from "@/pages/settings/sessionChoice/ProjectSessionChoiceField";
import { useSessionChoiceDocument } from "@/pages/settings/sessionChoice/sessionChoiceData";

export interface ProjectOrchestrationDraft {
  child_cap?: number | "none";
  session_choice?: ProjectChoiceOverride;
  standing_approval?: { remove?: string[]; exceptions?: string[] };
  approval_policy?: ProjectApprovalPolicyOverride;
}

const KNOWN_APPROVAL_KEYS = ["install", "merge", "release", "answer-child-approvals"] as const;
const MAX_REMOVED_KINDS = STANDING_APPROVAL_MAX_KINDS;
const MAX_EXCEPTIONS = STANDING_APPROVAL_MAX_EXCEPTIONS;
const MAX_EXCEPTION_LEN = STANDING_APPROVAL_ITEM_MAX_CHARS;

export function seedOrchestrationDraft(
  orchestration: ProjectConfig["orchestration"],
): ProjectOrchestrationDraft | undefined {
  if (!orchestration) return undefined;
  const standing = orchestration.standing_approval ?? orchestration.standing_pass;
  const remove = standing?.remove?.filter((item) => item.trim() !== "");
  const exceptions = standing?.exceptions?.filter((item) => item.trim() !== "");
  return normalizeOrchestrationDraft({
    child_cap: orchestration.child_cap,
    session_choice: orchestration.session_choice,
    standing_approval:
      remove?.length || exceptions?.length
        ? {
            ...(remove?.length ? { remove } : {}),
            ...(exceptions?.length ? { exceptions } : {}),
          }
        : undefined,
    approval_policy:
      orchestration.approval_policy && !orchestration.approval_policy.follow_account
        ? orchestration.approval_policy
        : undefined,
  });
}

export function normalizeOrchestrationDraft(
  draft: ProjectOrchestrationDraft | undefined,
): ProjectOrchestrationDraft | undefined {
  if (!draft) return undefined;
  const next: ProjectOrchestrationDraft = {};
  if (
    draft.child_cap === "none" ||
    (typeof draft.child_cap === "number" &&
      Number.isInteger(draft.child_cap) &&
      draft.child_cap > 0)
  ) {
    next.child_cap = draft.child_cap;
  }
  if (draft.session_choice !== undefined) {
    next.session_choice = draft.session_choice;
  }
  const remove = draft.standing_approval?.remove?.filter((item) => item.trim() !== "") ?? [];
  const exceptions =
    draft.standing_approval?.exceptions?.filter((item) => item.trim() !== "") ?? [];
  if (remove.length > 0 || exceptions.length > 0) {
    next.standing_approval = {
      ...(remove.length > 0 ? { remove } : {}),
      ...(exceptions.length > 0 ? { exceptions } : {}),
    };
  }
  if (draft.approval_policy && draft.approval_policy.follow_account === false) {
    const resolved = normalizeApprovalCardPolicy(draft.approval_policy);
    next.approval_policy = {
      follow_account: false,
      mode: resolved.mode,
      timeout_minutes: resolved.timeout_minutes,
      stop_turn: resolved.stop_turn,
      async_approvals: resolved.async_approvals,
      mother_first_for_children: resolved.mother_first_for_children,
      advice_source: resolved.advice_source,
      c4_redacted_advice: resolved.c4_redacted_advice,
      simple_timeout_action: resolved.simple_timeout_action,
      ...(resolved.mode === "advanced" ? { classes: resolved.classes } : {}),
    };
  }
  return Object.keys(next).length > 0 ? next : undefined;
}

export function isOrchestrationOverridden(draft: ProjectOrchestrationDraft | undefined): boolean {
  return normalizeOrchestrationDraft(draft) !== undefined;
}

function ApprovalKindLabel({ kind }: { kind: string }) {
  if (kind === "install") return <>Install</>;
  if (kind === "merge") return <>Merge</>;
  if (kind === "release") return <>Release</>;
  if (kind === "answer-child-approvals") return <>Answer child approvals</>;
  return kind;
}

export function ProjectOrchestrationView({
  value,
  onChange,
  disabled = false,
}: {
  value: ProjectOrchestrationDraft | undefined;
  onChange: (next: ProjectOrchestrationDraft | undefined) => void;
  disabled?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [customCapText, setCustomCapText] = useState(() =>
    typeof value?.child_cap === "number" ? String(value.child_cap) : "",
  );
  const [exceptionInput, setExceptionInput] = useState("");
  const [exceptionError, setExceptionError] = useState<"length" | "limit" | null>(null);
  const collabPreferences = useSessionCollabPreferences();
  const choiceDoc = useSessionChoiceDocument();

  const normalized = normalizeOrchestrationDraft(value);
  const overridden = normalized !== undefined;
  const removedKinds = normalized?.standing_approval?.remove ?? [];
  const exceptions = normalized?.standing_approval?.exceptions ?? [];
  const presets = choiceDoc.data?.settings?.presets ?? [];
  const policyOverride = normalized?.approval_policy;
  const effectiveOverridePolicy = policyOverride
    ? normalizeApprovalCardPolicy(policyOverride)
    : createDefaultApprovalCardPolicy();
  const [policyMinutesDraft, setPolicyMinutesDraft] = useState(() =>
    String(policyOverride?.timeout_minutes ?? DEFAULT_APPROVAL_TIMEOUT_MINUTES),
  );

  const setFollowAccountApprovalPolicy = (follow: boolean) => {
    if (follow) {
      updateDraft({ approval_policy: undefined });
      return;
    }
    const base = createDefaultApprovalCardPolicy();
    setPolicyMinutesDraft(String(base.timeout_minutes));
    updateDraft({
      approval_policy: {
        follow_account: false,
        ...base,
      },
    });
  };

  const patchProjectPolicy = (patch: Partial<ProjectApprovalPolicyOverride>) => {
    const merged = normalizeApprovalCardPolicy({
      ...effectiveOverridePolicy,
      ...patch,
    });
    updateDraft({
      approval_policy: {
        follow_account: false,
        mode: merged.mode,
        timeout_minutes: merged.timeout_minutes,
        stop_turn: merged.stop_turn,
        async_approvals: merged.async_approvals,
        mother_first_for_children: merged.mother_first_for_children,
        advice_source: merged.advice_source,
        c4_redacted_advice: merged.c4_redacted_advice,
        simple_timeout_action: merged.simple_timeout_action,
        ...(merged.mode === "advanced" ? { classes: merged.classes } : {}),
      },
    });
  };

  const patchProjectClassRule = (cls: ApprovalClass, patch: Partial<ApprovalClassRule>) => {
    const cur = effectiveOverridePolicy.classes[cls];
    const nextRule = clampApprovalClassRule(cls, { ...cur, ...patch }, cur);
    patchProjectPolicy({
      classes: {
        ...effectiveOverridePolicy.classes,
        [cls]: nextRule,
      },
    });
  };

  const capMode: "inherit" | "none" | "custom" =
    normalized?.child_cap === "none"
      ? "none"
      : typeof normalized?.child_cap === "number"
        ? "custom"
        : "inherit";

  const availableKinds = [
    ...KNOWN_APPROVAL_KEYS,
    ...collabPreferences.standingPassDefault.filter(
      (kind) => !KNOWN_APPROVAL_KEYS.includes(kind as (typeof KNOWN_APPROVAL_KEYS)[number]),
    ),
    ...removedKinds.filter(
      (kind) =>
        !KNOWN_APPROVAL_KEYS.includes(kind as (typeof KNOWN_APPROVAL_KEYS)[number]) &&
        !collabPreferences.standingPassDefault.includes(kind),
    ),
  ];

  const updateDraft = (patch: Partial<ProjectOrchestrationDraft>) => {
    onChange(normalizeOrchestrationDraft({ ...(normalized ?? {}), ...patch }));
  };

  const setCapMode = (mode: "inherit" | "none" | "custom") => {
    if (mode === "inherit") {
      setCustomCapText("");
      updateDraft({ child_cap: undefined });
      return;
    }
    if (mode === "none") {
      setCustomCapText("");
      updateDraft({ child_cap: "none" });
      return;
    }
    const existing = typeof normalized?.child_cap === "number" ? normalized.child_cap : 4;
    setCustomCapText(String(existing));
    updateDraft({ child_cap: existing });
  };

  const toggleRemovedKind = (kind: string) => {
    const exists = removedKinds.includes(kind);
    if (!exists && removedKinds.length >= MAX_REMOVED_KINDS) return;
    const nextRemove = exists
      ? removedKinds.filter((item) => item !== kind)
      : [...removedKinds, kind];
    updateDraft({
      standing_approval: {
        ...(normalized?.standing_approval ?? {}),
        remove: nextRemove,
      },
    });
  };

  const addException = () => {
    const trimmed = exceptionInput.trim();
    if (!trimmed || [...trimmed].length > MAX_EXCEPTION_LEN) {
      setExceptionError("length");
      return;
    }
    if (exceptions.length >= MAX_EXCEPTIONS) {
      setExceptionError("limit");
      return;
    }
    if (exceptions.includes(trimmed)) {
      setExceptionInput("");
      setExceptionError(null);
      return;
    }
    setExceptionInput("");
    setExceptionError(null);
    updateDraft({
      standing_approval: {
        ...(normalized?.standing_approval ?? {}),
        exceptions: [...exceptions, trimmed],
      },
    });
  };

  const removeException = (index: number) => {
    updateDraft({
      standing_approval: {
        ...(normalized?.standing_approval ?? {}),
        exceptions: exceptions.filter((_, i) => i !== index),
      },
    });
  };

  const pinId =
    normalized?.session_choice && typeof normalized.session_choice === "object"
      ? normalized.session_choice.pin
      : null;
  const pinLabel = pinId ? (presets.find((preset) => preset.id === pinId)?.name ?? pinId) : null;

  return (
    <section
      aria-labelledby="project-orchestration-heading"
      className="space-y-3 border-t border-border pt-4"
      data-testid="project-orchestration-section"
    >
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h3 id="project-orchestration-heading" className="text-ui font-medium">
            Session orchestration
          </h3>
          {!overridden ? (
            <span
              className="text-sm text-muted-foreground"
              data-testid="project-orchestration-summary-default"
            >
              Use account settings
            </span>
          ) : (
            <div
              className="flex min-w-0 flex-wrap items-center gap-1.5"
              data-testid="project-orchestration-summary-chips"
            >
              {normalized.child_cap === "none" && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Child limit: Unlimited
                </span>
              )}
              {typeof normalized.child_cap === "number" && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Child limit: {normalized.child_cap}
                </span>
              )}
              {normalized.session_choice === "off" && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Session routing: Off
                </span>
              )}
              {pinLabel !== null && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Session routing: {pinLabel}
                </span>
              )}
              {removedKinds.length > 0 && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Removed approvals: {removedKinds.length}
                </span>
              )}
              {exceptions.length > 0 && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  Approval exceptions: {exceptions.length}
                </span>
              )}
              {policyOverride && (
                <span
                  data-testid="project-orchestration-approval-chip"
                  className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
                >
                  Approval policy: {effectiveOverridePolicy.mode} ·{" "}
                  {effectiveOverridePolicy.timeout_minutes}m
                </span>
              )}
            </div>
          )}
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled}
          onClick={() => {
            if (!editing && typeof normalized?.child_cap === "number") {
              setCustomCapText(String(normalized.child_cap));
            }
            setEditing((open) => !open);
          }}
          data-testid="project-orchestration-toggle"
        >
          {editing ? "Collapse" : overridden ? "Edit" : "Customize"}
        </Button>
      </div>

      {editing && (
        <div className="space-y-4 rounded-md border p-3" data-testid="project-orchestration-editor">
          <div className="space-y-2">
            <div className="text-ui font-medium">Child session limit</div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant={capMode === "inherit" ? "secondary" : "outline"}
                aria-pressed={capMode === "inherit"}
                disabled={disabled}
                onClick={() => setCapMode("inherit")}
                data-testid="project-orchestration-cap-inherit"
              >
                Use account settings
              </Button>
              <Button
                type="button"
                size="sm"
                variant={capMode === "none" ? "secondary" : "outline"}
                aria-pressed={capMode === "none"}
                disabled={disabled}
                onClick={() => setCapMode("none")}
                data-testid="project-orchestration-cap-none"
              >
                Unlimited
              </Button>
              <Button
                type="button"
                size="sm"
                variant={capMode === "custom" ? "secondary" : "outline"}
                aria-pressed={capMode === "custom"}
                disabled={disabled}
                onClick={() => setCapMode("custom")}
                data-testid="project-orchestration-cap-custom"
              >
                Custom
              </Button>
              {capMode === "custom" && (
                <Input
                  type="number"
                  min={1}
                  step={1}
                  inputMode="numeric"
                  aria-label="Custom child session limit"
                  data-testid="project-orchestration-cap-input"
                  className="h-8 w-24"
                  disabled={disabled}
                  value={customCapText}
                  onChange={(event) => {
                    const raw = event.target.value;
                    setCustomCapText(raw);
                    const parsed = Number.parseInt(raw, 10);
                    if (Number.isInteger(parsed) && parsed > 0 && String(parsed) === raw.trim()) {
                      updateDraft({ child_cap: parsed });
                    }
                  }}
                />
              )}
            </div>
          </div>

          <div className="space-y-1.5">
            <ProjectSessionChoiceField
              value={normalized?.session_choice}
              onChange={(nextChoice) => updateDraft({ session_choice: nextChoice })}
              disabled={disabled}
            />
          </div>

          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-ui font-medium">
              <span>Removed approval kinds</span>
              <HelpTip label="About removed approval kinds">
                Applies only to new parent sessions opened after saving.
              </HelpTip>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {availableKinds.map((kind) => {
                const selected = removedKinds.includes(kind);
                return (
                  <Button
                    key={kind}
                    type="button"
                    size="sm"
                    variant={selected ? "secondary" : "outline"}
                    aria-pressed={selected}
                    disabled={disabled || (!selected && removedKinds.length >= MAX_REMOVED_KINDS)}
                    onClick={() => toggleRemovedKind(kind)}
                    data-testid={`project-orchestration-remove-kind-${kind}`}
                  >
                    <ApprovalKindLabel kind={kind} />
                  </Button>
                );
              })}
            </div>
          </div>

          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-ui font-medium">
              <span>Approval exceptions</span>
              <HelpTip label="About approval exceptions">
                Applies only to new parent sessions opened after saving.
              </HelpTip>
            </div>
            {exceptions.length > 0 && (
              <div className="space-y-1.5">
                {exceptions.map((item, index) => (
                  <div
                    key={item}
                    className="flex min-w-0 items-center justify-between gap-2 rounded-md bg-muted px-2.5 py-1.5 text-sm"
                    data-testid={`project-orchestration-exception-${index}`}
                  >
                    <span className="min-w-0 break-words">{item}</span>
                    <button
                      type="button"
                      className="inline-flex size-5 shrink-0 items-center justify-center rounded text-muted-foreground hover:text-foreground disabled:opacity-50"
                      aria-label="Remove approval exception"
                      disabled={disabled}
                      onClick={() => removeException(index)}
                      data-testid={`project-orchestration-exception-remove-${index}`}
                    >
                      <XIcon className="size-3.5" aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>
            )}
            <div className="flex min-w-0 items-center gap-2">
              <Input
                value={exceptionInput}
                maxLength={MAX_EXCEPTION_LEN}
                disabled={disabled || exceptions.length >= MAX_EXCEPTIONS}
                aria-label="Approval exception"
                placeholder={`Add an exception (1–${MAX_EXCEPTION_LEN} characters)`}
                data-testid="project-orchestration-exception-input"
                onChange={(event) => {
                  setExceptionInput(event.target.value);
                  setExceptionError(null);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    addException();
                  }
                }}
              />
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={disabled || exceptions.length >= MAX_EXCEPTIONS}
                onClick={addException}
                data-testid="project-orchestration-exception-add"
              >
                <PlusIcon className="size-3.5" aria-hidden="true" />
                Add
              </Button>
            </div>
            {exceptionError && (
              <p role="alert" className="text-xs text-destructive">
                {exceptionError === "length"
                  ? `Enter an exception with 1–${MAX_EXCEPTION_LEN} characters.`
                  : `At most ${MAX_EXCEPTIONS} exceptions are allowed.`}
              </p>
            )}
          </div>

          <div className="space-y-3 border-t pt-3" data-testid="project-approval-policy-section">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-ui font-medium">Approval policy</div>
              <div className="flex flex-wrap gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  variant={!policyOverride ? "secondary" : "outline"}
                  aria-pressed={!policyOverride}
                  disabled={disabled}
                  data-testid="project-approval-policy-follow"
                  onClick={() => setFollowAccountApprovalPolicy(true)}
                >
                  Follow account default
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={policyOverride ? "secondary" : "outline"}
                  aria-pressed={Boolean(policyOverride)}
                  disabled={disabled}
                  data-testid="project-approval-policy-custom"
                  onClick={() => setFollowAccountApprovalPolicy(false)}
                >
                  Customize for project
                </Button>
              </div>
            </div>
            {policyOverride && (
              <div className="space-y-3 rounded-md bg-muted/40 p-3 text-sm">
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <label className="flex items-center justify-between gap-2">
                    <span>Mode</span>
                    <select
                      aria-label="Project approval mode"
                      data-testid="project-approval-policy-mode"
                      disabled={disabled}
                      value={effectiveOverridePolicy.mode}
                      onChange={(e) =>
                        patchProjectPolicy({ mode: e.target.value as "simple" | "advanced" })
                      }
                      className="h-8 rounded-md border border-input bg-background px-2 text-xs"
                    >
                      <option value="simple">Simple</option>
                      <option value="advanced">Advanced</option>
                    </select>
                  </label>
                  <label className="flex items-center justify-between gap-2">
                    <span>Expiry (min)</span>
                    <Input
                      type="number"
                      min={MIN_APPROVAL_TIMEOUT_MINUTES}
                      max={MAX_APPROVAL_TIMEOUT_MINUTES}
                      aria-label="Project approval expiry minutes"
                      data-testid="project-approval-policy-minutes"
                      disabled={disabled}
                      value={policyMinutesDraft}
                      onChange={(e) => {
                        const raw = e.target.value;
                        setPolicyMinutesDraft(raw);
                        if (!/^\d+$/.test(raw)) return;
                        const num = Number(raw);
                        if (
                          num >= MIN_APPROVAL_TIMEOUT_MINUTES &&
                          num <= MAX_APPROVAL_TIMEOUT_MINUTES
                        ) {
                          patchProjectPolicy({ timeout_minutes: normalizeTimeoutMinutes(num) });
                        }
                      }}
                      className="h-8 w-24"
                    />
                  </label>
                  <label className="flex items-center justify-between gap-2">
                    <span>Advice source</span>
                    <select
                      aria-label="Project advice source"
                      data-testid="project-approval-policy-advice"
                      disabled={disabled}
                      value={effectiveOverridePolicy.advice_source}
                      onChange={(e) =>
                        patchProjectPolicy({ advice_source: e.target.value as AdviceSource })
                      }
                      className="h-8 rounded-md border border-input bg-background px-2 text-xs"
                    >
                      <option value="session_explanation">Own session</option>
                      <option value="model">Configured model</option>
                      <option value="off">Off</option>
                    </select>
                  </label>
                  {effectiveOverridePolicy.mode === "simple" && (
                    <label className="flex items-center justify-between gap-2">
                      <span>On expiry</span>
                      <select
                        aria-label="Project approval on expiry"
                        data-testid="project-approval-policy-timeout-action"
                        disabled={disabled}
                        value={effectiveOverridePolicy.simple_timeout_action}
                        onChange={(e) =>
                          patchProjectPolicy({
                            simple_timeout_action: e.target.value as SimpleTimeoutAction,
                          })
                        }
                        className="h-8 rounded-md border border-input bg-background px-2 text-xs"
                      >
                        <option value="deny">Deny on expiry</option>
                        <option value="keep_waiting">Keep waiting</option>
                      </select>
                    </label>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-4 text-xs">
                  <label className="inline-flex items-center gap-2">
                    <Switch
                      checked={effectiveOverridePolicy.mother_first_for_children}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        patchProjectPolicy({ mother_first_for_children: checked })
                      }
                    />
                    <span>Mother-first for children</span>
                  </label>
                  <label className="inline-flex items-center gap-2">
                    <Switch
                      checked={effectiveOverridePolicy.async_approvals}
                      disabled={disabled}
                      onCheckedChange={(checked) =>
                        patchProjectPolicy({ async_approvals: checked })
                      }
                    />
                    <span>Async approvals</span>
                  </label>
                  {effectiveOverridePolicy.mode === "simple" && (
                    <label className="inline-flex items-center gap-2">
                      <Switch
                        checked={effectiveOverridePolicy.c4_redacted_advice}
                        disabled={disabled}
                        data-testid="project-approval-c4-redacted"
                        onCheckedChange={(checked) =>
                          patchProjectPolicy({ c4_redacted_advice: checked })
                        }
                      />
                      <span>{interfaceText("approvalC4RedactedLabel")}</span>
                    </label>
                  )}
                </div>
                {effectiveOverridePolicy.mode === "advanced" && (
                  <div className="space-y-1.5">
                    {APPROVAL_CLASSES.map((cls) => {
                      const rule = effectiveOverridePolicy.classes[cls];
                      const locked = HARD_LOCKED_APPROVAL_CLASSES.has(cls);
                      return (
                        <div
                          key={cls}
                          className="grid grid-cols-1 gap-1.5 rounded border border-border bg-background p-2 text-xs sm:grid-cols-4 sm:items-center"
                        >
                          <span className="font-medium">{cls}</span>
                          <select
                            aria-label={`Project ${cls} handling`}
                            disabled={disabled}
                            value={rule.degree}
                            onChange={(e) =>
                              patchProjectClassRule(cls, {
                                degree: e.target.value as ApprovalDegree,
                              })
                            }
                            className="h-7 rounded border border-input bg-background px-1.5"
                          >
                            {!locked && <option value="auto">Auto</option>}
                            <option value="advise">Advise</option>
                            <option value="blind">Blind</option>
                          </select>
                          <select
                            aria-label={`Project ${cls} advice`}
                            disabled={disabled}
                            value={rule.advice_source}
                            onChange={(e) =>
                              patchProjectClassRule(cls, {
                                advice_source: e.target.value as ClassAdviceSource,
                              })
                            }
                            className="h-7 rounded border border-input bg-background px-1.5"
                          >
                            <option value="inherit">Account default</option>
                            <option value="session_explanation">Own session</option>
                            <option value="model">Configured model</option>
                            <option value="off">Off</option>
                          </select>
                          <select
                            aria-label={`Project ${cls} expiry`}
                            disabled={disabled}
                            value={rule.timeout_action}
                            onChange={(e) =>
                              patchProjectClassRule(cls, {
                                timeout_action: e.target.value as TimeoutAction,
                              })
                            }
                            className="h-7 rounded border border-input bg-background px-1.5"
                          >
                            <option value="deny">Deny</option>
                            <option value="keep_waiting">Keep waiting</option>
                            {!locked && <option value="approve">Approve</option>}
                          </select>
                        </div>
                      );
                    })}
                  </div>
                )}
                {(effectiveOverridePolicy.mode === "simple"
                  ? effectiveOverridePolicy.c4_redacted_advice
                  : effectiveOverridePolicy.classes.C4.degree === "advise") && (
                  <p className="flex items-start gap-1.5 text-xs text-amber-700 dark:text-amber-300">
                    <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
                    <span>{interfaceText("approvalC4RedactedWarning")}</span>
                  </p>
                )}
              </div>
            )}
          </div>

          {overridden && (
            <div className="flex justify-end border-t pt-2">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={disabled}
                onClick={() => {
                  setCustomCapText("");
                  setExceptionInput("");
                  setExceptionError(null);
                  onChange(undefined);
                }}
                data-testid="project-orchestration-restore-all"
              >
                Restore all to account settings
              </Button>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
