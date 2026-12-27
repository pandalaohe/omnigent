import { useEffect, useState } from "react";
import { LockIcon, TriangleAlertIcon } from "lucide-react";

import { useApprovalTimeoutPreferences } from "@/hooks/useApprovalTimeoutPreferences";
import {
  type AdviceSource,
  type ApprovalClass,
  type ApprovalClassRule,
  type ApprovalDegree,
  type ApprovalPolicyMode,
  type ClassAdviceSource,
  HARD_LOCKED_APPROVAL_CLASSES,
  MAX_APPROVAL_TIMEOUT_MINUTES,
  MIN_APPROVAL_TIMEOUT_MINUTES,
  type SimpleTimeoutAction,
  type TimeoutAction,
  clampApprovalClassRule,
  writeApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import { interfaceText } from "@/lib/interfaceText";
import { Input } from "@/components/ui/input";
import { Segmented } from "@/components/ui/segmented";
import { Switch } from "@/components/ui/switch";
import { SettingRow } from "@/components/SettingsFields";
import { SettingsSelect } from "@/components/VoiceInputSettings";
import { APPROVAL_TIMEOUT_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsEntryLabel } from "@/pages/settings/search/SettingsItem";
import { SettingsOwner } from "@/pages/settings/search/settingsOwnership";

function ApprovalClassRowHeader({
  labelKey,
  summary,
  locked,
}: {
  labelKey:
    | "approvalClassC1"
    | "approvalClassC2"
    | "approvalClassC3"
    | "approvalClassC4"
    | "approvalClassC5";
  summary: string;
  locked: boolean;
}) {
  return (
    <div className="min-w-0">
      <div className="flex items-center gap-1.5 text-sm font-medium">
        <span>{interfaceText(labelKey)}</span>
        {locked && (
          <span
            title={interfaceText("approvalHardLockedNote")}
            aria-label={interfaceText("approvalHardLockedNote")}
            className="inline-flex items-center text-muted-foreground"
          >
            <LockIcon className="size-3.5" aria-hidden="true" />
          </span>
        )}
      </div>
      <p className="text-xs text-muted-foreground">{summary}</p>
    </div>
  );
}

const ADVICE_SOURCE_OPTIONS: { value: AdviceSource; label: string }[] = [
  { value: "session_explanation", label: "Own session (self-explained)" },
  { value: "model", label: "Configured model" },
  { value: "off", label: "Off" },
];

const SIMPLE_TIMEOUT_OPTIONS: { value: SimpleTimeoutAction; label: string }[] = [
  { value: "deny", label: "Deny on expiry" },
  { value: "keep_waiting", label: "Keep waiting (up to 24 h)" },
];

const DEGREE_ALL_OPTIONS: { value: ApprovalDegree; label: string }[] = [
  { value: "auto", label: "Auto (parent / reviewer)" },
  { value: "advise", label: "Advise only" },
  { value: "blind", label: "Blind (hidden from agents)" },
];

const DEGREE_LOCKED_OPTIONS: { value: ApprovalDegree; label: string }[] = [
  { value: "advise", label: "Advise only" },
  { value: "blind", label: "Blind (hidden from agents)" },
];

const CLASS_ADVICE_OPTIONS: { value: ClassAdviceSource; label: string }[] = [
  { value: "inherit", label: "Follow account default" },
  ...ADVICE_SOURCE_OPTIONS,
];

const TIMEOUT_ALL_OPTIONS: { value: TimeoutAction; label: string }[] = [
  { value: "deny", label: "Deny on expiry" },
  { value: "keep_waiting", label: "Keep waiting (up to 24 h)" },
  { value: "approve", label: "Approve on expiry" },
];

const TIMEOUT_LOCKED_OPTIONS: { value: TimeoutAction; label: string }[] = [
  { value: "deny", label: "Deny on expiry" },
  { value: "keep_waiting", label: "Keep waiting (up to 24 h)" },
];

export function ApprovalTimeoutSettings() {
  const preferences = useApprovalTimeoutPreferences();
  const { policy } = preferences;
  const [minutesDraft, setMinutesDraft] = useState(preferences.timeoutMinutes.toString());

  useEffect(() => {
    setMinutesDraft(preferences.timeoutMinutes.toString());
  }, [preferences.timeoutMinutes]);

  const writePolicyPatch = (patch: Partial<typeof policy>) => {
    writeApprovalTimeoutPreferences({
      timeoutMinutes: patch.timeout_minutes ?? preferences.timeoutMinutes,
      stopTurn: patch.stop_turn ?? preferences.stopTurn,
      asyncApprovals: patch.async_approvals ?? preferences.asyncApprovals,
      policy: { ...policy, ...patch },
    });
  };

  const updateClassRule = (cls: ApprovalClass, patch: Partial<ApprovalClassRule>) => {
    const current = policy.classes[cls];
    const nextRule = clampApprovalClassRule(cls, { ...current, ...patch }, current);
    writePolicyPatch({
      classes: {
        ...policy.classes,
        [cls]: nextRule,
      },
    });
  };

  const updateMinutes = (value: string) => {
    setMinutesDraft(value);
    if (!/^\d+$/.test(value)) return;
    const minutes = Number(value);
    if (minutes < MIN_APPROVAL_TIMEOUT_MINUTES || minutes > MAX_APPROVAL_TIMEOUT_MINUTES) return;
    writePolicyPatch({ timeout_minutes: minutes });
  };

  const restoreMinutesDraft = () => {
    setMinutesDraft(preferences.timeoutMinutes.toString());
  };

  const hasRiskyTimeoutApprove =
    policy.mode === "advanced" &&
    (policy.classes.C2.timeout_action === "approve" ||
      policy.classes.C3.timeout_action === "approve");
  const hasC4Advice =
    policy.mode === "simple" ? policy.c4_redacted_advice : policy.classes.C4.degree === "advise";

  return (
    <section className="flex flex-col gap-5" data-testid="approval-timeout-settings">
      <SettingsEntryLabel entry={APPROVAL_TIMEOUT_ENTRY} />
      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-5">
        <div className="space-y-0.5">
          <div className="text-ui font-medium">Mode</div>
          <p className="text-sm text-muted-foreground">
            Simple covers everyday defaults; Advanced customizes each C1–C5 class.
          </p>
        </div>
        <Segmented<ApprovalPolicyMode>
          {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "mode")}
          label="Approval mode"
          value={policy.mode}
          compact
          options={[
            { value: "simple", label: "Simple", testId: "approval-policy-mode-simple" },
            { value: "advanced", label: "Advanced", testId: "approval-policy-mode-advanced" },
          ]}
          onChange={(mode) => writePolicyPatch({ mode })}
        />
      </div>

      <div className="border-t border-border pt-5">
        <SettingRow
          label="Expiry window"
          hint="How long pending approval cards and async grants remain valid (30 min – 24 h)."
          note={
            <>
              <span className="block">
                {preferences.asyncApprovals
                  ? interfaceText("approvalTimeoutNoteAsyncOn")
                  : interfaceText("approvalTimeoutNoteAsyncOff")}
              </span>
              <span className="block">{interfaceText("approvalTimeoutNoteRange")}</span>
            </>
          }
        >
          <Input
            id="approval-timeout-minutes"
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "minutes")}
            type="number"
            inputMode="numeric"
            min={MIN_APPROVAL_TIMEOUT_MINUTES}
            max={MAX_APPROVAL_TIMEOUT_MINUTES}
            step={1}
            value={minutesDraft}
            onChange={(event) => updateMinutes(event.target.value)}
            onBlur={restoreMinutesDraft}
            className="h-9 w-24"
          />
          <span className="text-sm text-muted-foreground">
            {interfaceText("approvalTimeoutMinutesUnit")}
          </span>
        </SettingRow>
      </div>

      {policy.mode === "simple" && (
        <div className="border-t border-border pt-5">
          <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="simpleTimeoutAction">
            <SettingsSelect
              ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "simpleTimeoutAction" }}
              label="On expiry"
              name="On expiry"
              value={policy.simple_timeout_action}
              rowClassName="flex max-w-2xl flex-wrap items-center justify-between gap-x-6 gap-y-2 text-ui"
              controlClassName="w-56"
              options={SIMPLE_TIMEOUT_OPTIONS}
              onChange={(value) =>
                writePolicyPatch({ simple_timeout_action: value as SimpleTimeoutAction })
              }
            />
          </SettingsOwner>
        </div>
      )}

      <div className="border-t border-border pt-5">
        <SettingRow
          label={interfaceText("approvalTimeoutStopLabel")}
          hint={interfaceText("approvalTimeoutStopHint")}
        >
          <Switch
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "stop")}
            checked={preferences.stopTurn}
            onCheckedChange={(enabled) => writePolicyPatch({ stop_turn: enabled })}
            className="shrink-0"
          />
        </SettingRow>
      </div>

      <div className="border-t border-border pt-5">
        <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="adviceSource">
          <SettingsSelect
            ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "adviceSource" }}
            label="Advice source"
            name="Advice source"
            value={policy.advice_source}
            rowClassName="flex max-w-2xl flex-wrap items-center justify-between gap-x-6 gap-y-2 text-ui"
            controlClassName="w-64"
            options={ADVICE_SOURCE_OPTIONS}
            onChange={(value) => writePolicyPatch({ advice_source: value as AdviceSource })}
          />
        </SettingsOwner>
        <p className="mt-1.5 text-sm text-muted-foreground">
          Configured model uses the auto reviewer provider and model settings below. Own session
          asks the running session to explain why it needs the operation (falling back to tool
          context when paused).
        </p>
      </div>

      <div className="border-t border-border pt-5">
        <SettingRow
          label="Route child approvals to parent first"
          hint="When enabled, child session approval requests offer to their parent session first."
        >
          <Switch
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "motherFirst")}
            checked={policy.mother_first_for_children}
            onCheckedChange={(enabled) => writePolicyPatch({ mother_first_for_children: enabled })}
            className="shrink-0"
          />
        </SettingRow>
      </div>

      <div className="border-t border-border pt-5">
        <SettingRow
          label={interfaceText("approvalTimeoutAsyncLabel")}
          hint={interfaceText("approvalTimeoutAsyncHint")}
        >
          <Switch
            {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "async")}
            checked={preferences.asyncApprovals}
            onCheckedChange={(enabled) => writePolicyPatch({ async_approvals: enabled })}
            className="shrink-0"
          />
        </SettingRow>
      </div>

      {policy.mode === "simple" ? (
        <div className="space-y-3 border-t border-border pt-5">
          <SettingRow
            label={interfaceText("approvalC4RedactedLabel")}
            hint="By default C4 secret requests are hidden from all agents. Enable to let agents see redacted fields and give advice only."
          >
            <Switch
              {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "c4Redacted")}
              checked={policy.c4_redacted_advice}
              onCheckedChange={(enabled) => writePolicyPatch({ c4_redacted_advice: enabled })}
              className="shrink-0"
            />
          </SettingRow>
          {hasC4Advice && (
            <p
              role="note"
              data-testid="c4-redacted-warning"
              className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-300"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>{interfaceText("approvalC4RedactedWarning")}</span>
            </p>
          )}
          <div
            data-testid="approval-simple-summary"
            className="rounded-md bg-muted/60 px-3 py-2 text-xs text-muted-foreground"
          >
            Simple preset: C1 Routine local → parent auto · C2/C3/C5 → advise only · C4 Secrets →{" "}
            {policy.c4_redacted_advice ? "advise (redacted first)" : "blind (hidden from agents)"}
          </div>
        </div>
      ) : (
        <div
          data-testid="approval-advanced-matrix"
          className="space-y-3 border-t border-border pt-5"
        >
          <div>
            <div className="text-ui font-medium">Per-class rules (C1–C5)</div>
            <p className="text-sm text-muted-foreground">
              C4 (Secrets) and C5 (Governance) are locked against auto-approval and timeout
              auto-approve.
            </p>
          </div>
          <div className="space-y-2">
            <div
              data-testid="approval-class-row-C1"
              className="grid grid-cols-1 gap-2 rounded-md border border-border p-3 md:grid-cols-[minmax(11rem,1.2fr)_repeat(3,minmax(0,1fr))] md:items-center"
            >
              <ApprovalClassRowHeader
                labelKey="approvalClassC1"
                summary="Read/inspect/local commands & tests"
                locked={HARD_LOCKED_APPROVAL_CLASSES.has("C1")}
              />
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c1Degree">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c1Degree" }}
                  label="C1 handling"
                  name="C1 handling"
                  value={policy.classes.C1.degree}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={DEGREE_ALL_OPTIONS}
                  onChange={(value) => updateClassRule("C1", { degree: value as ApprovalDegree })}
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c1Advice">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c1Advice" }}
                  label="C1 advice source"
                  name="C1 advice source"
                  value={policy.classes.C1.advice_source}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={CLASS_ADVICE_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C1", { advice_source: value as ClassAdviceSource })
                  }
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c1Timeout">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c1Timeout" }}
                  label="C1 on expiry"
                  name="C1 on expiry"
                  value={policy.classes.C1.timeout_action}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={TIMEOUT_ALL_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C1", { timeout_action: value as TimeoutAction })
                  }
                />
              </SettingsOwner>
            </div>

            <div
              data-testid="approval-class-row-C2"
              className="grid grid-cols-1 gap-2 rounded-md border border-border p-3 md:grid-cols-[minmax(11rem,1.2fr)_repeat(3,minmax(0,1fr))] md:items-center"
            >
              <ApprovalClassRowHeader
                labelKey="approvalClassC2"
                summary="Delete, overwrite, reset, DB migrations"
                locked={HARD_LOCKED_APPROVAL_CLASSES.has("C2")}
              />
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c2Degree">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c2Degree" }}
                  label="C2 handling"
                  name="C2 handling"
                  value={policy.classes.C2.degree}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={DEGREE_ALL_OPTIONS}
                  onChange={(value) => updateClassRule("C2", { degree: value as ApprovalDegree })}
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c2Advice">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c2Advice" }}
                  label="C2 advice source"
                  name="C2 advice source"
                  value={policy.classes.C2.advice_source}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={CLASS_ADVICE_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C2", { advice_source: value as ClassAdviceSource })
                  }
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c2Timeout">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c2Timeout" }}
                  label="C2 on expiry"
                  name="C2 on expiry"
                  value={policy.classes.C2.timeout_action}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={TIMEOUT_ALL_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C2", { timeout_action: value as TimeoutAction })
                  }
                />
              </SettingsOwner>
            </div>

            <div
              data-testid="approval-class-row-C3"
              className="grid grid-cols-1 gap-2 rounded-md border border-border p-3 md:grid-cols-[minmax(11rem,1.2fr)_repeat(3,minmax(0,1fr))] md:items-center"
            >
              <ApprovalClassRowHeader
                labelKey="approvalClassC3"
                summary="Network calls, pushes, PRs, external APIs"
                locked={HARD_LOCKED_APPROVAL_CLASSES.has("C3")}
              />
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c3Degree">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c3Degree" }}
                  label="C3 handling"
                  name="C3 handling"
                  value={policy.classes.C3.degree}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={DEGREE_ALL_OPTIONS}
                  onChange={(value) => updateClassRule("C3", { degree: value as ApprovalDegree })}
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c3Advice">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c3Advice" }}
                  label="C3 advice source"
                  name="C3 advice source"
                  value={policy.classes.C3.advice_source}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={CLASS_ADVICE_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C3", { advice_source: value as ClassAdviceSource })
                  }
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c3Timeout">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c3Timeout" }}
                  label="C3 on expiry"
                  name="C3 on expiry"
                  value={policy.classes.C3.timeout_action}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={TIMEOUT_ALL_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C3", { timeout_action: value as TimeoutAction })
                  }
                />
              </SettingsOwner>
            </div>

            <div
              data-testid="approval-class-row-C4"
              className="grid grid-cols-1 gap-2 rounded-md border border-border p-3 md:grid-cols-[minmax(11rem,1.2fr)_repeat(3,minmax(0,1fr))] md:items-center"
            >
              <ApprovalClassRowHeader
                labelKey="approvalClassC4"
                summary="Credentials, .env files, private keys, tokens"
                locked={HARD_LOCKED_APPROVAL_CLASSES.has("C4")}
              />
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c4Degree">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c4Degree" }}
                  label="C4 handling"
                  name="C4 handling"
                  value={policy.classes.C4.degree}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={DEGREE_LOCKED_OPTIONS}
                  onChange={(value) => updateClassRule("C4", { degree: value as ApprovalDegree })}
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c4Advice">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c4Advice" }}
                  label="C4 advice source"
                  name="C4 advice source"
                  value={policy.classes.C4.advice_source}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={CLASS_ADVICE_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C4", { advice_source: value as ClassAdviceSource })
                  }
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c4Timeout">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c4Timeout" }}
                  label="C4 on expiry"
                  name="C4 on expiry"
                  value={policy.classes.C4.timeout_action}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={TIMEOUT_LOCKED_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C4", { timeout_action: value as TimeoutAction })
                  }
                />
              </SettingsOwner>
            </div>

            <div
              data-testid="approval-class-row-C5"
              className="grid grid-cols-1 gap-2 rounded-md border border-border p-3 md:grid-cols-[minmax(11rem,1.2fr)_repeat(3,minmax(0,1fr))] md:items-center"
            >
              <ApprovalClassRowHeader
                labelKey="approvalClassC5"
                summary="Host restarts, policies, standing grants, user-only tools"
                locked={HARD_LOCKED_APPROVAL_CLASSES.has("C5")}
              />
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c5Degree">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c5Degree" }}
                  label="C5 handling"
                  name="C5 handling"
                  value={policy.classes.C5.degree}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={DEGREE_LOCKED_OPTIONS}
                  onChange={(value) => updateClassRule("C5", { degree: value as ApprovalDegree })}
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c5Advice">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c5Advice" }}
                  label="C5 advice source"
                  name="C5 advice source"
                  value={policy.classes.C5.advice_source}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={CLASS_ADVICE_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C5", { advice_source: value as ClassAdviceSource })
                  }
                />
              </SettingsOwner>
              <SettingsOwner entry={APPROVAL_TIMEOUT_ENTRY} part="c5Timeout">
                <SettingsSelect
                  ownership={{ entry: APPROVAL_TIMEOUT_ENTRY, part: "c5Timeout" }}
                  label="C5 on expiry"
                  name="C5 on expiry"
                  value={policy.classes.C5.timeout_action}
                  rowClassName="[&>label]:sr-only flex flex-col"
                  controlClassName="h-8 w-full text-xs"
                  options={TIMEOUT_LOCKED_OPTIONS}
                  onChange={(value) =>
                    updateClassRule("C5", { timeout_action: value as TimeoutAction })
                  }
                />
              </SettingsOwner>
            </div>
          </div>
          {hasRiskyTimeoutApprove && (
            <p
              role="note"
              data-testid="c2-c3-timeout-approve-warning"
              className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-300"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>{interfaceText("approvalC2C3TimeoutApproveWarning")}</span>
            </p>
          )}
          {hasC4Advice && (
            <p
              role="note"
              data-testid="c4-redacted-warning"
              className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-300"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>{interfaceText("approvalC4RedactedWarning")}</span>
            </p>
          )}
        </div>
      )}
    </section>
  );
}
