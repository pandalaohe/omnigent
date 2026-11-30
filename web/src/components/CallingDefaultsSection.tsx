// Settings › Harnesses: the per-host × harness master table of calling defaults,
// the model-catalog sync that fills its dropdowns, and the
// web-only carry-over switch. The resolution chain itself is server-side; this
// surface edits only the master layer and the cached catalogs.

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRightIcon } from "lucide-react";

import { AgentDefaultsTable, type AgentField } from "@/components/AgentDefaultsTable";
import { AgentContextTable } from "@/components/AgentContextTable";
import { AgentNameTag, nonNativeAgentKind } from "@/components/AgentNameTag";
import { SettingsPager } from "@/components/SettingsPager";
import { Segmented } from "@/components/ui/segmented";
import { HelpTip } from "@/components/HelpTip";
import { sessionDefaultModeOptions } from "@/lib/sessionDefaultModes";
import { Button } from "@/components/ui/button";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { useHosts } from "@/hooks/useHosts";
import { useAgentRegistry } from "@/hooks/useAgentRegistry";
import { useCustomAgents as useManagedAgents } from "@/hooks/useCustomAgents";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useHarnessCapabilities } from "@/lib/agentLabels";
import {
  agentConfiguredOnHost,
  agentSettingsHarnessLabel,
  customAgentSettingsPath,
  groupAgentHarnesses,
  harnessSettingsBadgeId,
} from "@/lib/agentSettings";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { customAgentsSettingsEnabled } from "@/lib/capabilities";
import { Link } from "@/lib/routing";
import {
  callingDefaultHarnesses,
  patchCallingDefaults,
  callingDefaultsPatch,
  useCallingDefaults,
  useCallingLastEnabled,
  writeCallingLastEnabled,
} from "@/lib/callingDefaults";
import {
  listCallingDefaultCatalogs,
  syncCallingDefaults,
  type CallingDefaultsCatalogRow,
} from "@/lib/callingDefaultsApi";
import { callingDefaultCatalogQueryKey } from "@/lib/callingDefaultCatalogQuery";
import { relativeTime } from "@/lib/relativeTime";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useCuratedOutHarnesses } from "@/hooks/useCuratedOutHarnesses";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { agentRootName } from "@/lib/forkHarness";
import { harnessReadinessOnHost } from "@/lib/harnessSetup";
import {
  nativeCodingAgentForAgentName,
  nativeCodingAgentForHarness,
} from "@/lib/nativeCodingAgents";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { setProjectHostAgent, useProjectHostAgents } from "@/lib/projectHostAgents";
import { customAgentForPicker, useCustomAgents } from "@/lib/customAgentsApi";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

const EMPTY_CATALOGS: CallingDefaultsCatalogRow[] = [];

function catalogFor(
  catalogs: readonly CallingDefaultsCatalogRow[],
  hostId: string,
  harness: string,
): CallingDefaultsCatalogRow | undefined {
  return catalogs.find((row) => row.host_id === hostId && row.harness === harness);
}

function lastSyncLabel(fetchedAt: number | null): string {
  if (fetchedAt === null) return "Not synced yet";
  const relative = relativeTime(fetchedAt * 1000);
  return relative === "now" ? "Last sync just now" : `Last sync ${relative} ago`;
}

