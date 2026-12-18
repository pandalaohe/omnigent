import { useEffect, useId, useMemo, useState } from "react";
import {
  CheckCircle2Icon,
  ChevronRightIcon,
  CircleMinusIcon,
  KeyRoundIcon,
  TriangleAlertIcon,
} from "lucide-react";
import { ModelPicker, SettingsSelect } from "@/components/VoiceInputSettings";
import { Button } from "@/components/ui/button";
import { Segmented } from "@/components/ui/segmented";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { interfaceText } from "@/lib/interfaceText";
import { MODEL_CONNECTIONS_CHANGED, type ModelConnection } from "@/lib/modelConnectionsApi";
import {
  defaultPermissionReviewerSettings,
  formatReviewerSeconds,
  getPermissionReviewerSettings,
  reviewerDecisionText,
  reviewerStatusText,
  savePermissionReviewerSettings,
  testPermissionReviewer,
  type PermissionReviewerResponse,
  type PermissionReviewerSettings as ReviewerSettingsValue,
  type ReviewerEffort,
  type ReviewerStatusCode,
} from "@/lib/permissionReviewerApi";
import { Link, useLocation } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { AUTO_REVIEWER_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsOwner } from "@/pages/settings/search/settingsOwnership";

const SUBGRID_ROW_CLASS =
  "flex min-w-0 flex-col gap-1.5 text-ui sm:col-span-2 sm:grid sm:grid-cols-subgrid sm:items-center sm:gap-y-1.5";
const SUBGRID_WRAPPER_CLASS =
  "flex min-w-0 flex-col gap-1.5 sm:col-span-2 sm:grid sm:grid-cols-subgrid sm:gap-y-1.5";
const SUBGRID_WARNING_CLASS = "text-sm text-amber-600 sm:col-start-2";

type DisplayStatusCode = ReviewerStatusCode | "unverified";

function StatusBadge({
  status,
  compact = false,
}: {
  status: DisplayStatusCode;
  compact?: boolean;
}) {
  const label =
    status === "unverified"
      ? interfaceText("reviewerStatusUnverified")
      : reviewerStatusText(status);
  const tone =
    status === "ready"
      ? "text-emerald-700 dark:text-emerald-400"
      : status === "key_rejected"
        ? "text-destructive"
        : status === "provider_unavailable"
          ? "text-amber-700 dark:text-amber-400"
          : "text-muted-foreground";
  const Icon =
    status === "ready"
      ? CheckCircle2Icon
      : status === "key_rejected"
        ? KeyRoundIcon
        : status === "provider_unavailable"
          ? TriangleAlertIcon
          : CircleMinusIcon;
  return (
    <span
      data-testid={compact ? "permission-reviewer-summary-status" : "permission-reviewer-status"}
      data-reviewer-status={status}
      className={cn("inline-flex items-center gap-1 font-medium", tone)}
    >
      <Icon aria-hidden="true" className="size-3.5 shrink-0" />
      <span>{label}</span>
    </span>
  );
}

function resolveModelRow(provider: ModelConnection | undefined, rowKey: string, modelId: string) {
  if (!provider) return undefined;
  return rowKey
    ? provider.models.find((row) => row.key === rowKey)
    : (provider.models.find((row) => row.model_id === modelId) ??
        provider.models.find((row) => provider.model_previous_ids?.[row.key]?.includes(modelId)));
}

