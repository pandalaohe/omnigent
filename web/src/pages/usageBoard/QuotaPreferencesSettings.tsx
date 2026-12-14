import { useCallback, useEffect, useRef, useState } from "react";
import { ExceptionList } from "@/components/ExceptionList";
import { HelpTip } from "@/components/HelpTip";
import { Button } from "@/components/ui/button";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import { Input } from "@/components/ui/input";
import { useAgentRegistry, type RegistryItem } from "@/hooks/useAgentRegistry";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import { useHarnessCatalog, type HarnessCapability } from "@/lib/agentLabels";
import {
  QUOTA_PERIOD_PATTERN,
  readSessionCollabPreferences,
  writeSessionCollabPreferences,
  type SessionCollabPreferences,
} from "@/lib/sessionCollabPreferences";
import { USER_PREFERENCES_PATCH_REJECTED_EVENT } from "@/lib/userPreferencesSync";
import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useQuery } from "@tanstack/react-query";
import { callingDefaultCatalogQueryKey } from "@/lib/callingDefaultCatalogQuery";
import { listCallingDefaultCatalogs } from "@/lib/callingDefaultsApi";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { t } from "./usageText";

interface Draft {
  quotaTightBelowPct: string;
  quotaLowBelowPct: string;
  quotaFloorPct: string;
  quotaPeriodDefault: string;
  quotaPeriods: Record<string, { period: string }>;
  quotaPeriodRules: (SessionCollabPreferences["quotaPeriodRules"][number] & { draftId: string })[];
}

const EMPTY_CAPABILITIES: Record<string, HarnessCapability> = {};

function draftFromPreferences(preferences: SessionCollabPreferences): Draft {
  return {
    quotaTightBelowPct: preferences.quotaTightBelowPct.toString(),
    quotaLowBelowPct: preferences.quotaLowBelowPct.toString(),
    quotaFloorPct: preferences.quotaFloorPct?.toString() ?? "",
    quotaPeriodDefault: preferences.quotaPeriodDefault ?? "",
    quotaPeriods: Object.fromEntries(
      Object.entries(preferences.quotaPeriods).map(([product, period]) => [product, { period }]),
    ),
    quotaPeriodRules: (preferences.quotaPeriodRules ?? []).map((row) => ({
      ...row,
      draftId: crypto.randomUUID(),
    })),
  };
}

function draftKey(draft: Draft) {
  return JSON.stringify(draft, (key, value) => (key === "draftId" ? undefined : value));
}

function parsePercentage(text: string): number | null {
  if (!/^\d+(?:\.\d+)?$/.test(text.trim())) return null;
  const value = Number(text.trim());
  return Number.isFinite(value) ? value : null;
}

