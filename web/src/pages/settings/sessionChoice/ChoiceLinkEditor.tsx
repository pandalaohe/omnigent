import { useId, useState } from "react";
import { XIcon } from "lucide-react";
import { RadioGroup } from "radix-ui";
import { CatalogModelField } from "@/components/CatalogModelField";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import { Input } from "@/components/ui/input";
import { OverflowTooltip } from "@/components/ui/overflow-tooltip";
import { useHostModelOptions, type Host } from "@/hooks/useHosts";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import {
  useChoiceMeters,
  type ChoiceFallbackMode,
  type ChoiceLink,
  type ChoiceLimit,
  type ChoiceMeters,
  type ChoicePermissionTier,
} from "./sessionChoiceData";
import type { ChoiceDrainTag } from "./choiceDrainLocks";
import { guessMeter, type ChoiceAgent } from "./sessionChoiceEdits";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { startEffortLevelsFor } from "@/lib/modelEffortOptions";
import { splitModelId } from "@/lib/modelReference";
import { LINK_PERMISSION_CHOICES, SESSION_CHOICE_ENTRY } from "../search/catalog/general";
import { settingsControlProps } from "../search/settingsControl";
import { SettingsOwner } from "../search/settingsOwnership";

export const CHOICE_SELECT =
  "h-8 min-w-0 rounded-md border border-input bg-background px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

function meterName(meter: string | null | undefined, meters: UsageAccountView[]): string {
  return meter ? (meters.find((item) => item.id === meter)?.display_name ?? meter) : "No meter";
}

type CxrouterMeterState =
  | {
      status: "live";
      route: string;
      now: string | null;
      fallback: string | null;
      fallbackOverridden: boolean;
    }
  | {
      status: "none-reported";
      fallback: string | null;
      fallbackOverridden: boolean;
    }
  | {
      status: "unavailable";
      reason: "loading" | "error" | "missing";
      fallback: string | null;
      fallbackOverridden: boolean;
    };

/** For a Codex `cxrouter/*` link: the pool judged from the relay's live route and the fallback. */
function cxrouterMeter(
  link: ChoiceLink,
  harnessKey: string | null,
  agent: ChoiceAgent | undefined,
  hostId: string | undefined,
  choiceMeters: {
    data: ChoiceMeters | undefined;
    isPending?: boolean;
    isError?: boolean;
  },
  meters: UsageAccountView[],
): CxrouterMeterState | null {
  const slash = (link.model ?? "").indexOf("/");
  if (slash < 0 || link.model?.slice(0, slash) !== "cxrouter" || !link.model.slice(slash + 1))
    return null;
  const data = choiceMeters.data;
  if ((harnessKey ? data?.products?.[harnessKey] : null) !== "codex" && agent?.product !== "codex")
    return null;
  const route = data?.codex_route;
  const fallbackPool = route?.fallback_pool ?? link.meter ?? null;
  const fallback = fallbackPool ? meterName(fallbackPool, meters) : null;
  const fallbackOverridden = Boolean(
    route?.fallback_pool && route.fallback_pool !== (link.meter ?? null),
  );
  if (choiceMeters.isError) {
    return { status: "unavailable", reason: "error", fallback, fallbackOverridden };
  }
  if (!data && hostId && choiceMeters.isPending) {
    return { status: "unavailable", reason: "loading", fallback, fallbackOverridden };
  }
  if (!route) {
    return { status: "unavailable", reason: "missing", fallback, fallbackOverridden };
  }
  if (route.route === null) {
    return { status: "none-reported", fallback, fallbackOverridden };
  }
  return {
    status: "live",
    route: route.route,
    now: route.pool ? meterName(route.pool, meters) : null,
    fallback,
    fallbackOverridden,
  };
}