export function CallingDefaultsSection() {
  const { data: hosts } = useHosts();
  const capabilities = useHarnessCapabilities();
  const registry = useAgentRegistry();
  const curatedOut = useCuratedOutHarnesses();
  const info = useServerInfo();
  const agentDetailsAvailable =
    info !== "loading" && info.agent_detail === true && customAgentsSettingsEnabled(info);
  const { query: installedAgents, pager: installedPager } = useManagedAgents(
    "user",
    agentDetailsAvailable,
  );
  const mobile = useIsMobileViewport();
  const [field, setField] = useState<AgentField | "prompt" | "provider">("model");
  const master = useCallingDefaults();
  const carryOver = useCallingLastEnabled();
  const { data: agents } = useAvailableAgents();
  const customCatalog = useCustomAgents();
  const templates = useProjectHostAgents();
  const [selectedHostId, setSelectedHostId] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const catalogKey = callingDefaultCatalogQueryKey();
  const catalogQuery = useQuery({
    queryKey: catalogKey,
    queryFn: listCallingDefaultCatalogs,
  });
  const catalogs = catalogQuery.data ?? EMPTY_CATALOGS;
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestedPairs = useRef(new Set<string>());
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const reloadCatalogs = async () => {
    await queryClient.cancelQueries({ queryKey: catalogKey, exact: true });
    await queryClient.invalidateQueries({ queryKey: catalogKey, exact: true });
  };

  const handleSync = async () => {
    setSyncing(true);
    setError(null);
    try {
      await syncCallingDefaults();
      await reloadCatalogs();
    } catch (err: unknown) {
      if (alive.current) setError(errorText(err));
    } finally {
      if (alive.current) setSyncing(false);
    }
  };

  const loadCatalog = (hostId: string, harness: string) => {
    const catalog = catalogFor(catalogs, hostId, harness);
    if (catalog && !catalog.stale && !catalog.error) return;
    const key = JSON.stringify([catalogKey, hostId, harness]);
    if (requestedPairs.current.has(key)) return;
    requestedPairs.current.add(key);
    void syncCallingDefaults({ hostId, harness })
      .then(reloadCatalogs)
      .catch((err: unknown) => {
        if (alive.current) setError(errorText(err));
      })
      .finally(() => requestedPairs.current.delete(key));
  };

  const hostList = hosts ?? [];
  const host = hostList.find((candidate) => candidate.host_id === selectedHostId) ?? hostList[0];
  const products = registry.items.filter((item) => item.key.startsWith("harness:") && item.harness);
  const harnesses = groupAgentHarnesses(
    [
      ...products.map((item) => item.harness!),
      ...callingDefaultHarnesses(capabilities),
      ...hostList.flatMap((candidate) =>
        Object.keys(candidate.configured_harnesses ?? {}).filter((row) => row.startsWith("acp:")),
      ),
    ],
    capabilities,
  ).filter((harness) => {
    const native = nativeCodingAgentForHarness(canonicalNativeHarness(harness));
    return !(native && curatedOut.has(native.harness));
  });
  const installedHarnesses = harnesses.filter((harness) =>
    hostList.some((candidate) => agentConfiguredOnHost(harness, candidate, capabilities)),
  );
  const names = Object.fromEntries(
    harnesses.map((harness) => [
      harness,
      agentSettingsHarnessLabel(
        harness,
        capabilities,
        products.find(
          (item) => item.harness === harness || item.aliasKeys?.includes(`harness:${harness}`),
        )?.label,
      ),
    ]),
  );
  const agentIds = Object.fromEntries(
    harnesses.map((harness) => [harness, harnessSettingsBadgeId(harness, registry.legacyProducts)]),
  );
  const seededProductNames = new Set(
    Object.values(registry.legacyProducts)
      .map((item) => item.name)
      .filter((name): name is string => typeof name === "string" && name.length > 0),
  );
  const detailRows = agentDetailsAvailable
    ? [
        ...registry.installedServerAgents.map((agent) => ({
          id: agent.id,
          name: agent.display_name,
          harness: agent.harness,
          integration_mode: agent.integration_mode,
        })),
        ...(installedAgents.data?.data ?? []).filter((agent) => {
          const root = agentRootName(agent.name);
          return !nativeCodingAgentForAgentName(root) && !seededProductNames.has(root);
        }),
      ].map(({ id, name, harness, integration_mode }) => {
        const kind = nonNativeAgentKind(
          harness,
          integration_mode ?? (harness ? capabilities[harness]?.integration_mode : undefined),
        );
        return {
          id,
          unavailable:
            hostList.length > 0 &&
            !!harness &&
            !hostList.some((candidate) => agentConfiguredOnHost(harness, candidate, capabilities)),
          content: (
            <Link
              to={customAgentSettingsPath(id)}
              state={{ fromAgentsTable: true }}
              aria-label={`${name} details`}
              aria-description={kind ?? undefined}
              componentId="settings.agents.detail"
              className="flex min-h-11 min-w-0 items-center justify-between gap-2 px-2.5 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <AgentNameTag agentId={id} name={name} harness={harness} kindTag={kind} />
              <ArrowRightIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden />
            </Link>
          ),
        };
      })
    : [];
  const fields = [
    { value: "model", label: "Model" },
    { value: "effort", label: "Thinking" },
    { value: "permission", label: "Permission" },
    { value: "prompt", label: "Prompt" },
    { value: "provider", label: "Provider" },
    ...(installedHarnesses.some(
      (harness) =>
        sessionDefaultModeOptions(harness, "speed", [], null, "default", capabilities).length > 0,
    )
      ? [{ value: "speed", label: "Speed" } as const]
      : []),
  ] as const;
  const templateAgents = selectableSessionAgents([
    ...(agents ?? []).filter((agent) => !agent.templateId),
    ...(customCatalog.data ?? []).map(customAgentForPicker),
  ]).filter((agent) =>
    agent.members?.length
      ? agent.members.every(
          (member) =>
            harnessReadinessOnHost(
              member.harness,
              member.host_id
                ? hostList.find((candidate) => candidate.host_id === member.host_id)
                : host,
            ).selectable,
        )
      : harnessReadinessOnHost(agent.harness, host).selectable,
  );
  const lastFetchedAt = catalogs.reduce<number | null>((newest, row) => {
    if (row.fetched_at === null) return newest;
    return newest === null ? row.fetched_at : Math.max(newest, row.fetched_at);
  }, null);

  return (
    <div className="flex min-w-0 flex-col gap-6" data-testid="calling-defaults-section">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Segmented<AgentField | "prompt" | "provider">
          label="Agent setting"
          options={fields}
          value={field}
          onChange={setField}
          className="flex-wrap"
        />
        <HelpTip label="About agent settings">
          Model, thinking, permission and speed set defaults for new sessions. Prompt opens Startup
          prompts. Provider shows the account reported by each host.
        </HelpTip>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <Button
          type="button"
          variant="outline"
          size="sm"
          loading={syncing}
          onClick={() => void handleSync()}
          data-testid="calling-defaults-sync"
        >
          Sync models
        </Button>
        <span className="min-w-0 truncate text-sm text-muted-foreground">
          {lastSyncLabel(lastFetchedAt)}
        </span>
      </div>
      {(error !== null || catalogQuery.error) && (
        <p role="alert" className="text-sm text-destructive">
          {error ?? errorText(catalogQuery.error)}
        </p>
      )}
      {(hostList.length > 0 || detailRows.length > 0) && (
        <>
          {mobile && host && (
            <Segmented
              label="Host"
              options={hostList.map((candidate) => ({
                value: candidate.host_id,
                label: candidate.name || candidate.host_id,
              }))}
              value={host.host_id}
              onChange={setSelectedHostId}
              className="flex-wrap"
            />
          )}
          {field === "prompt" || field === "provider" ? (
            <AgentContextTable
              field={field}
              hosts={hostList}
              visibleHostId={mobile ? host?.host_id : undefined}
              harnesses={harnesses}
              names={names}
              agentIds={agentIds}
              capabilities={capabilities}
              detailRows={detailRows}
              foldUnavailable
            />
          ) : (
            <AgentDefaultsTable
              hosts={hostList}
              visibleHostId={mobile ? host?.host_id : undefined}
              master={master}
              catalogs={catalogs}
              capabilities={capabilities}
              field={field}
              harnesses={harnesses}
              names={names}
              agentIds={agentIds}
              linkToDetails
              detailRows={detailRows}
              foldUnavailable
              onLoadCatalog={loadCatalog}
              onChange={(next) => patchCallingDefaults(callingDefaultsPatch(master, next))}
            />
          )}
        </>
      )}
      {agentDetailsAvailable && (
        <SettingsPager label="Installed agents pages" {...installedPager} />
      )}
      <details id="calling-defaults" className="border-t border-border pt-4">
        <summary className="cursor-pointer text-ui font-medium">New session options</summary>
        <div className="mt-4 flex min-w-0 flex-col gap-4">
          <div className="flex items-start gap-2 text-sm text-muted-foreground">
            <p>Defaults by host and harness. Projects can override them.</p>
            <HelpTip label="How session defaults are chosen">
              <p>
                Model, effort, speed and permission are resolved separately: explicit choice →
                project on this host and harness → this master table → SDK&apos;s Native project and
                master defaults → the Agent or harness default. A matching legacy project model can
                also take precedence over the master model.
              </p>
              <p>
                New Chat can reuse the last Agent, model, effort and speed for a project on this
                host; permission is resolved independently. Ordinary child sessions use the
                parent&apos;s project and host as context, without copying its running model. Named
                members use their saved settings and snapshot; empty model or effort can inherit
                when that snapshot is made. Smart Routing skips fixed model, effort, speed and
                permission defaults on automatic routes.
              </p>
            </HelpTip>
          </div>
          <div className="flex min-w-0 items-start justify-between gap-6">
            <div className="min-w-0 flex-1">
              <span className="text-ui font-medium">Reuse last session choices</span>
              <span className="mt-0.5 block text-sm text-muted-foreground">
                Reuses agent, model, effort and speed for this project and host; permission uses its
                defaults.
              </span>
            </div>
            <Switch
              aria-label="Reuse last session choices"
              checked={carryOver}
              onCheckedChange={writeCallingLastEnabled}
              className="shrink-0"
              data-testid="calling-defaults-carry-over"
              componentId="settings.calling_defaults.carry_over"
            />
          </div>
          {hostList.length === 0 ? (
            <p className="text-sm text-muted-foreground">No hosts are connected.</p>
          ) : (
            <div className="flex min-w-0 flex-col gap-4">
              {hostList.length > COMBOBOX_OPTION_THRESHOLD ? (
                <Combobox
                  mode="select"
                  options={hostList.map((candidate) => ({
                    key: candidate.host_id,
                    label: candidate.name || candidate.host_id,
                    description: candidate.status === "online" ? undefined : "Offline",
                  }))}
                  value={host?.host_id ?? ""}
                  onValueChange={setSelectedHostId}
                  aria-label="Host"
                  className="h-auto w-full rounded-none! bg-transparent p-0"
                />
              ) : (
                <Segmented
                  label="Host"
                  value={host?.host_id ?? ""}
                  onChange={setSelectedHostId}
                  className="flex-wrap"
                  options={hostList.map((candidate) => ({
                    value: candidate.host_id,
                    label: (
                      <span className="min-w-0 truncate">
                        {candidate.name || candidate.host_id}
                        {candidate.status !== "online" ? " (offline)" : ""}
                      </span>
                    ),
                    title: candidate.name || candidate.host_id,
                    testId: `calling-defaults-host-${candidate.host_id}`,
                  }))}
                />
              )}
              {host && (
                <div className="flex min-w-0 flex-col gap-2 rounded-md border p-3">
                  <span className="text-ui font-medium">New project agent</span>
                  {templateAgents.length > COMBOBOX_OPTION_THRESHOLD ? (
                    <div data-testid="new-project-agent">
                      <Combobox
                        mode="select"
                        options={[
                          { key: "__none__", label: "No template" },
                          ...templateAgents.map((agent) => ({
                            key: agent.id,
                            label: agent.display_name,
                            description: agent.name,
                          })),
                          ...(templates[host.host_id] &&
                          !templateAgents.some((agent) => agent.id === templates[host.host_id])
                            ? [
                                {
                                  key: templates[host.host_id]!,
                                  label: "Unavailable agent",
                                  disabled: true,
                                },
                              ]
                            : []),
                        ]}
                        value={templates[host.host_id] ?? "__none__"}
                        onValueChange={(value) =>
                          setProjectHostAgent(host.host_id, value === "__none__" ? null : value)
                        }
                        aria-label="New project agent"
                        className="h-auto w-full rounded-none! bg-transparent p-0"
                      />
                    </div>
                  ) : (
                    <Select
                      value={templates[host.host_id] ?? "__none__"}
                      onValueChange={(value) =>
                        setProjectHostAgent(host.host_id, value === "__none__" ? null : value)
                      }
                    >
                      <SelectTrigger
                        id="new-project-agent"
                        className="w-full min-w-0"
                        data-testid="new-project-agent"
                      >
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent position="popper" className="w-(--radix-select-trigger-width)">
                        <SelectItem value="__none__">No template</SelectItem>
                        {templateAgents.map((agent) => (
                          <SelectItem key={agent.id} value={agent.id}>
                            {agent.display_name}
                          </SelectItem>
                        ))}
                        {templates[host.host_id] &&
                          !templateAgents.some((agent) => agent.id === templates[host.host_id]) && (
                            <SelectItem value={templates[host.host_id]!} disabled>
                              Unavailable agent
                            </SelectItem>
                          )}
                      </SelectContent>
                    </Select>
                  )}
                  <p className="text-sm text-muted-foreground">
                    Used for new bindings when the project has no All hosts agent. Existing bindings
                    keep their agent.
                  </p>
                </div>
              )}
            </div>
          )}
        </div>
      </details>
    </div>
  );
}
