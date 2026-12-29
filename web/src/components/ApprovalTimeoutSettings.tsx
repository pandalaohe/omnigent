import { useEffect, useId, useRef, useState } from "react";
import { LockIcon, TriangleAlertIcon } from "lucide-react";

import { useApprovalTimeoutPreferences } from "@/hooks/useApprovalTimeoutPreferences";
import {
  APPROVAL_TIMEOUT_CHANGED_EVENT,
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
import { authenticatedFetch } from "@/lib/identity";
import { USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT } from "@/lib/userPreferencesSync";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Segmented } from "@/components/ui/segmented";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { SettingRow } from "@/components/SettingsFields";
import { SettingsSelect } from "@/components/VoiceInputSettings";
import { APPROVAL_TIMEOUT_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsEntryLabel } from "@/pages/settings/search/SettingsItem";
import { SettingsOwner } from "@/pages/settings/search/settingsOwnership";

const parentApprovalPreferencePath = "/v1/me/parent-approval-preference";
const parentApprovalClasses = ["C1", "C2", "C3", "C4", "C5"] as const;
const parentApprovalLevels = ["hidden", "advice", "approve"] as const;
const parentHighRiskCategories = [
  "destructive_ops",
  "external_actions",
  "secrets_credentials",
  "governance_controls",
] as const;
type ParentApprovalClass = (typeof parentApprovalClasses)[number];
type ParentApprovalLevel = (typeof parentApprovalLevels)[number];
type ParentApprovalLevels = Record<ParentApprovalClass, ParentApprovalLevel>;
type ParentHighRiskCategory = (typeof parentHighRiskCategories)[number];

const levelRank: Record<ParentApprovalLevel, number> = {
  hidden: 0,
  advice: 1,
  approve: 2,
};

const parentApprovalConstraints = {
  none: null,
  routing_off: "parentApprovalRoutingOff",
  restricted: "parentApprovalRestricted",
  unavailable: "parentApprovalUnavailable",
} as const;
const parentApprovalFeedback = {
  loading: "parentApprovalLoading",
  saving: "parentApprovalSaving",
  saved: "parentApprovalSaved",
  revoked: "parentApprovalRevoked",
  loadFailed: "parentApprovalLoadFailed",
  saveFailed: "parentApprovalSaveFailed",
  readbackFailed: "parentApprovalReadbackFailed",
  conflict: "parentApprovalConflict",
  stale: "parentApprovalStale",
} as const;

const parentLevelLabelKey: Record<
  ParentApprovalLevel,
  "parentApprovalLevelHidden" | "parentApprovalLevelAdvice" | "parentApprovalLevelApprove"
> = {
  hidden: "parentApprovalLevelHidden",
  advice: "parentApprovalLevelAdvice",
  approve: "parentApprovalLevelApprove",
};

const parentClassLabelKey: Record<
  ParentApprovalClass,
  "approvalClassC1" | "approvalClassC2" | "approvalClassC3" | "approvalClassC4" | "approvalClassC5"
> = {
  C1: "approvalClassC1",
  C2: "approvalClassC2",
  C3: "approvalClassC3",
  C4: "approvalClassC4",
  C5: "approvalClassC5",
};

const parentClassPartKey: Record<
  ParentApprovalClass,
  "parentLevelC1" | "parentLevelC2" | "parentLevelC3" | "parentLevelC4" | "parentLevelC5"
> = {
  C1: "parentLevelC1",
  C2: "parentLevelC2",
  C3: "parentLevelC3",
  C4: "parentLevelC4",
  C5: "parentLevelC5",
};

const parentHighRiskLabelKey: Record<
  ParentHighRiskCategory,
  | "parentHighRiskDestructiveOps"
  | "parentHighRiskExternalActions"
  | "parentHighRiskSecretsCredentials"
  | "parentHighRiskGovernanceControls"
> = {
  destructive_ops: "parentHighRiskDestructiveOps",
  external_actions: "parentHighRiskExternalActions",
  secrets_credentials: "parentHighRiskSecretsCredentials",
  governance_controls: "parentHighRiskGovernanceControls",
};

const allHiddenLevels: ParentApprovalLevels = {
  C1: "hidden",
  C2: "hidden",
  C3: "hidden",
  C4: "hidden",
  C5: "hidden",
};

const DEFAULT_GUIDANCE_MAX_CHARS = 2000;

interface ParentApprovalPreference {
  version?: number;
  enabled: boolean;
  has_explicit_levels?: boolean;
  has_explicit_high_risk_categories?: boolean;
  high_risk_categories?: ParentHighRiskCategory[];
  available_high_risk_categories?: ParentHighRiskCategory[];
  levels?: ParentApprovalLevels;
  offer_guidance?: string | null;
  decline_guidance?: string | null;
  default_offer_guidance?: string;
  default_decline_guidance?: string;
  guidance_max_chars?: number;
  revision: string;
  eligible_classes: ParentApprovalClass[];
  constraint: keyof typeof parentApprovalConstraints;
}

function hasUnsafeGuidanceChar(text: string): boolean {
  return Array.from(text).some((character) => {
    const code = character.codePointAt(0)!;
    return (
      (code < 32 && code !== 9 && code !== 10) ||
      (code >= 0x7f && code <= 0x9f) ||
      code === 0xfeff ||
      (code >= 0x202a && code <= 0x202e) ||
      (code >= 0x2066 && code <= 0x2069) ||
      (code >= 0xd800 && code <= 0xdfff)
    );
  });
}