export function ChoiceLinkEditor({
  link,
  agents,
  host,
  meters,
  limits,
  onChange,
  onRemove,
  removable,
  meterPicked,
  onPickMeter,
}: {
  link: ChoiceLink;
  agents: ChoiceAgent[];
  host: Host | undefined;
  meters: UsageAccountView[];
  limits?: Record<string, ChoiceLimit>;
  onChange: (link: ChoiceLink) => void;
  onRemove: () => void;
  removable: boolean;
  meterPicked: boolean;
  onPickMeter: () => void;
}) {
  const agent = agents.find((a) => a.id === link.agent);
  const harnessKey = agent?.harness
    ? canonicalNativeHarness(agent.harness.replaceAll("_", "-"))
    : null;
  const choiceMeters = useChoiceMeters(host?.host_id ?? "");
  const usableAgents = agents.filter(
    (item) =>
      item.harness &&
      host?.configured_harnesses?.[canonicalNativeHarness(item.harness.replaceAll("_", "-"))] ===
        true,
  );
  const agentLabel = (item: ChoiceAgent) =>
    agents.filter((other) => other.display_name === item.display_name).length > 1
      ? `${item.display_name} · ${item.harness ?? item.name} · ${item.name === item.display_name || agents.some((other) => other.id !== item.id && other.name === item.name && other.harness === item.harness) ? item.id : item.name}`
      : item.display_name;
  const catalog = useHostModelOptions(
    host?.host_id ?? null,
    agent?.harness ?? "",
    Boolean(agent?.harness),
    { poll: false },
  );
  const options = catalog.data ?? [];
  const identity = splitModelId(link.model ?? "");
  const variants = [
    ...new Map(
      options
        .filter((item) => splitModelId(item.id).model === identity.model)
        .map((item) => [item.id, item]),
    ).values(),
  ];
  const offered = options.some((item) => item.id === link.model);
  const effortModel = link.model ?? options.find((item) => item.isDefault)?.id ?? null;
  const effortTarget =
    options.find((m) => m.id === effortModel) ??
    (variants.length === 1 && effortModel === link.model ? variants[0] : undefined);
  const modelEfforts =
    effortTarget?.supportedReasoningEfforts?.map((e) => e.reasoningEffort) ??
    effortTarget?.efforts ??
    [];
  const harnessEfforts = startEffortLevelsFor(harnessKey, options, effortModel);
  const catalogEfforts = options.flatMap(
    (item) => item.supportedReasoningEfforts?.map((e) => e.reasoningEffort) ?? item.efforts ?? [],
  );
  const explicitNoEffort =
    effortTarget !== undefined &&
    effortTarget.efforts !== undefined &&
    effortTarget.efforts.length === 0 &&
    (effortTarget.start_efforts?.length ?? 0) === 0 &&
    (effortTarget.supportedReasoningEfforts?.length ?? 0) === 0;
  const efforts = explicitNoEffort
    ? []
    : [
        ...new Set(
          (harnessEfforts.length
            ? harnessEfforts
            : modelEfforts.length
              ? modelEfforts
              : catalogEfforts
          ).filter((effort) => effort && effort !== "persistent"),
        ),
      ];
  const cxrouter = cxrouterMeter(link, harnessKey, agent, host?.host_id, choiceMeters, meters);
  const cxrouterFallbackLower = cxrouter
    ? cxrouter.fallbackOverridden
      ? `the configured fallback (${cxrouter.fallback})`
      : `the stored fallback${cxrouter.fallback ? ` (${cxrouter.fallback})` : ""}`
    : "";
  const cxrouterFallbackTitle = cxrouter
    ? cxrouter.fallbackOverridden
      ? `Configured fallback (${cxrouter.fallback})`
      : `Stored fallback${cxrouter.fallback ? ` (${cxrouter.fallback})` : ""}`
    : "";
  const selectedAgentLabel = !link.agent
    ? ""
    : usableAgents.some((item) => item.id === link.agent)
      ? agentLabel(usableAgents.find((item) => item.id === link.agent)!)
      : `${agent ? agentLabel(agent) : link.agent} (saved; not ready)`;
  const selectedProviderLabel = !link.model
    ? ""
    : offered
      ? (splitModelId(link.model).provider ?? "Default provider")
      : `${identity.provider ?? "Saved provider"} (not offered here)`;
  const selectedMeterLabel = !link.meter
    ? "No meter"
    : meters.some((m) => m.id === link.meter)
      ? meterName(link.meter, meters)
      : `${link.meter} (tile gone)`;
  function changeIdentity(patch: Partial<ChoiceLink>) {
    const next = { ...link, ...patch };
    if (!meterPicked) next.meter = guessMeter(next, agents, meters, host?.host_id);
    if (next.meter) delete next.maxRunning;
    onChange(next);
  }
  return (
    <div className="space-y-2 rounded-md border border-border/70 p-2">
      <div className="flex items-end gap-2">
        <label className="flex min-w-0 flex-1 flex-col gap-1 text-xs">
          Agent
          {usableAgents.length > COMBOBOX_OPTION_THRESHOLD ? (
            <Combobox
              mode="select"
              options={[
                ...(link.agent && !usableAgents.some((item) => item.id === link.agent)
                  ? [
                      {
                        key: link.agent,
                        label: `${agent ? agentLabel(agent) : link.agent} (saved; not ready)`,
                        disabled: true,
                      },
                    ]
                  : []),
                ...usableAgents.map((item) => ({ key: item.id, label: agentLabel(item) })),
              ]}
              value={link.agent}
              onValueChange={(value) => changeIdentity({ agent: value, model: null, effort: null })}
              placeholder="Choose an agent"
              aria-label="Link agent"
              wrapOptions
              className="h-auto w-full rounded-none! bg-transparent p-0"
            />
          ) : (
            <OverflowTooltip text={selectedAgentLabel}>
              <select
                aria-label="Link agent"
                className={CHOICE_SELECT}
                value={link.agent}
                onChange={(e) =>
                  changeIdentity({ agent: e.target.value, model: null, effort: null })
                }
              >
                <option value="" disabled>
                  Choose an agent
                </option>
                {link.agent && !usableAgents.some((item) => item.id === link.agent) && (
                  <option value={link.agent} disabled hidden>
                    {agent ? agentLabel(agent) : link.agent} (saved; not ready)
                  </option>
                )}
                {usableAgents.map((a) => (
                  <option key={a.id} value={a.id}>
                    {agentLabel(a)}
                  </option>
                ))}
              </select>
            </OverflowTooltip>
          )}
        </label>
        {removable && (
          <Button
            aria-label="Remove link"
            size="icon"
            variant="ghost"
            className="size-8 shrink-0"
            onClick={onRemove}
          >
            <XIcon className="size-4" />
          </Button>
        )}
      </div>
      <div className="flex min-w-0 flex-col gap-1 text-xs">
        <span>Model</span>
        <SettingsOwner entry={SESSION_CHOICE_ENTRY} part="refreshModel">
          <CatalogModelField
            hostId={host?.host_id ?? null}
            harness={agent?.harness ?? ""}
            label="Link model"
            value={link.model ?? null}
            defaultLabel="Agent default"
            onChange={(nextModel) => changeIdentity({ model: nextModel, effort: null })}
            secondRow={
              <div className="flex min-w-0 flex-1 flex-col gap-1 text-xs">
                <span>Effort</span>
                <Combobox
                  mode="editable"
                  aria-label="Link effort"
                  placeholder={
                    efforts.length > 0
                      ? "Required"
                      : effortTarget !== undefined
                        ? "Not used"
                        : "Default"
                  }
                  value={link.effort ?? ""}
                  options={efforts.map((effort) => ({ key: effort, label: effort }))}
                  wrapOptions
                  className="h-auto w-full min-w-0 rounded-none! bg-transparent p-0"
                  onValueChange={(effort) => {
                    const next = effort.trim() || null;
                    if (next === (link.effort ?? null)) return;
                    onChange({ ...link, effort: next });
                  }}
                />
              </div>
            }
          />
        </SettingsOwner>
      </div>
      <label className="flex min-w-0 flex-col gap-1 text-xs">
        Permission tier
        <OverflowTooltip
          text={
            LINK_PERMISSION_CHOICES.find(({ value }) => value === (link.permissionTier ?? ""))
              ?.label ?? ""
          }
        >
          <select
            {...settingsControlProps(SESSION_CHOICE_ENTRY, "linkPermission")}
            className={CHOICE_SELECT}
            value={link.permissionTier ?? ""}
            onChange={(e) => {
              const next = { ...link };
              if (e.target.value) next.permissionTier = e.target.value as ChoicePermissionTier;
              else delete next.permissionTier;
              onChange(next);
            }}
          >
            {LINK_PERMISSION_CHOICES.map(({ value, label }) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </OverflowTooltip>
      </label>
      {variants.length > 1 && (
        <label className="flex min-w-0 flex-col gap-1 text-xs">
          Provider
          <OverflowTooltip text={selectedProviderLabel}>
            <select
              aria-label="Link provider"
              className={CHOICE_SELECT}
              value={link.model ?? ""}
              onChange={(event) => changeIdentity({ model: event.target.value, effort: null })}
            >
              {!offered && link.model && (
                <option value={link.model}>
                  {identity.provider ?? "Saved provider"} (not offered here)
                </option>
              )}
              {variants.map((item) => (
                <option key={item.id} value={item.id}>
                  {splitModelId(item.id).provider ?? "Default provider"}
                </option>
              ))}
            </select>
          </OverflowTooltip>
        </label>
      )}
      {link.model && !offered && variants.length === 1 && identity.provider && (
        <p className="text-xs text-muted-foreground">
          Saved provider {identity.provider} is not offered here. Select the model again to use the
          available provider.
        </p>
      )}
      {cxrouter && (
        <p
          className="rounded border border-border/60 bg-muted/30 px-2 py-1.5 text-xs"
          role="note"
          aria-label="cxrouter live route"
        >
          Follows cxrouter&apos;s live route.{" "}
          {cxrouter.status === "live" ? (
            cxrouter.now ? (
              cxrouter.fallback && cxrouter.now === cxrouter.fallback ? (
                <>
                  Judged now: <span className="font-medium">{cxrouter.now}</span> (route{" "}
                  {cxrouter.route}, matching{" "}
                  {cxrouter.fallbackOverridden ? "the configured fallback" : "the stored fallback"}
                  ).
                </>
              ) : (
                <>
                  Judged now: <span className="font-medium">{cxrouter.now}</span> (route{" "}
                  {cxrouter.route}). {cxrouterFallbackTitle} applies when that pool is at a quota
                  line.
                </>
              )
            ) : (
              <>
                Live route {cxrouter.route} maps to no pool, so admission uses{" "}
                {cxrouterFallbackLower}.
              </>
            )
          ) : cxrouter.status === "none-reported" ? (
            <>No live route is reported right now, so admission uses {cxrouterFallbackLower}.</>
          ) : cxrouter.reason === "loading" ? (
            <>Checking live route right now; {cxrouterFallbackLower} applies if unavailable.</>
          ) : cxrouter.reason === "error" ? (
            <>
              Live route check failed; admission still uses the host&apos;s live route when present,
              or {cxrouterFallbackLower}.
            </>
          ) : (
            <>
              Live route status is unavailable here; admission uses the host&apos;s live route when
              reported, or {cxrouterFallbackLower}.
            </>
          )}
        </p>
      )}
      <div className="flex items-end gap-2">
        <label className="flex min-w-0 flex-1 flex-col gap-1 text-xs">
          {cxrouter
            ? cxrouter.fallbackOverridden
              ? "Stored meter · quota counter"
              : "Fallback meter · quota counter"
            : "Meter · quota counter"}
          {meters.length > COMBOBOX_OPTION_THRESHOLD ? (
            <Combobox
              mode="select"
              options={[
                { key: "__none__", label: "No meter" },
                ...(link.meter && !meters.some((meter) => meter.id === link.meter)
                  ? [{ key: link.meter, label: `${link.meter} (tile gone)` }]
                  : []),
                ...meters.map((meter) => ({ key: meter.id, label: meter.display_name })),
              ]}
              value={link.meter ?? "__none__"}
              onValueChange={(value) => {
                onPickMeter();
                const next = { ...link, meter: value === "__none__" ? null : value };
                if (next.meter) delete next.maxRunning;
                onChange(next);
              }}
              aria-label="Link meter"
              wrapOptions
              className="h-auto w-full rounded-none! bg-transparent p-0"
            />
          ) : (
            <OverflowTooltip text={selectedMeterLabel}>
              <select
                aria-label="Link meter"
                className={CHOICE_SELECT}
                value={link.meter ?? ""}
                onChange={(e) => {
                  onPickMeter();
                  const next = { ...link, meter: e.target.value || null };
                  if (next.meter) delete next.maxRunning;
                  onChange(next);
                }}
              >
                <option value="">No meter</option>
                {link.meter && !meters.some((m) => m.id === link.meter) && (
                  <option value={link.meter}>{link.meter} (tile gone)</option>
                )}
                {meters.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.display_name}
                  </option>
                ))}
              </select>
            </OverflowTooltip>
          )}
        </label>
        {!link.meter && (
          <label className="flex w-28 flex-col gap-1 text-xs">
            Max running
            <Input
              aria-label="Link max running"
              className="h-8"
              type="number"
              min={0}
              step={1}
              placeholder="No limit"
              value={link.maxRunning ?? ""}
              onChange={(e) =>
                onChange({
                  ...link,
                  maxRunning: e.target.value === "" ? null : Number(e.target.value),
                })
              }
            />
            {link.maxRunning === 0 && (
              <span className="text-xs font-medium text-warning">Paused</span>
            )}
          </label>
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        The quota counter this link spends from, used by Limits, warning/stop lines and quota
        display; it is separate from provider, model and effort.
      </p>
      {link.meter && (
        <p className="text-xs text-muted-foreground" role="note">
          Meter max running:{" "}
          {limits
            ? limits[link.meter]?.maxRunning === 0
              ? "0 (Paused)"
              : (limits[link.meter]?.maxRunning ?? "No pool limit")
            : "See Limits"}
          . Agent rules may also apply.{" "}
          <a className="whitespace-nowrap underline" href="#session-choice-limits">
            Edit Limits
          </a>
        </p>
      )}
    </div>
  );
}

const FALLBACK_OPTIONS = [
  { mode: "drain", label: "Drain", hint: "Use this node up before going back" },
  { mode: "return", label: "Return", hint: "Go back as soon as an earlier node recovers" },
] as const;
const drainTime = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });

function FallbackModeControl({
  index,
  mode,
  since,
  onChange,
}: {
  index: number;
  mode: ChoiceFallbackMode;
  since?: number;
  onChange: (mode: ChoiceFallbackMode) => void;
}) {
  const id = useId();
  return (
    <div className="mb-1 space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span id={`${id}-label`} className="text-muted-foreground">
          Fallback {index}
        </span>
        <RadioGroup.Root
          aria-labelledby={`${id}-label`}
          aria-describedby={`${id}-hint`}
          orientation="horizontal"
          className="inline-flex gap-0.5 rounded-md bg-muted p-0.5"
          value={mode}
          onValueChange={(value: ChoiceFallbackMode) => onChange(value)}
        >
          {FALLBACK_OPTIONS.map(({ mode: option, label }) => (
            <RadioGroup.Item
              key={option}
              value={option}
              className="rounded px-2 py-1 text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring data-[state=checked]:bg-background data-[state=checked]:font-medium data-[state=checked]:text-foreground data-[state=checked]:shadow-xs"
            >
              {label}
            </RadioGroup.Item>
          ))}
        </RadioGroup.Root>
        {since !== undefined && (
          <Badge variant="secondary" className="text-xs tabular-nums">
            Draining since {drainTime.format(since * 1000)}
          </Badge>
        )}
      </div>
      <p id={`${id}-hint`} className="text-muted-foreground">
        {FALLBACK_OPTIONS.find((option) => option.mode === mode)?.hint}
      </p>
    </div>
  );
}