export function PermissionReviewerSettings() {
  const location = useLocation();
  const panelId = useId();
  const enableId = useId();
  const rulesId = useId();
  const matchesHash =
    location.hash === "#auto-reviewer" || location.hash.startsWith("#auto-reviewer:");
  const [open, setOpen] = useState(matchesHash);
  const [draft, setDraft] = useState<ReviewerSettingsValue>(defaultPermissionReviewerSettings);
  const [defaultPolicy, setDefaultPolicy] = useState("");
  const [status, setStatus] = useState<ReviewerStatusCode>("not_configured");
  const [verifiedSelection, setVerifiedSelection] = useState<{
    connection: string;
    row: string;
    model: string;
    fallback_row: string;
    fallback_model: string;
  }>({ connection: "", row: "", model: "", fallback_row: "", fallback_model: "" });
  const [providers, setProviders] = useState<ModelConnection[]>([]);
  const [ready, setReady] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    if (matchesHash) setOpen(true);
  }, [matchesHash, location.key]);

  const applyResponse = (response: PermissionReviewerResponse) => {
    setDraft({
      enabled: response.enabled,
      connection: response.connection,
      row: response.row,
      model: response.model,
      fallback_row: response.fallback_row,
      fallback_model: response.fallback_model,
      effort: response.effort,
      policy: response.policy,
    });
    setDefaultPolicy(response.default_policy);
    setStatus(response.status);
    setVerifiedSelection({
      connection: response.connection,
      row: response.row,
      model: response.model,
      fallback_row: response.fallback_row,
      fallback_model: response.fallback_model,
    });
    setProviders(response.providers.filter((entry) => entry.name !== "server-llm"));
  };

  useEffect(() => {
    let mounted = true;
    const load = (preserveDraft: boolean) => {
      void getPermissionReviewerSettings()
        .then((response) => {
          if (!mounted) return;
          if (preserveDraft) {
            setProviders(response.providers.filter((entry) => entry.name !== "server-llm"));
            setStatus(response.status);
            setVerifiedSelection({
              connection: response.connection,
              row: response.row,
              model: response.model,
              fallback_row: response.fallback_row,
              fallback_model: response.fallback_model,
            });
          } else {
            applyResponse(response);
            setReady(true);
          }
        })
        .catch(() => {
          if (mounted && !preserveDraft) {
            setNotice(interfaceText("reviewerLoadFailed"));
          }
        });
    };
    load(false);
    const onConnectionsChanged = () => load(true);
    window.addEventListener(MODEL_CONNECTIONS_CHANGED, onConnectionsChanged);
    return () => {
      mounted = false;
      window.removeEventListener(MODEL_CONNECTIONS_CHANGED, onConnectionsChanged);
    };
  }, []);

  const selectedProvider = useMemo(
    () => providers.find((entry) => entry.name === draft.connection),
    [providers, draft.connection],
  );
  const primaryRow = useMemo(
    () => resolveModelRow(selectedProvider, draft.row, draft.model),
    [selectedProvider, draft.row, draft.model],
  );
  const fallbackRow = useMemo(
    () => resolveModelRow(selectedProvider, draft.fallback_row, draft.fallback_model),
    [selectedProvider, draft.fallback_row, draft.fallback_model],
  );

  const effectiveStatus: DisplayStatusCode = useMemo(() => {
    if (!draft.connection || (!draft.row && !draft.model)) return "not_configured";
    if (!selectedProvider) return "provider_unavailable";
    const resolvedRow = primaryRow?.key ?? draft.row;
    const resolvedModel = primaryRow?.model_id ?? draft.model;
    const resolvedFallbackRow = fallbackRow?.key ?? draft.fallback_row;
    const resolvedFallbackModel = fallbackRow?.model_id ?? draft.fallback_model;
    const primaryMatches =
      draft.connection === verifiedSelection.connection &&
      (resolvedRow === verifiedSelection.row ||
        (Boolean(resolvedModel) && resolvedModel === verifiedSelection.model));
    const fallbackMatches =
      resolvedFallbackRow === verifiedSelection.fallback_row &&
      resolvedFallbackModel === verifiedSelection.fallback_model;
    if (!primaryMatches || !fallbackMatches) return "unverified";
    return status;
  }, [
    draft.connection,
    draft.row,
    draft.model,
    draft.fallback_row,
    draft.fallback_model,
    selectedProvider,
    primaryRow,
    fallbackRow,
    verifiedSelection,
    status,
  ]);

  const primaryModelName = primaryRow?.display_name || draft.model || draft.row || "";
  const isNothinkModel =
    (primaryRow?.model_id ?? draft.model).toLowerCase().includes("-nothink") ||
    (fallbackRow?.model_id ?? draft.fallback_model).toLowerCase().includes("-nothink");

  const canTest =
    ready && !saving && !testing && Boolean(draft.connection && (primaryRow || draft.model));
  const disabled = !ready || saving || testing;

  const effortOptions: { value: ReviewerEffort; label: string }[] = [
    { value: "default", label: interfaceText("reviewerEffortDefault") },
    { value: "off", label: interfaceText("reviewerEffortOff") },
    { value: "low", label: interfaceText("reviewerEffortLow") },
    { value: "medium", label: interfaceText("reviewerEffortMedium") },
    { value: "high", label: interfaceText("reviewerEffortHigh") },
  ];

  const handleSave = async () => {
    setSaving(true);
    setNotice("");
    try {
      const saved = await savePermissionReviewerSettings({
        ...draft,
        row: primaryRow?.key ?? draft.row,
        model: primaryRow?.model_id ?? draft.model,
        fallback_row: fallbackRow?.key ?? draft.fallback_row,
        fallback_model: fallbackRow?.model_id ?? draft.fallback_model,
      });
      applyResponse(saved);
      setNotice(interfaceText("reviewerSaved"));
    } catch (error) {
      setNotice(error instanceof Error ? error.message : interfaceText("reviewerTestFailed"));
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (!draft.connection || (!primaryRow && !draft.model)) {
      setTestResult(interfaceText("reviewerTestNeedsModel"));
      return;
    }
    setTesting(true);
    setTestResult("");
    try {
      const testedRow = primaryRow?.key ?? draft.row;
      const testedModel = primaryRow?.model_id ?? draft.model;
      const testedFallbackRow = fallbackRow?.key ?? draft.fallback_row;
      const testedFallbackModel = fallbackRow?.model_id ?? draft.fallback_model;
      const result = await testPermissionReviewer({
        connection: draft.connection,
        row: testedRow,
        model: testedModel,
        fallback_row: testedFallbackRow,
        fallback_model: testedFallbackModel,
        effort: draft.effort,
        policy: draft.policy,
      });
      setStatus(result.status);
      setVerifiedSelection({
        connection: draft.connection,
        row: testedRow,
        model: testedModel,
        fallback_row: testedFallbackRow,
        fallback_model: testedFallbackModel,
      });
      if (result.ok) {
        setTestResult(
          interfaceText("reviewerTestResult", {
            decision: reviewerDecisionText(result.decision),
            seconds: formatReviewerSeconds(result.latency_ms),
          }),
        );
      } else if (result.status !== "ready") {
        setTestResult(reviewerStatusText(result.status));
      } else {
        setTestResult(
          interfaceText("reviewerTestResult", {
            decision: reviewerDecisionText(result.decision),
            seconds: formatReviewerSeconds(result.latency_ms),
          }),
        );
      }
    } catch (error) {
      setTestResult(error instanceof Error ? error.message : interfaceText("reviewerTestFailed"));
    } finally {
      setTesting(false);
    }
  };

  const displayedPolicy = draft.policy || defaultPolicy;

  return (
    <section
      id="auto-reviewer"
      data-testid="permission-reviewer-settings"
      className="flex min-w-0 flex-col gap-3"
    >
      <button
        {...settingsControlProps(AUTO_REVIEWER_ENTRY, "open")}
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        data-testid="permission-reviewer-fold-trigger"
        onClick={() => setOpen((current) => !current)}
        className="flex min-h-10 w-full min-w-0 cursor-pointer flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-md px-1 py-1 text-left transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-ui text-foreground">
          <ChevronRightIcon
            aria-hidden="true"
            className={cn("size-4 shrink-0 text-muted-foreground", open && "rotate-90")}
          />
          <span>{interfaceText("reviewerTitle")}</span>
        </span>
        <span
          data-testid="permission-reviewer-summary"
          className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 text-sm text-muted-foreground"
        >
          <span>{draft.enabled ? interfaceText("reviewerOn") : interfaceText("reviewerOff")}</span>
          {selectedProvider && (
            <>
              <span aria-hidden="true">·</span>
              <span className="max-w-40 truncate">{selectedProvider.display_name}</span>
            </>
          )}
          {primaryModelName && (
            <>
              <span aria-hidden="true">·</span>
              <span className="max-w-52 truncate font-mono text-xs">{primaryModelName}</span>
            </>
          )}
          <span aria-hidden="true">·</span>
          <StatusBadge status={effectiveStatus} compact />
        </span>
      </button>

      <p data-testid="permission-reviewer-intro" className="text-sm text-muted-foreground">
        {interfaceText("reviewerIntro")}
      </p>

      <div id={panelId} hidden={!open} className="min-w-0 pl-1">
        <fieldset
          disabled={disabled}
          className="grid min-w-0 grid-cols-1 items-center gap-x-3 gap-y-3 text-ui sm:grid-cols-[minmax(5.5rem,11rem)_minmax(0,1fr)]"
        >
          <div className={SUBGRID_ROW_CLASS}>
            <label htmlFor={enableId} className="min-w-0">
              {interfaceText("reviewerEnableLabel")}
            </label>
            <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
              <Switch
                id={enableId}
                {...settingsControlProps(AUTO_REVIEWER_ENTRY, "enabled")}
                checked={draft.enabled}
                disabled={disabled}
                onCheckedChange={(checked) => {
                  setNotice("");
                  setDraft((current) => ({ ...current, enabled: checked }));
                }}
              />
              <span className="text-sm text-muted-foreground">
                {interfaceText("reviewerEnableHint")}
              </span>
            </div>
          </div>

          <SettingsOwner entry={AUTO_REVIEWER_ENTRY} part="provider">
            <SettingsSelect
              ownership={{ entry: AUTO_REVIEWER_ENTRY, part: "provider" }}
              label={interfaceText("reviewerProviderLabel")}
              name={interfaceText("reviewerProviderLabel")}
              value={draft.connection}
              disabled={disabled}
              rowClassName={SUBGRID_ROW_CLASS}
              options={[
                { value: "", label: interfaceText("reviewerProviderSelect") },
                ...providers.map((provider) => ({
                  value: provider.name,
                  label: provider.display_name,
                })),
              ]}
              onChange={(connection) => {
                setTestResult("");
                setNotice("");
                setDraft((current) => ({
                  ...current,
                  connection,
                  row: "",
                  model: "",
                  fallback_row: "",
                  fallback_model: "",
                }));
              }}
            />
          </SettingsOwner>

          {providers.length === 0 && ready && (
            <p className="text-sm text-muted-foreground sm:col-start-2">
              {interfaceText("reviewerNoProvidersHint")}{" "}
              <Link
                {...settingsControlProps(AUTO_REVIEWER_ENTRY, "manageProviders")}
                to="/settings/model-providers"
                className="underline underline-offset-2"
              >
                {interfaceText("reviewerManageProviders")}
              </Link>
            </p>
          )}

          <SettingsOwner entry={AUTO_REVIEWER_ENTRY} part="model">
            <ModelPicker
              ownership={{ entry: AUTO_REVIEWER_ENTRY, part: "model" }}
              key={`reviewer-primary-${draft.connection}`}
              label={interfaceText("reviewerModelLabel")}
              name={interfaceText("reviewerModelLabel")}
              value={draft.model}
              rowKey={draft.row}
              previous={selectedProvider?.model_previous_ids}
              models={selectedProvider?.models ?? []}
              emptyLabel={interfaceText("reviewerModelSelect")}
              rowClassName={SUBGRID_ROW_CLASS}
              wrapperClassName={SUBGRID_WRAPPER_CLASS}
              warningClassName={SUBGRID_WARNING_CLASS}
              disabled={disabled || !draft.connection}
              onChange={(model, row) => {
                setTestResult("");
                setNotice("");
                setDraft((current) => ({ ...current, model, row }));
              }}
            />
          </SettingsOwner>
          <p
            data-testid="permission-reviewer-recommended-model"
            className="-mt-1.5 text-sm text-muted-foreground sm:col-start-2"
          >
            {interfaceText("reviewerModelRecommendedHint")}
          </p>

          <SettingsOwner entry={AUTO_REVIEWER_ENTRY} part="fallback">
            <ModelPicker
              ownership={{ entry: AUTO_REVIEWER_ENTRY, part: "fallback" }}
              key={`reviewer-fallback-${draft.connection}`}
              label={interfaceText("reviewerFallbackLabel")}
              name={interfaceText("reviewerFallbackLabel")}
              value={draft.fallback_model}
              rowKey={draft.fallback_row}
              previous={selectedProvider?.model_previous_ids}
              models={selectedProvider?.models ?? []}
              emptyLabel={interfaceText("reviewerFallbackNone")}
              rowClassName={SUBGRID_ROW_CLASS}
              wrapperClassName={SUBGRID_WRAPPER_CLASS}
              warningClassName={SUBGRID_WARNING_CLASS}
              disabled={disabled || !draft.connection}
              onChange={(fallback_model, fallback_row) => {
                setTestResult("");
                setNotice("");
                setDraft((current) => ({ ...current, fallback_model, fallback_row }));
              }}
            />
          </SettingsOwner>
          <p className="-mt-1.5 text-sm text-muted-foreground sm:col-start-2">
            {interfaceText("reviewerFallbackHint")}
          </p>

          <div className={SUBGRID_ROW_CLASS}>
            <span className="min-w-0">{interfaceText("reviewerEffortLabel")}</span>
            <div className="flex min-w-0 flex-col gap-1">
              <Segmented
                {...settingsControlProps(AUTO_REVIEWER_ENTRY, "effort")}
                label={interfaceText("reviewerEffortLabel")}
                value={draft.effort}
                disabled={disabled}
                compact
                options={effortOptions}
                onChange={(effort) => {
                  setTestResult("");
                  setNotice("");
                  setDraft((current) => ({ ...current, effort }));
                }}
              />
              {isNothinkModel && (
                <span className="text-sm text-muted-foreground">
                  {interfaceText("reviewerEffortNothinkHint")}
                </span>
              )}
            </div>
          </div>

          <div className="flex min-w-0 flex-col gap-2 sm:col-span-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label htmlFor={rulesId} className="font-normal text-ui">
                {interfaceText("reviewerRulesLabel")}
              </label>
              <Button
                {...settingsControlProps(AUTO_REVIEWER_ENTRY, "restore")}
                type="button"
                variant="outline"
                size="sm"
                disabled={disabled || !draft.policy}
                onClick={() => {
                  setTestResult("");
                  setNotice("");
                  setDraft((current) => ({ ...current, policy: "" }));
                }}
              >
                {interfaceText("reviewerRulesRestore")}
              </Button>
            </div>
            <Textarea
              id={rulesId}
              {...settingsControlProps(AUTO_REVIEWER_ENTRY, "rules")}
              rows={5}
              maxLength={4000}
              value={displayedPolicy}
              onChange={(event) => {
                const next = event.target.value;
                setTestResult("");
                setNotice("");
                setDraft((current) => ({
                  ...current,
                  policy: next === defaultPolicy ? "" : next,
                }));
              }}
            />
          </div>

          <div className={SUBGRID_ROW_CLASS}>
            <span className="min-w-0">{interfaceText("reviewerTestLabel")}</span>
            <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
              <Button
                {...settingsControlProps(
                  AUTO_REVIEWER_ENTRY,
                  "test",
                  testing ? { alternative: "busy" } : undefined,
                )}
                type="button"
                variant="outline"
                size="sm"
                disabled={!canTest}
                onClick={() => void handleTest()}
              >
                {testing ? interfaceText("reviewerTesting") : interfaceText("reviewerTestButton")}
              </Button>
              <span
                role="status"
                data-testid="permission-reviewer-test-result"
                className="text-sm text-muted-foreground"
              >
                {testResult || (!canTest && ready ? interfaceText("reviewerTestNeedsModel") : "")}
              </span>
            </div>
          </div>

          <div className={SUBGRID_ROW_CLASS}>
            <span className="min-w-0">{interfaceText("reviewerStatusLabel")}</span>
            <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
              <StatusBadge status={effectiveStatus} />
              {effectiveStatus === "not_configured" && (
                <span
                  data-testid="permission-reviewer-unconfigured-consequence"
                  className="text-sm text-muted-foreground"
                >
                  {interfaceText("reviewerUnconfiguredConsequence")}
                </span>
              )}
            </div>
          </div>
        </fieldset>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Button
          {...settingsControlProps(
            AUTO_REVIEWER_ENTRY,
            "save",
            saving ? { alternative: "busy" } : undefined,
          )}
          type="button"
          size="sm"
          onClick={() => void handleSave()}
          disabled={!ready || saving || testing}
        >
          {saving ? interfaceText("reviewerSaving") : interfaceText("reviewerSaveButton")}
        </Button>
        <span
          role="status"
          data-testid="permission-reviewer-save-notice"
          className="text-sm text-muted-foreground"
        >
          {notice}
        </span>
      </div>
    </section>
  );
}