export function QuotaPreferencesSettings() {
  const preferences = useSessionCollabPreferences();
  const registry = useAgentRegistry();
  const agents = useAvailableAgents();
  const catalogs = useQuery({
    queryKey: callingDefaultCatalogQueryKey(),
    queryFn: listCallingDefaultCatalogs,
    retry: false,
  });
  const capabilities = useHarnessCatalog(
    (catalog) => catalog.capabilitiesByHarness,
    EMPTY_CAPABILITIES,
  );
  const [draft, setDraft] = useState(() => draftFromPreferences(preferences));
  const storedDraft = useRef(draftKey(draftFromPreferences(preferences)));
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const productKeys = new Set<string>();
  const quotaItems = registry.items.map((item): RegistryItem => {
    const harness = item.harness;
    if (!harness || item.key !== `harness:${harness}`) return item;
    // Older servers have no capability map; retain their known native products.
    const product = capabilities[harness]
      ? capabilities[harness].native_agent_key
      : nativeCodingAgentForHarness(harness)?.key;
    if (!product) return item;
    productKeys.add(product);
    return { ...item, key: product };
  });

  useEffect(() => {
    const incoming = draftFromPreferences(preferences);
    const key = draftKey(incoming);
    if (storedDraft.current !== key) {
      storedDraft.current = key;
      setDraft(incoming);
    }
  }, [preferences]);
  useEffect(() => {
    const rejected = (event: Event) => {
      const namespace = (event as CustomEvent<{ namespace: string }>).detail?.namespace;
      if (namespace === "session_collab") {
        setError(t("quotaServerRejected"));
        setSaved(false);
      }
    };
    window.addEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
    return () => window.removeEventListener(USER_PREFERENCES_PATCH_REJECTED_EVENT, rejected);
  }, []);

  const update = (field: keyof Omit<Draft, "quotaPeriods" | "quotaPeriodRules">, value: string) => {
    setDraft((current) => ({ ...current, [field]: value }));
    setError(null);
    setSaved(false);
  };

  const renderPeriodEditor = useCallback(
    (row: { period: string }, patch: (next: Partial<{ period: string }>) => void, key: string) => (
      <label className="block text-sm font-medium">
        {t("quotaItemPeriodLabel", {
          item: quotaItems.find((item) => item.key === key)?.label ?? key,
        })}
        <Input
          className="mt-1"
          type="text"
          maxLength={32}
          placeholder={t("quotaPeriodPlaceholder")}
          value={row.period}
          onChange={(event) => patch({ period: event.target.value })}
        />
      </label>
    ),
    [quotaItems],
  );

  const save = () => {
    const tight = parsePercentage(draft.quotaTightBelowPct);
    const low = parsePercentage(draft.quotaLowBelowPct);
    if (low === null || tight === null || low <= 0 || low >= tight || tight > 100) {
      setError(t("quotaPctOrderError"));
      return;
    }
    const floorText = draft.quotaFloorPct.trim();
    const floor = floorText === "" ? null : parsePercentage(floorText);
    if (floorText !== "" && (floor === null || floor < 0 || floor > 100)) {
      setError(t("quotaFloorRangeError"));
      return;
    }
    const defaultPeriod = draft.quotaPeriodDefault.trim();
    if (defaultPeriod && !QUOTA_PERIOD_PATTERN.test(defaultPeriod)) {
      setError(t("quotaPeriodNameError"));
      return;
    }
    const periods: SessionCollabPreferences["quotaPeriods"] = {};
    const scopes = new Set<string>();
    for (const row of draft.quotaPeriodRules) {
      const scope = JSON.stringify([row.agent, row.model ?? null]);
      if (
        !row.agent ||
        (row.model !== undefined && !row.model.trim()) ||
        !QUOTA_PERIOD_PATTERN.test(row.period) ||
        scopes.has(scope)
      ) {
        setError(t("quotaExceptionInvalidError"));
        return;
      }
      scopes.add(scope);
    }
    for (const [product, row] of Object.entries(draft.quotaPeriods)) {
      const period = row.period.trim();
      if (period === "") {
        setError(t("quotaExceptionBlankError"));
        return;
      }
      if (!QUOTA_PERIOD_PATTERN.test(period)) {
        setError(t("quotaPeriodNameError"));
        return;
      }
      periods[product] = period;
    }
    writeSessionCollabPreferences({
      ...readSessionCollabPreferences(),
      quotaTightBelowPct: tight,
      quotaLowBelowPct: low,
      quotaFloorPct: floor,
      quotaPeriodDefault: defaultPeriod || null,
      quotaPeriods: periods,
      quotaPeriodRules: draft.quotaPeriodRules.map(({ agent, model, period }) => ({
        agent,
        ...(model === undefined ? {} : { model }),
        period,
      })),
    });
    setError(null);
    setSaved(true);
  };

  return (
    <section
      aria-labelledby="quota-display-heading"
      className="rounded-lg border border-border p-4"
    >
      <div className="flex items-center gap-1.5">
        <h2 id="quota-display-heading" className="text-base font-semibold">
          {t("quotaDisplayTitle")}
        </h2>
        <HelpTip label={t("quotaDisplayAbout")}>{t("quotaDisplayPaceHelp")}</HelpTip>
      </div>
      <p className="mt-1 text-sm text-muted-foreground">{t("quotaDisplaySubtitle")}</p>
      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        <label className="block text-sm font-medium">
          {t("quotaFloorLabel")}
          <Input
            className="mt-1"
            type="text"
            inputMode="decimal"
            placeholder={t("quotaFloorPlaceholder")}
            value={draft.quotaFloorPct}
            onChange={(event) => update("quotaFloorPct", event.target.value)}
          />
          <span className="mt-1 block text-xs font-normal text-muted-foreground">
            {t("quotaFloorHint")}
          </span>
        </label>
        <label className="block text-sm font-medium">
          {t("tightBelowLabel")}
          <Input
            className="mt-1"
            type="text"
            inputMode="decimal"
            value={draft.quotaTightBelowPct}
            onChange={(event) => update("quotaTightBelowPct", event.target.value)}
          />
        </label>
        <label className="block text-sm font-medium">
          {t("lowBelowLabel")}
          <Input
            className="mt-1"
            type="text"
            inputMode="decimal"
            value={draft.quotaLowBelowPct}
            onChange={(event) => update("quotaLowBelowPct", event.target.value)}
          />
        </label>
      </div>
      <details className="mt-4 border-t border-border pt-3">
        <summary className="cursor-pointer text-sm font-medium">
          {t("quotaDecidingPeriod")}
          <span className="ml-2 text-xs font-normal text-muted-foreground">
            {draft.quotaPeriodDefault || t("quotaAutomaticLabel")}
            {Object.keys(draft.quotaPeriods).length > 0 &&
              ` · ${t("quotaExceptionsCount", { count: Object.keys(draft.quotaPeriods).length })}`}
          </span>
        </summary>
        <div className="mt-3 flex items-center gap-1.5 text-sm font-medium">
          {t("quotaWindowHeading")}
          <HelpTip label={t("quotaWindowAbout")}>{t("quotaWindowHelp")}</HelpTip>
        </div>
        <label className="mt-3 block max-w-sm text-sm font-medium">
          {t("quotaAllProducts")}
          <Input
            className="mt-1"
            type="text"
            maxLength={32}
            placeholder={t("quotaAutomaticLabel")}
            value={draft.quotaPeriodDefault}
            onChange={(event) => update("quotaPeriodDefault", event.target.value)}
          />
        </label>
        <div className="mt-4 border-t border-border pt-3">
          <div className="space-y-3">
            <p className="text-sm font-medium">{t("agentExceptionsTitle")}</p>
            {draft.quotaPeriodRules.map((row, index) => {
              const agent = agents.data?.find((item) => item.id === row.agent);
              const models = [
                ...new Set(
                  (catalogs.data ?? [])
                    .filter(
                      (item) =>
                        !item.error &&
                        agent?.harness &&
                        canonicalNativeHarness(item.harness.replaceAll("_", "-")) ===
                          canonicalNativeHarness(agent.harness.replaceAll("_", "-")),
                    )
                    .flatMap((item) => item.models.map((model) => model.id)),
                ),
              ];
              const patch = (next: Partial<typeof row>) => {
                setDraft((current) => ({
                  ...current,
                  quotaPeriodRules: current.quotaPeriodRules.map((item, position) =>
                    position === index ? { ...item, ...next } : item,
                  ),
                }));
                setSaved(false);
                setError(null);
              };
              return (
                <div key={row.draftId} className="flex flex-wrap items-end gap-2">
                  <label className="grid gap-1 text-sm">
                    {t("quotaAgentLabel")}
                    {(agents.data?.length ?? 0) > COMBOBOX_OPTION_THRESHOLD ? (
                      <Combobox
                        mode="select"
                        options={[
                          ...(row.agent && !agent
                            ? [
                                {
                                  key: row.agent,
                                  label: t("quotaAgentUnavailable", { agent: row.agent }),
                                },
                              ]
                            : []),
                          ...(agents.data ?? []).map((item) => ({
                            key: item.id,
                            label: item.display_name,
                            description: item.name,
                          })),
                        ]}
                        value={row.agent}
                        onValueChange={(value) => patch({ agent: value, model: undefined })}
                        placeholder={t("quotaChooseAgent")}
                        aria-label={t("quotaExceptionAgentAria", { num: index + 1 })}
                        className="h-auto max-w-full rounded-none! bg-transparent p-0"
                      />
                    ) : (
                      <select
                        aria-label={t("quotaExceptionAgentAria", { num: index + 1 })}
                        className="h-9 max-w-full rounded border border-input bg-background px-2"
                        value={row.agent}
                        onChange={(event) => patch({ agent: event.target.value, model: undefined })}
                      >
                        <option value="" disabled>
                          {t("quotaChooseAgent")}
                        </option>
                        {row.agent && !agent && (
                          <option value={row.agent}>
                            {t("quotaAgentUnavailable", { agent: row.agent })}
                          </option>
                        )}
                        {agents.data?.map((item) => (
                          <option key={item.id} value={item.id}>
                            {item.display_name}
                          </option>
                        ))}
                      </select>
                    )}
                  </label>
                  <div className="grid gap-1 text-sm">
                    <span>{t("quotaModelOptional")}</span>
                    <Combobox
                      aria-label={t("quotaExceptionModelAria", { num: index + 1 })}
                      mode="select"
                      placeholder={t("quotaAllModelsPlaceholder")}
                      value={row.model ?? ""}
                      options={[
                        { key: "", label: t("quotaAllModelsPlaceholder") },
                        ...(row.model && !models.includes(row.model)
                          ? [{ key: row.model, label: row.model, disabled: true }]
                          : []),
                        ...models.map((model) => ({ key: model, label: model })),
                      ]}
                      onValueChange={(model) => patch({ model: model || undefined })}
                    />
                  </div>
                  <label className="grid gap-1 text-sm">
                    {t("quotaPeriodLabel")}
                    <Input
                      aria-label={t("quotaExceptionPeriodAria", { num: index + 1 })}
                      maxLength={32}
                      placeholder={t("quotaPeriodPlaceholder")}
                      value={row.period}
                      onChange={(event) => patch({ period: event.target.value })}
                    />
                  </label>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={t("quotaRemoveExceptionAria", { num: index + 1 })}
                    onClick={() => {
                      setDraft((current) => ({
                        ...current,
                        quotaPeriodRules: current.quotaPeriodRules.filter(
                          (_, position) => position !== index,
                        ),
                      }));
                      setSaved(false);
                    }}
                  >
                    {t("removeLabel")}
                  </Button>
                </div>
              );
            })}
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                setDraft((current) => ({
                  ...current,
                  quotaPeriodRules: [
                    ...current.quotaPeriodRules,
                    { draftId: crypto.randomUUID(), agent: "", period: "" },
                  ],
                }));
                setSaved(false);
              }}
            >
              {t("quotaAddAgentException")}
            </Button>
            {agents.isError && (
              <p role="alert">
                {t("quotaLoadAgentsError")}{" "}
                <button type="button" className="underline" onClick={() => void agents.refetch()}>
                  {t("retryEvents")}
                </button>
              </p>
            )}
          </div>
          <details className="mt-3">
            <summary className="cursor-pointer text-sm">
              {t("legacyProductExceptionsTitle")}
            </summary>
            <ExceptionList
              rows={draft.quotaPeriods}
              items={quotaItems}
              summary={(row) => row.period || t("chooseAPeriod")}
              editor={renderPeriodEditor}
              supports={(item) => (productKeys.has(item.key) ? null : t("quotaNativeProductsOnly"))}
              onAdd={(key) => {
                setDraft((current) => ({
                  ...current,
                  quotaPeriods: { ...current.quotaPeriods, [key]: { period: "" } },
                }));
                setSaved(false);
              }}
              onPatch={(key, patch) => {
                setDraft((current) => ({
                  ...current,
                  quotaPeriods: {
                    ...current.quotaPeriods,
                    [key]: { ...current.quotaPeriods[key], ...patch },
                  },
                }));
                setError(null);
                setSaved(false);
              }}
              onRemove={(key) => {
                setDraft((current) => ({
                  ...current,
                  quotaPeriods: Object.fromEntries(
                    Object.entries(current.quotaPeriods).filter(([product]) => product !== key),
                  ),
                }));
                setSaved(false);
              }}
              isLoading={registry.isLoading}
              isError={registry.isError}
              onRetry={registry.retry}
            />
          </details>
        </div>
      </details>
      <div className="mt-4 flex flex-wrap items-center gap-3">
        <Button type="button" onClick={save}>
          {t("quotaSave")}
        </Button>
        {saved && (
          <span role="status" className="text-sm text-muted-foreground">
            {t("savedPreferencesStatus")}
          </span>
        )}
      </div>
      {error && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}