export function ChoiceChainEditor({
  links,
  drainTag,
  onChange,
  ...props
}: Omit<
  Parameters<typeof ChoiceLinkEditor>[0],
  "link" | "onChange" | "onRemove" | "removable" | "meterPicked" | "onPickMeter"
> & {
  links: ChoiceLink[];
  drainTag?: ChoiceDrainTag;
  onChange: (links: ChoiceLink[]) => void;
}) {
  const [manualMeters, setManualMeters] = useState(() =>
    links.map((link) => link.meter !== undefined),
  );
  return (
    <div className="space-y-2">
      {links.map((link, index) => (
        // eslint-disable-next-line react/no-array-index-key -- Chain slots are fully controlled and ordered by position.
        <div key={`link:${index}`}>
          {index > 0 && (
            <FallbackModeControl
              index={index}
              mode={link.fallbackMode ?? "return"}
              since={drainTag?.linkIndex === index ? drainTag.since : undefined}
              onChange={(mode) => {
                const next = { ...link };
                if (mode === "drain") next.fallbackMode = mode;
                else delete next.fallbackMode;
                onChange(links.map((item, i) => (i === index ? next : item)));
              }}
            />
          )}
          <ChoiceLinkEditor
            {...props}
            link={link}
            removable={links.length > 1}
            meterPicked={manualMeters[index] ?? false}
            onPickMeter={() =>
              setManualMeters((values) => links.map((_, i) => i === index || values[i]))
            }
            onRemove={() => {
              setManualMeters((values) => values.filter((_, i) => i !== index));
              onChange(links.filter((_, i) => i !== index));
            }}
            onChange={(next) => onChange(links.map((item, i) => (i === index ? next : item)))}
          />
        </div>
      ))}
      <Button
        variant="outline"
        size="sm"
        onClick={() => {
          setManualMeters((values) => [...values, false]);
          onChange([...links, { agent: "" }]);
        }}
      >
        + Fallback
      </Button>
    </div>
  );
}