function normalizeGuidanceDraft(value: string | null): string | null {
  if (value === null) return null;
  const normalized = value.replace(/\r\n?/g, "\n");
  if (normalized === "") return "";
  return normalized.trim();
}

function trimmedGuidanceLength(draft: string | null, fallback: string): number {
  const normalized = normalizeGuidanceDraft(draft);
  return Array.from(normalized ?? fallback).length;
}

function validateGuidanceDraft(
  value: string | null,
  maxChars: number,
):
  | "parentApprovalGuidanceUnsafe"
  | "parentApprovalGuidanceWhitespace"
  | "parentApprovalGuidanceTooLong"
  | null {
  if (value === null || value === "") return null;
  const normalized = value.replace(/\r\n?/g, "\n");
  if (hasUnsafeGuidanceChar(normalized)) return "parentApprovalGuidanceUnsafe";
  const cleaned = normalized.trim();
  if (!cleaned) return "parentApprovalGuidanceWhitespace";
  if (Array.from(cleaned).length > maxChars) return "parentApprovalGuidanceTooLong";
  return null;
}

function guidanceModeKey(
  value: string | null,
):
  | "parentApprovalGuidanceModeDefault"
  | "parentApprovalGuidanceModeOff"
  | "parentApprovalGuidanceModeCustom" {
  if (value === null) return "parentApprovalGuidanceModeDefault";
  if (value === "") return "parentApprovalGuidanceModeOff";
  return "parentApprovalGuidanceModeCustom";
}

function isValidLevelsMap(value: unknown): value is ParentApprovalLevels {
  if (!value || typeof value !== "object") return false;
  const record = value as Record<string, unknown>;
  return parentApprovalClasses.every(
    (cls) =>
      typeof record[cls] === "string" &&
      parentApprovalLevels.includes(record[cls] as ParentApprovalLevel),
  );
}

function cloneLevels(levels: ParentApprovalLevels): ParentApprovalLevels {
  return { C1: levels.C1, C2: levels.C2, C3: levels.C3, C4: levels.C4, C5: levels.C5 };
}

function changedClasses(
  saved: ParentApprovalLevels,
  draft: ParentApprovalLevels,
): { cls: ParentApprovalClass; from: ParentApprovalLevel; to: ParentApprovalLevel }[] {
  return parentApprovalClasses
    .filter((cls) => saved[cls] !== draft[cls])
    .map((cls) => ({ cls, from: saved[cls], to: draft[cls] }));
}

function hasLevelExpansion(saved: ParentApprovalLevels, draft: ParentApprovalLevels): boolean {
  return parentApprovalClasses.some((cls) => levelRank[draft[cls]] > levelRank[saved[cls]]);
}

function isValidHighRiskList(value: unknown): value is ParentHighRiskCategory[] {
  return (
    Array.isArray(value) &&
    value.every(
      (item) =>
        typeof item === "string" &&
        parentHighRiskCategories.includes(item as ParentHighRiskCategory),
    )
  );
}

function normalizeHighRisk(categories: ParentHighRiskCategory[]): ParentHighRiskCategory[] {
  return parentHighRiskCategories.filter((cat) => categories.includes(cat));
}

function sameHighRisk(a: ParentHighRiskCategory[], b: ParentHighRiskCategory[]): boolean {
  const left = normalizeHighRisk(a);
  const right = normalizeHighRisk(b);
  return left.length === right.length && left.every((cat, idx) => cat === right[idx]);
}

function hasHighRiskExpansion(
  saved: ParentHighRiskCategory[],
  draft: ParentHighRiskCategory[],
): boolean {
  return saved.some((cat) => !draft.includes(cat));
}

async function readParentApprovalPreference(
  signal?: AbortSignal,
): Promise<ParentApprovalPreference> {
  const response = await authenticatedFetch(parentApprovalPreferencePath, {
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw new Error("Could not read parent approval preference");
  const preference = (await response.json()) as ParentApprovalPreference | null;
  if (
    typeof preference?.enabled !== "boolean" ||
    typeof preference.revision !== "string" ||
    !Array.isArray(preference.eligible_classes) ||
    !preference.eligible_classes.every((value) => parentApprovalClasses.includes(value)) ||
    !Object.hasOwn(parentApprovalConstraints, preference.constraint) ||
    (preference.levels !== undefined && !isValidLevelsMap(preference.levels)) ||
    (preference.has_explicit_high_risk_categories !== undefined &&
      typeof preference.has_explicit_high_risk_categories !== "boolean") ||
    (preference.high_risk_categories !== undefined &&
      !isValidHighRiskList(preference.high_risk_categories)) ||
    (preference.available_high_risk_categories !== undefined &&
      !isValidHighRiskList(preference.available_high_risk_categories)) ||
    (preference.offer_guidance !== undefined &&
      preference.offer_guidance !== null &&
      typeof preference.offer_guidance !== "string") ||
    (preference.decline_guidance !== undefined &&
      preference.decline_guidance !== null &&
      typeof preference.decline_guidance !== "string") ||
    (preference.default_offer_guidance !== undefined &&
      typeof preference.default_offer_guidance !== "string") ||
    (preference.default_decline_guidance !== undefined &&
      typeof preference.default_decline_guidance !== "string") ||
    (preference.guidance_max_chars !== undefined &&
      (typeof preference.guidance_max_chars !== "number" ||
        !Number.isInteger(preference.guidance_max_chars) ||
        preference.guidance_max_chars <= 0))
  ) {
    throw new Error("Invalid parent approval preference");
  }
  return preference;
}

function ParentApprovalPreferenceSetting() {
  const confirmId = useId();
  const offerGuidanceId = useId();
  const declineGuidanceId = useId();
  const [preference, setPreference] = useState<ParentApprovalPreference | null>(null);
  const [draft, setDraft] = useState<ParentApprovalLevels | null>(null);
  const [highRiskDraft, setHighRiskDraft] = useState<ParentHighRiskCategory[]>([]);
  const [offerGuidanceDraft, setOfferGuidanceDraft] = useState<string | null>(null);
  const [declineGuidanceDraft, setDeclineGuidanceDraft] = useState<string | null>(null);
  const [serverGuidanceErrors, setServerGuidanceErrors] = useState<{
    offer?: "parentApprovalGuidanceSecret" | "parentApprovalGuidanceUnsafe";
    decline?: "parentApprovalGuidanceSecret" | "parentApprovalGuidanceUnsafe";
  } | null>(null);
  const [confirmExpansion, setConfirmExpansion] = useState(false);
  const [feedback, setFeedback] = useState<keyof typeof parentApprovalFeedback | null>("loading");
  const [reload, setReload] = useState(0);
  const generation = useRef(0);
  const patchPending = useRef(false);
  const rulesChanged = useRef(false);

  useEffect(() => {
    function changed() {
      rulesChanged.current = true;
      if (patchPending.current) return;
      generation.current++;
      setFeedback("stale");
    }
    function synced(event: Event) {
      if ((event as CustomEvent).detail?.namespace !== "approval_timeout") return;
      rulesChanged.current = false;
      // The mandatory GET after PATCH will already include this acknowledgement.
      if (patchPending.current) return;
      generation.current++;
      setFeedback("loading");
      setReload((value) => value + 1);
    }
    window.addEventListener(APPROVAL_TIMEOUT_CHANGED_EVENT, changed);
    window.addEventListener(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, synced);
    return () => {
      window.removeEventListener(APPROVAL_TIMEOUT_CHANGED_EVENT, changed);
      window.removeEventListener(USER_PREFERENCES_PATCH_ACKNOWLEDGED_EVENT, synced);
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const version = generation.current;
    void readParentApprovalPreference(controller.signal).then(
      (current) => {
        if (controller.signal.aborted || version !== generation.current) return;
        setPreference(current);
        setDraft(current.levels ? cloneLevels(current.levels) : null);
        setHighRiskDraft(normalizeHighRisk(current.high_risk_categories ?? []));
        setOfferGuidanceDraft(current.offer_guidance ?? null);
        setDeclineGuidanceDraft(current.decline_guidance ?? null);
        setServerGuidanceErrors(null);
        setConfirmExpansion(false);
        setFeedback(null);
      },
      () => {
        if (!controller.signal.aborted && version === generation.current) setFeedback("loadFailed");
      },
    );
    return () => controller.abort();
  }, [reload]);

  function editDraft(next: ParentApprovalLevels) {
    setDraft(next);
    setConfirmExpansion(false);
  }

  function editHighRiskDraft(next: ParentHighRiskCategory[]) {
    setHighRiskDraft(normalizeHighRisk(next));
    setConfirmExpansion(false);
  }

  function applyBulk(level: ParentApprovalLevel) {
    editDraft({ C1: level, C2: level, C3: level, C4: level, C5: level });
  }

  async function submitChanges({ revokeAll = false } = {}) {
    if (!preference || !preference.levels || !draft || patchPending.current) return;
    const savedOffer = preference.offer_guidance ?? null;
    const savedDecline = preference.decline_guidance ?? null;
    const hasHighRiskSupport = Array.isArray(preference.available_high_risk_categories);
    const savedHR = normalizeHighRisk(preference.high_risk_categories ?? []);
    const availHR = normalizeHighRisk(preference.available_high_risk_categories ?? []);
    const nextLevels = revokeAll ? allHiddenLevels : draft;
    const levelsChanged = revokeAll || changedClasses(preference.levels, nextLevels).length > 0;
    const nextHighRisk = revokeAll ? [...availHR] : normalizeHighRisk(highRiskDraft);
    const highRiskChanged =
      hasHighRiskSupport && (revokeAll || !sameHighRisk(savedHR, nextHighRisk));
    const includeHighRisk =
      hasHighRiskSupport &&
      (highRiskChanged || (levelsChanged && !preference.has_explicit_high_risk_categories));
    const normalizedOffer = revokeAll ? savedOffer : normalizeGuidanceDraft(offerGuidanceDraft);
    const normalizedDecline = revokeAll
      ? savedDecline
      : normalizeGuidanceDraft(declineGuidanceDraft);
    const offerChanged = !revokeAll && normalizedOffer !== savedOffer;
    const declineChanged = !revokeAll && normalizedDecline !== savedDecline;
    const maxChars = preference.guidance_max_chars ?? DEFAULT_GUIDANCE_MAX_CHARS;
    if (
      !revokeAll &&
      (validateGuidanceDraft(offerGuidanceDraft, maxChars) !== null ||
        validateGuidanceDraft(declineGuidanceDraft, maxChars) !== null)
    ) {
      return;
    }
    if (!revokeAll && !levelsChanged && !highRiskChanged && !offerChanged && !declineChanged)
      return;
    const expands =
      !revokeAll &&
      ((levelsChanged && hasLevelExpansion(preference.levels, nextLevels)) ||
        (highRiskChanged && hasHighRiskExpansion(savedHR, nextHighRisk)));
    if (expands && !confirmExpansion) return;
    patchPending.current = true;
    const version = ++generation.current;
    setServerGuidanceErrors(null);
    setFeedback("saving");
    const payload: {
      levels?: ParentApprovalLevels;
      high_risk_categories?: ParentHighRiskCategory[];
      offer_guidance?: string | null;
      decline_guidance?: string | null;
      expected_revision: string;
      confirm_expansion?: boolean;
    } = levelsChanged
      ? { levels: nextLevels, expected_revision: preference.revision }
      : { expected_revision: preference.revision };
    if (includeHighRisk) payload.high_risk_categories = nextHighRisk;
    if (offerChanged) payload.offer_guidance = normalizedOffer;
    if (declineChanged) payload.decline_guidance = normalizedDecline;
    if (expands) payload.confirm_expansion = true;
    let committedRevision: unknown;
    try {
      const response = await authenticatedFetch(parentApprovalPreferencePath, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (version !== generation.current) return;
      if (!response.ok) {
        if (response.status === 422) {
          const errBody = (await response.json().catch(() => null)) as {
            detail?: { code?: string; field?: string | null };
          } | null;
          if (version !== generation.current) return;
          const detail = errBody?.detail;
          if (
            detail &&
            typeof detail === "object" &&
            (detail.code === "guidance_contains_secret" || detail.code === "invalid_guidance")
          ) {
            const key =
              detail.code === "guidance_contains_secret"
                ? "parentApprovalGuidanceSecret"
                : "parentApprovalGuidanceUnsafe";
            setServerGuidanceErrors(
              detail.field === "offer_guidance"
                ? { offer: key }
                : detail.field === "decline_guidance"
                  ? { decline: key }
                  : { offer: key, decline: key },
            );
            setConfirmExpansion(false);
            setFeedback(null);
            return;
          }
        }
        setConfirmExpansion(false);
        setFeedback(response.status === 409 ? "conflict" : "saveFailed");
        return;
      }
      // An unavailable policy masks every level as hidden, even after a concurrent grant.
      committedRevision = (await response.json().catch(() => null))?.revision;
    } catch {
      if (version === generation.current) {
        setConfirmExpansion(false);
        setFeedback("saveFailed");
      }
      return;
    } finally {
      patchPending.current = false;
    }
    try {
      const current = await readParentApprovalPreference();
      if (version !== generation.current) return;
      setPreference(current);
      setConfirmExpansion(false);
      const levelsMatch =
        !levelsChanged ||
        (current.levels !== undefined && changedClasses(current.levels, nextLevels).length === 0);
      const highRiskMatches =
        !includeHighRisk ||
        (current.has_explicit_high_risk_categories === true &&
          sameHighRisk(current.high_risk_categories ?? [], nextHighRisk));
      const offerMatches = !offerChanged || (current.offer_guidance ?? null) === normalizedOffer;
      const declineMatches =
        !declineChanged || (current.decline_guidance ?? null) === normalizedDecline;
      const fullMatch =
        revokeAll ||
        !fullDraft ||
        (current.has_explicit_levels === true &&
          current.high_risk_categories?.length === 0 &&
          parentApprovalClasses.every((cls) => current.levels?.[cls] === "approve"));
      const matches =
        current.revision === committedRevision &&
        (!revokeAll || !current.enabled) &&
        fullMatch &&
        levelsMatch &&
        highRiskMatches &&
        offerMatches &&
        declineMatches;
      if (matches) {
        setDraft(current.levels ? cloneLevels(current.levels) : null);
        setHighRiskDraft(normalizeHighRisk(current.high_risk_categories ?? []));
        setOfferGuidanceDraft(current.offer_guidance ?? null);
        setDeclineGuidanceDraft(current.decline_guidance ?? null);
      }
      setFeedback(
        rulesChanged.current ? "stale" : !matches ? "conflict" : revokeAll ? "revoked" : "saved",
      );
    } catch {
      if (version === generation.current) setFeedback("readbackFailed");
    }
  }

  const busy = feedback === "loading" || feedback === "saving";
  const failed = feedback !== null && !busy && feedback !== "saved" && feedback !== "revoked";
  const constraint = preference && parentApprovalConstraints[preference.constraint];
  const policyUnavailable = preference?.constraint === "unavailable";
  // An unreadable policy can still have a saved grant that the owner can revoke.
  const unavailable = policyUnavailable && !preference.enabled && !preference.has_explicit_levels;
  const savedLevels = preference?.levels;
  const legacyServer = preference !== null && !savedLevels;
  const supportsGuidance =
    preference?.default_offer_guidance !== undefined &&
    preference?.default_decline_guidance !== undefined;
  const guidanceMaxChars = preference?.guidance_max_chars ?? DEFAULT_GUIDANCE_MAX_CHARS;
  const savedOfferGuidance = preference?.offer_guidance ?? null;
  const savedDeclineGuidance = preference?.decline_guidance ?? null;
  const offerGuidanceError =
    (supportsGuidance ? validateGuidanceDraft(offerGuidanceDraft, guidanceMaxChars) : null) ??
    serverGuidanceErrors?.offer ??
    null;
  const declineGuidanceError =
    (supportsGuidance ? validateGuidanceDraft(declineGuidanceDraft, guidanceMaxChars) : null) ??
    serverGuidanceErrors?.decline ??
    null;
  const offerGuidanceDirty =
    supportsGuidance && normalizeGuidanceDraft(offerGuidanceDraft) !== savedOfferGuidance;
  const declineGuidanceDirty =
    supportsGuidance && normalizeGuidanceDraft(declineGuidanceDraft) !== savedDeclineGuidance;
  const supportsHighRisk = Array.isArray(preference?.available_high_risk_categories);
  const availableHighRisk = normalizeHighRisk(preference?.available_high_risk_categories ?? []);
  const savedHighRisk = normalizeHighRisk(preference?.high_risk_categories ?? []);
  const supportsFull =
    preference?.version === 2 &&
    preference.high_risk_categories !== undefined &&
    availableHighRisk.length === parentHighRiskCategories.length;
  const fullDraft =
    supportsFull &&
    highRiskDraft.length === 0 &&
    parentApprovalClasses.every((cls) => draft?.[cls] === "approve");
  const highRiskAdded = supportsHighRisk
    ? highRiskDraft.filter((cat) => !savedHighRisk.includes(cat))
    : [];
  const highRiskRemoved = supportsHighRisk
    ? savedHighRisk.filter((cat) => !highRiskDraft.includes(cat))
    : [];
  const highRiskDirty = supportsHighRisk && !sameHighRisk(savedHighRisk, highRiskDraft);
  const changes = savedLevels && draft ? changedClasses(savedLevels, draft) : [];
  const isDirty = changes.length > 0 || highRiskDirty || offerGuidanceDirty || declineGuidanceDirty;
  const expansionPending =
    (savedLevels && draft ? hasLevelExpansion(savedLevels, draft) : false) ||
    (supportsHighRisk && hasHighRiskExpansion(savedHighRisk, highRiskDraft));
  const anyDelegated = savedLevels
    ? parentApprovalClasses.some((cls) => savedLevels[cls] !== "hidden")
    : false;
  const controlsDisabled =
    !savedLevels || !draft || busy || policyUnavailable || feedback === "stale";
  const saveDisabled =
    controlsDisabled ||
    !isDirty ||
    failed ||
    offerGuidanceError !== null ||
    declineGuidanceError !== null ||
    (expansionPending && !confirmExpansion);
  const statusKey =
    preference?.constraint === "routing_off"
      ? "parentApprovalOff"
      : preference?.constraint === "none"
        ? "parentApprovalOn"
        : anyDelegated
          ? "parentApprovalLimited"
          : "parentApprovalOff";
  const levelOptions = parentApprovalLevels.map((value) => ({
    value,
    label: interfaceText(parentLevelLabelKey[value]),
    testId: `parent-level-option-${value}`,
  }));

  return (
    <div
      className="max-w-2xl space-y-3 border-t border-border pt-5"
      data-testid="parent-approval-preference"
    >
      <div className="space-y-1">
        <div className="text-ui font-medium">{interfaceText("parentApprovalPreferenceLabel")}</div>
        <p className="text-sm text-muted-foreground">{interfaceText("parentApprovalScope")}</p>
      </div>

      {preference && !failed && feedback !== "loading" && (
        <div className="space-y-1 rounded-md bg-muted/60 px-3 py-2 text-sm" aria-live="polite">
          {!policyUnavailable && <p className="font-medium">{interfaceText(statusKey)}</p>}
          {constraint && <p className="text-muted-foreground">{interfaceText(constraint)}</p>}
          {preference.has_explicit_levels && !policyUnavailable && (
            <p data-testid="parent-approval-coverage">
              {preference.eligible_classes.length
                ? interfaceText("parentApprovalCoverage", {
                    classes: preference.eligible_classes.join(", "),
                  })
                : interfaceText("parentApprovalNone")}
            </p>
          )}
        </div>
      )}

      {legacyServer ? (
        <p
          role="note"
          data-testid="parent-approval-legacy-notice"
          className="rounded-md border border-border bg-muted/60 px-3 py-2 text-xs text-muted-foreground"
        >
          {interfaceText("parentApprovalLegacyHost")}
        </p>
      ) : (
        savedLevels &&
        draft && (
          <>
            {supportsFull && (
              <div className="space-y-2">
                <Button
                  {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentFull")}
                  type="button"
                  className="min-h-11 h-auto max-w-full whitespace-normal md:min-h-8"
                  disabled={
                    controlsDisabled ||
                    failed ||
                    fullDraft ||
                    preference.constraint === "routing_off"
                  }
                  onClick={() => {
                    applyBulk("approve");
                    editHighRiskDraft([]);
                  }}
                >
                  {APPROVAL_TIMEOUT_ENTRY.parts.parentFull}
                </Button>
                <p className="text-sm text-muted-foreground">
                  {interfaceText("parentApprovalFullEffect")}
                </p>
                <p className="text-xs text-muted-foreground">
                  {interfaceText("parentApprovalPersonal")}
                </p>
              </div>
            )}
            <p className="text-xs text-muted-foreground">{interfaceText("parentApprovalLegend")}</p>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs font-medium text-muted-foreground">
                {interfaceText("parentApprovalBulkLabel")}
              </span>
              <div className="flex flex-wrap gap-1.5">
                <Button
                  {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentBulkHidden")}
                  type="button"
                  variant="outline"
                  size="sm"
                  className="min-h-11 md:min-h-8"
                  disabled={controlsDisabled}
                  onClick={() => applyBulk("hidden")}
                >
                  {APPROVAL_TIMEOUT_ENTRY.parts.parentBulkHidden}
                </Button>
                <Button
                  {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentBulkAdvice")}
                  type="button"
                  variant="outline"
                  size="sm"
                  className="min-h-11 md:min-h-8"
                  disabled={controlsDisabled}
                  onClick={() => applyBulk("advice")}
                >
                  {APPROVAL_TIMEOUT_ENTRY.parts.parentBulkAdvice}
                </Button>
                <Button
                  {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentBulkApprove")}
                  type="button"
                  variant="outline"
                  size="sm"
                  className="min-h-11 md:min-h-8"
                  disabled={controlsDisabled}
                  onClick={() => applyBulk("approve")}
                >
                  {APPROVAL_TIMEOUT_ENTRY.parts.parentBulkApprove}
                </Button>
              </div>
            </div>

            <div
              className="space-y-1.5 rounded-md border border-border p-2.5"
              data-testid="parent-approval-preview"
            >
              {parentApprovalClasses.map((cls) => (
                <div
                  key={cls}
                  data-testid={`parent-level-row-${cls}`}
                  className="flex flex-col gap-2 rounded px-1.5 py-1.5 sm:flex-row sm:items-center sm:justify-between sm:gap-4"
                >
                  <div className="min-w-0">
                    <div className="text-sm font-medium">
                      {interfaceText(parentClassLabelKey[cls])}
                    </div>
                    {cls === "C4" && (
                      <p className="text-xs text-muted-foreground">
                        {interfaceText("parentApprovalC4Note")}
                      </p>
                    )}
                    {cls === "C5" && (
                      <p className="text-xs text-muted-foreground">
                        {interfaceText("parentApprovalC5Note")}
                      </p>
                    )}
                  </div>
                  <div className="shrink-0">
                    <Segmented<ParentApprovalLevel>
                      {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, parentClassPartKey[cls])}
                      label={APPROVAL_TIMEOUT_ENTRY.parts[parentClassPartKey[cls]]}
                      value={draft[cls]}
                      compact
                      disabled={controlsDisabled}
                      options={levelOptions.map((opt) => ({
                        ...opt,
                        testId: `parent-level-${cls}-${opt.value}`,
                      }))}
                      onChange={(level) => editDraft({ ...draft, [cls]: level })}
                    />
                  </div>
                </div>
              ))}
            </div>

            {supportsHighRisk && (
              <div
                className="space-y-2.5 rounded-md border border-border p-3"
                data-testid="parent-high-risk-section"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="space-y-0.5">
                    <div className="text-sm font-medium">
                      {interfaceText("parentHighRiskTitle")}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      {interfaceText("parentHighRiskScopeNote")}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <Button
                      {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentHighRiskClearAll")}
                      type="button"
                      variant="outline"
                      size="sm"
                      data-testid="parent-high-risk-clear-all"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || highRiskDraft.length === 0}
                      onClick={() => editHighRiskDraft([])}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentHighRiskClearAll}
                    </Button>
                    <Button
                      {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentHighRiskSelectAll")}
                      type="button"
                      variant="outline"
                      size="sm"
                      data-testid="parent-high-risk-select-all"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || sameHighRisk(highRiskDraft, availableHighRisk)}
                      onClick={() => editHighRiskDraft(availableHighRisk)}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentHighRiskSelectAll}
                    </Button>
                  </div>
                </div>
                <div className="grid gap-1.5 sm:grid-cols-2">
                  {availableHighRisk.map((cat) => {
                    const checked = highRiskDraft.includes(cat);
                    return (
                      <label
                        key={cat}
                        className="flex min-h-11 cursor-pointer items-center gap-2 rounded border border-border/70 px-2.5 py-1.5 text-xs md:min-h-9"
                      >
                        <input
                          {...settingsControlProps(
                            APPROVAL_TIMEOUT_ENTRY,
                            parentHighRiskLabelKey[cat],
                          )}
                          type="checkbox"
                          data-testid={`parent-high-risk-${cat}`}
                          checked={checked}
                          disabled={controlsDisabled}
                          onChange={(event) => {
                            const next = event.target.checked
                              ? [...highRiskDraft, cat]
                              : highRiskDraft.filter((item) => item !== cat);
                            editHighRiskDraft(next);
                          }}
                          className="size-4 shrink-0"
                        />
                        <span>{interfaceText(parentHighRiskLabelKey[cat])}</span>
                      </label>
                    );
                  })}
                </div>
                <p
                  className="text-xs text-muted-foreground"
                  data-testid="parent-high-risk-saved-state"
                >
                  {savedHighRisk.length === 0
                    ? interfaceText("parentHighRiskSavedEmpty")
                    : interfaceText("parentHighRiskSavedList", {
                        categories: savedHighRisk
                          .map((cat) => interfaceText(parentHighRiskLabelKey[cat]))
                          .join(", "),
                      })}
                </p>
              </div>
            )}

            {isDirty && (
              <div
                data-testid="parent-approval-diff"
                className="space-y-1 rounded-md bg-muted/60 px-3 py-2 text-xs"
              >
                <p className="font-medium">{interfaceText("parentApprovalChangesTitle")}</p>
                {fullDraft && expansionPending && (
                  <p>{interfaceText("parentApprovalFullEffect")}</p>
                )}
                <ul className="space-y-0.5 text-muted-foreground">
                  {changes.map(({ cls, from, to }) => (
                    <li key={cls}>
                      {interfaceText(parentClassLabelKey[cls])}:{" "}
                      {interfaceText(parentLevelLabelKey[from])} →{" "}
                      {interfaceText(parentLevelLabelKey[to])}
                    </li>
                  ))}
                  {highRiskAdded.length > 0 && (
                    <li>
                      {interfaceText("parentHighRiskDiffAdded", {
                        categories: highRiskAdded
                          .map((cat) => interfaceText(parentHighRiskLabelKey[cat]))
                          .join(", "),
                      })}
                    </li>
                  )}
                  {highRiskRemoved.length > 0 && (
                    <li>
                      {interfaceText("parentHighRiskDiffRemoved", {
                        categories: highRiskRemoved
                          .map((cat) => interfaceText(parentHighRiskLabelKey[cat]))
                          .join(", "),
                      })}
                    </li>
                  )}
                </ul>
              </div>
            )}

            {expansionPending && (
              <label
                htmlFor={confirmId}
                data-testid="parent-approval-confirm-expansion"
                className="flex min-h-11 cursor-pointer items-start gap-2.5 rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-900 dark:text-amber-200"
              >
                <input
                  {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentConfirmExpansion")}
                  id={confirmId}
                  type="checkbox"
                  checked={confirmExpansion}
                  disabled={controlsDisabled}
                  onChange={(event) => setConfirmExpansion(event.target.checked)}
                  className="mt-0.5 size-4 shrink-0"
                />
                <span>{interfaceText("parentApprovalExpansionConfirm")}</span>
              </label>
            )}

            {supportsGuidance && (
              <div
                className="space-y-4 rounded-md border border-border p-3"
                data-testid="parent-approval-guidance-section"
              >
                <div className="space-y-0.5">
                  <div className="text-sm font-medium">
                    {interfaceText("parentApprovalGuidanceTitle")}
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {interfaceText("parentApprovalGuidanceFrameNote")}
                  </p>
                </div>

                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label htmlFor={offerGuidanceId} className="text-sm font-medium">
                      {interfaceText("parentOfferGuidanceLabel")}
                    </label>
                    <span className="text-xs text-muted-foreground">
                      {interfaceText(guidanceModeKey(offerGuidanceDraft))} ·{" "}
                      {trimmedGuidanceLength(
                        offerGuidanceDraft,
                        preference.default_offer_guidance ?? "",
                      )}{" "}
                      / {guidanceMaxChars}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {interfaceText("parentOfferGuidanceHint")}
                  </p>
                  <Textarea
                    {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentOfferGuidance")}
                    id={offerGuidanceId}
                    data-testid="parent-offer-guidance-input"
                    rows={3}
                    aria-invalid={offerGuidanceError !== null}
                    disabled={controlsDisabled}
                    value={offerGuidanceDraft ?? preference.default_offer_guidance ?? ""}
                    onChange={(event) => {
                      const next = event.target.value.replaceAll("\0", "");
                      const defaultText = preference.default_offer_guidance ?? "";
                      setOfferGuidanceDraft(next === defaultText ? null : next);
                      setConfirmExpansion(false);
                      setServerGuidanceErrors((prev) =>
                        prev?.offer ? { ...prev, offer: undefined } : prev,
                      );
                    }}
                    className="min-h-20 max-h-48 resize-y overflow-y-auto field-sizing-fixed text-xs"
                  />
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Button
                      {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentOfferGuidanceReset")}
                      type="button"
                      variant="outline"
                      size="sm"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || offerGuidanceDraft === null}
                      onClick={() => {
                        setOfferGuidanceDraft(null);
                        setConfirmExpansion(false);
                        setServerGuidanceErrors((prev) =>
                          prev?.offer ? { ...prev, offer: undefined } : prev,
                        );
                      }}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentOfferGuidanceReset}
                    </Button>
                    <Button
                      {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentOfferGuidanceClear")}
                      type="button"
                      variant="outline"
                      size="sm"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || offerGuidanceDraft === ""}
                      onClick={() => {
                        setOfferGuidanceDraft("");
                        setConfirmExpansion(false);
                        setServerGuidanceErrors((prev) =>
                          prev?.offer ? { ...prev, offer: undefined } : prev,
                        );
                      }}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentOfferGuidanceClear}
                    </Button>
                  </div>
                  {offerGuidanceError && (
                    <p role="alert" className="text-xs text-destructive">
                      {interfaceText(offerGuidanceError, { max: guidanceMaxChars })}
                    </p>
                  )}
                </div>

                <div className="space-y-2 border-t border-border pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label htmlFor={declineGuidanceId} className="text-sm font-medium">
                      {interfaceText("parentDeclineGuidanceLabel")}
                    </label>
                    <span className="text-xs text-muted-foreground">
                      {interfaceText(guidanceModeKey(declineGuidanceDraft))} ·{" "}
                      {trimmedGuidanceLength(
                        declineGuidanceDraft,
                        preference.default_decline_guidance ?? "",
                      )}{" "}
                      / {guidanceMaxChars}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground">
                    {interfaceText("parentDeclineGuidanceHint")}
                  </p>
                  <Textarea
                    {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "parentDeclineGuidance")}
                    id={declineGuidanceId}
                    data-testid="parent-decline-guidance-input"
                    rows={3}
                    aria-invalid={declineGuidanceError !== null}
                    disabled={controlsDisabled}
                    value={declineGuidanceDraft ?? preference.default_decline_guidance ?? ""}
                    onChange={(event) => {
                      const next = event.target.value.replaceAll("\0", "");
                      const defaultText = preference.default_decline_guidance ?? "";
                      setDeclineGuidanceDraft(next === defaultText ? null : next);
                      setConfirmExpansion(false);
                      setServerGuidanceErrors((prev) =>
                        prev?.decline ? { ...prev, decline: undefined } : prev,
                      );
                    }}
                    className="min-h-20 max-h-48 resize-y overflow-y-auto field-sizing-fixed text-xs"
                  />
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Button
                      {...settingsControlProps(
                        APPROVAL_TIMEOUT_ENTRY,
                        "parentDeclineGuidanceReset",
                      )}
                      type="button"
                      variant="outline"
                      size="sm"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || declineGuidanceDraft === null}
                      onClick={() => {
                        setDeclineGuidanceDraft(null);
                        setConfirmExpansion(false);
                        setServerGuidanceErrors((prev) =>
                          prev?.decline ? { ...prev, decline: undefined } : prev,
                        );
                      }}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentDeclineGuidanceReset}
                    </Button>
                    <Button
                      {...settingsControlProps(
                        APPROVAL_TIMEOUT_ENTRY,
                        "parentDeclineGuidanceClear",
                      )}
                      type="button"
                      variant="outline"
                      size="sm"
                      className="min-h-11 md:min-h-8"
                      disabled={controlsDisabled || declineGuidanceDraft === ""}
                      onClick={() => {
                        setDeclineGuidanceDraft("");
                        setConfirmExpansion(false);
                        setServerGuidanceErrors((prev) =>
                          prev?.decline ? { ...prev, decline: undefined } : prev,
                        );
                      }}
                    >
                      {APPROVAL_TIMEOUT_ENTRY.parts.parentDeclineGuidanceClear}
                    </Button>
                  </div>
                  {declineGuidanceError && (
                    <p role="alert" className="text-xs text-destructive">
                      {interfaceText(declineGuidanceError, { max: guidanceMaxChars })}
                    </p>
                  )}
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-2">
              <Button
                {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "saveParentApprovalPreference")}
                type="button"
                size="sm"
                className="min-h-11 md:min-h-8"
                disabled={saveDisabled}
                onClick={() => void submitChanges()}
              >
                {APPROVAL_TIMEOUT_ENTRY.parts.saveParentApprovalPreference}
              </Button>
              <Button
                {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "cancelParentApprovalPreference")}
                type="button"
                variant="outline"
                size="sm"
                className="min-h-11 md:min-h-8"
                disabled={!isDirty || busy}
                onClick={() => {
                  setDraft(cloneLevels(savedLevels));
                  setHighRiskDraft(savedHighRisk);
                  setOfferGuidanceDraft(savedOfferGuidance);
                  setDeclineGuidanceDraft(savedDeclineGuidance);
                  setServerGuidanceErrors(null);
                  setConfirmExpansion(false);
                }}
              >
                {APPROVAL_TIMEOUT_ENTRY.parts.cancelParentApprovalPreference}
              </Button>
              <Button
                {...settingsControlProps(
                  APPROVAL_TIMEOUT_ENTRY,
                  "revokeAllParentApprovalPreference",
                )}
                type="button"
                variant="destructive"
                size="sm"
                className="min-h-11 md:min-h-8"
                disabled={busy || !savedLevels || unavailable}
                onClick={() => void submitChanges({ revokeAll: true })}
              >
                {APPROVAL_TIMEOUT_ENTRY.parts.revokeAllParentApprovalPreference}
              </Button>
            </div>
          </>
        )
      )}

      <p className="text-xs text-muted-foreground">{interfaceText("parentApprovalLimits")}</p>
      <p className="text-xs text-muted-foreground">
        {interfaceText("parentApprovalDisableEffect")}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <p
          role="status"
          className={failed ? "text-sm text-destructive" : "text-sm text-muted-foreground"}
        >
          {feedback && interfaceText(parentApprovalFeedback[feedback])}
        </p>
        <Button
          {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "reloadParentApprovalPreference")}
          type="button"
          variant="outline"
          size="sm"
          className="min-h-11 md:min-h-8"
          disabled={busy}
          onClick={() => {
            rulesChanged.current = false;
            generation.current++;
            setFeedback("loading");
            setReload((value) => value + 1);
          }}
        >
          {APPROVAL_TIMEOUT_ENTRY.parts.reloadParentApprovalPreference}
        </Button>
      </div>
    </div>
  );
}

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
  const [showDelegation, setShowDelegation] = useState(false);

  useEffect(() => {
    setMinutesDraft(preferences.timeoutMinutes.toString());
  }, [preferences.timeoutMinutes]);

  const writePolicyPatch = (patch: Partial<typeof policy>, editedClass?: ApprovalClass) => {
    writeApprovalTimeoutPreferences(
      {
        timeoutMinutes: patch.timeout_minutes ?? preferences.timeoutMinutes,
        stopTurn: patch.stop_turn ?? preferences.stopTurn,
        asyncApprovals: patch.async_approvals ?? preferences.asyncApprovals,
        policy: { ...policy, ...patch },
      },
      editedClass,
    );
  };

  const updateClassRule = (cls: ApprovalClass, patch: Partial<ApprovalClassRule>) => {
    const current = policy.classes[cls];
    const nextRule = clampApprovalClassRule(cls, { ...current, ...patch }, current);
    writePolicyPatch(
      {
        classes: {
          ...policy.classes,
          [cls]: nextRule,
        },
      },
      cls,
    );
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

      {policy.mode === "advanced" && <ParentApprovalPreferenceSetting />}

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
            className="flex flex-wrap items-center justify-between gap-2 rounded-md bg-muted/60 px-3 py-2 text-xs text-muted-foreground"
          >
            <span>
              {interfaceText("parentApprovalSimpleScope")} · C4 Secrets →{" "}
              {policy.c4_redacted_advice ? "advise (redacted first)" : "blind (hidden from agents)"}
            </span>
            <Button
              {...settingsControlProps(APPROVAL_TIMEOUT_ENTRY, "openAdvancedDelegation")}
              type="button"
              variant="outline"
              size="sm"
              data-testid="open-advanced-parent-delegation"
              className="min-h-11 md:min-h-7"
              aria-expanded={showDelegation}
              onClick={() => setShowDelegation(!showDelegation)}
            >
              {APPROVAL_TIMEOUT_ENTRY.parts.openAdvancedDelegation}
            </Button>
          </div>
          {showDelegation && <ParentApprovalPreferenceSetting />}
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
