// Settings › Harnesses: the per-host × harness master table of calling defaults,
// the model-catalog sync that fills its dropdowns, and the
// web-only carry-over switch. The resolution chain itself is server-side; this
// surface edits only the master layer and the cached catalogs.

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRightIcon, LayersIcon, PlusIcon } from "lucide-react";

import { AgentDefaultsTable, type AgentField } from "@/components/AgentDefaultsTable";
import { ModelOverridesPanel } from "@/components/ModelOverridesPanel";
import { AgentContextTable } from "@/components/AgentContextTable";
import { AgentNameTag, nonNativeAgentKind } from "@/components/AgentNameTag";
import { AgentPermissionEditorSheet } from "@/components/AgentPermissionEditorSheet";
import { AgentModelEditorSheet } from "@/components/AgentModelEditorSheet";
import { CompositeTiersEditorSheet } from "@/components/CompositeTiersEditorSheet";
import { SettingsPager } from "@/components/SettingsPager";
import { Segmented } from "@/components/ui/segmented";
import { HelpTip } from "@/components/HelpTip";
import { useAgentControls, useAgentControlsMutations } from "@/lib/agentControlsApi";
import { interfaceText } from "@/lib/interfaceText";
import { sessionDefaultModeOptions } from "@/lib/sessionDefaultModes";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AgentBadgeDisplaySetting } from "@/components/AgentsSettings";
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
import { useSettingsOwnedAgents } from "@/hooks/useCustomAgents";
import { usePagedRows } from "@/hooks/usePagedRows";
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
import { Link, useLocation } from "@/lib/routing";
import {
  callingDefaultHarnesses,
  saveCallingDefaults,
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
import { harnessReadinessOnHost } from "@/lib/harnessSetup";
import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { setProjectHostAgent, useProjectHostAgents } from "@/lib/projectHostAgents";
import { customAgentForPicker, useCustomAgents } from "@/lib/customAgentsApi";
import { CUSTOM_AGENTS_LIST_ENTRY } from "@/pages/settings/search/catalog/customAgents";
import { AGENT_CALLING_DEFAULTS_ENTRY } from "@/pages/settings/search/catalog/harnesses";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { readLegacyCallingDefaultsDrafts } from "@/lib/userPreferencesSync";
import {
  SettingsControl,
  SettingsDataRegion,
  SettingsOwner,
} from "@/pages/settings/search/settingsOwnership";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

const EMPTY_CATALOGS: CallingDefaultsCatalogRow[] = [];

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
  const canInstall = customAgentsSettingsEnabled(info);
  const installedAgents = useSettingsOwnedAgents(canInstall);
  const [search, setSearch] = useState("");
  const searchTerm = search.trim().toLocaleLowerCase();
  const matches = (...values: (string | null | undefined)[]) =>
    values.join(" ").toLocaleLowerCase().includes(searchTerm);
  const mobile = useIsMobileViewport();
  const location = useLocation();
  const tabFromSearch = (urlSearch: string): AgentField | "prompt" | "provider" | null => {
    const tab = new URLSearchParams(urlSearch).get("tab");
    if (
      tab === "permission" ||
      tab === "model" ||
      tab === "effort" ||
      tab === "speed" ||
      tab === "prompt" ||
      tab === "provider"
    ) {
      return tab;
    }
    return null;
  };
  const [field, setField] = useState<AgentField | "prompt" | "provider">(
    () => tabFromSearch(location.search) ?? "model",
  );
  useEffect(() => {
    const nextTab = tabFromSearch(location.search);
    if (nextTab) setField(nextTab);
  }, [location.search]);
  const agentControlsQuery = useAgentControls();
  const agentControls = agentControlsQuery.data ?? null;
  const { save: saveAgentControlsDoc, reset: resetAgentControlsDoc } = useAgentControlsMutations();
  const [editingPermissionHarness, setEditingPermissionHarness] = useState<string | null>(null);
  const [editingModelHarness, setEditingModelHarness] = useState<string | null>(null);
  const [tiersEditorOpen, setTiersEditorOpen] = useState(false);
  const [resettingUnreadable, setResettingUnreadable] = useState(false);
  const master = useCallingDefaults();
  const earlierDrafts = readLegacyCallingDefaultsDrafts();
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
  const [overridesOpen, setOverridesOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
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
  const catalog = registry.serverAgents;
  const owned = installedAgents.data ?? (agents ?? []).filter((agent) => agent.mine === true);
  const saved = (customCatalog.data ?? []).map(customAgentForPicker);
  const ownedIds = new Set([...owned, ...saved].map((agent) => agent.id));
  const currentIds = new Set([...catalog, ...owned, ...saved].map((agent) => agent.id));
  const fromSessions = (agents ?? []).filter(
    (agent) => agent.sessionId && !agent.templateId && !currentIds.has(agent.id),
  );
  const serverRows = catalog.filter(
    (agent) =>
      !ownedIds.has(agent.id) &&
      !registry.legacyProducts[agent.id] &&
      matches(agent.display_name, agent.name, agent.description, agent.harness),
  );
  const ownedRows = [
    ...new Map(
      [
        ...fromSessions,
        ...saved,
        ...owned.map((agent) => ({ ...agent, display_name: agent.name })),
      ].map((agent) => [agent.id, agent]),
    ).values(),
  ].filter((agent) => matches(agent.display_name, agent.name, agent.description, agent.harness));
  const { pageRows: serverPage, ...serverPager } = usePagedRows(serverRows, {
    resetKey: searchTerm,
  });
  const { pageRows: ownedPage, ...ownedPager } = usePagedRows(ownedRows, { resetKey: searchTerm });
  const visibleHarnesses = harnesses.filter((harness) =>
    matches(
      names[harness],
      harness,
      products.find((item) => item.harness === harness)?.description,
      nonNativeAgentKind(harness, capabilities[harness]?.integration_mode),
    ),
  );
  const detailRows = [...serverPage, ...ownedPage].map(
    ({ id, display_name: name, harness, integration_mode }) => {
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
            to={`${customAgentSettingsPath(id)}${fromSessions.some((agent) => agent.id === id) ? "?source=session" : ""}`}
            state={{ fromAgentsTable: true }}
            {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "agentLink", { runtime: name })}
            aria-description={kind ?? undefined}
            componentId="settings.agents.detail"
            className="flex min-h-11 min-w-0 items-center justify-between gap-2 px-2.5 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
          >
            <AgentNameTag agentId={id} name={name} harness={harness} kindTag={kind} />
            <ArrowRightIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden />
          </Link>
        ),
      };
    },
  );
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

  const hostChoices = (showStatus: boolean) => (
    <SettingsDataRegion entry={AGENT_CALLING_DEFAULTS_ENTRY} region="hosts">
      <Segmented
        settingsRowAction="choose"
        label="Host"
        value={host?.host_id ?? ""}
        onChange={setSelectedHostId}
        className="flex-wrap"
        options={hostList.map((candidate) => ({
          value: candidate.host_id,
          label: showStatus ? (
            <span className="min-w-0 truncate">
              {candidate.name || candidate.host_id}
              {candidate.status !== "online" ? " (offline)" : ""}
            </span>
          ) : (
            <span className="min-w-0 wrap-anywhere whitespace-normal">
              {candidate.name || candidate.host_id}
            </span>
          ),
          title: showStatus ? candidate.name || candidate.host_id : undefined,
          testId: showStatus ? `calling-defaults-host-${candidate.host_id}` : undefined,
        }))}
      />
    </SettingsDataRegion>
  );

  return (
    <div className="flex min-w-0 flex-col gap-6" data-testid="calling-defaults-section">
      <SettingsItem entry={CUSTOM_AGENTS_LIST_ENTRY} id="custom-agents" className="space-y-3">
        <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2">
          <div className="flex min-w-0 flex-1 basis-56 items-center gap-2">
            <label
              htmlFor="agent-settings-search"
              className="shrink-0 text-ui font-medium text-foreground"
            >
              {interfaceText("agentsSearch")}
            </label>
            <Input
              {...settingsControlProps(CUSTOM_AGENTS_LIST_ENTRY, "search")}
              id="agent-settings-search"
              aria-label={interfaceText("agentsSearch")}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              className="min-w-36 flex-1"
            />
          </div>
          {info !== "loading" && (canInstall || !customCatalog.isError) && (
            <Button asChild variant="outline">
              <Link
                {...settingsControlProps(CUSTOM_AGENTS_LIST_ENTRY, "create")}
                to={customAgentSettingsPath("new")}
                componentId="settings.agents.create"
              >
                <PlusIcon className="size-4" aria-hidden />
                {interfaceText("agentsCreate")}
              </Link>
            </Button>
          )}
          <AgentBadgeDisplaySetting
            inline
            control={settingsControlProps(CUSTOM_AGENTS_LIST_ENTRY, "showBadges")}
          />
        </div>
        {(registry.isError || installedAgents.isError || customCatalog.isError) && (
          <p role="alert" className="text-sm">
            {interfaceText("agentsLoadFailed")}{" "}
            <Button
              {...settingsControlProps(CUSTOM_AGENTS_LIST_ENTRY, "retry")}
              variant="link"
              onClick={() => {
                registry.retry();
                if (canInstall) void installedAgents.refetch();
                if (customCatalog.isError) void customCatalog.refetch();
              }}
            >
              Retry
            </Button>
          </p>
        )}
      </SettingsItem>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Segmented<AgentField | "prompt" | "provider">
          data-settings-control={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:field`}
          label="Agent setting"
          options={fields}
          value={field}
          onChange={setField}
          className="flex-wrap"
        />
        <HelpTip
          label="About agent settings"
          data-settings-control={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:settingsHelp`}
        >
          Model, thinking, permission and speed set defaults for new sessions. Prompt opens Startup
          prompts. Provider shows the account reported by each host.
        </HelpTip>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <Button
          {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "syncModels")}
          type="button"
          variant="outline"
          size="sm"
          loading={syncing}
          onClick={() => void handleSync()}
          data-testid="calling-defaults-sync"
        >
          Sync models
        </Button>
        {field === "permission" && agentControls && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setTiersEditorOpen(true)}
            data-testid="agent-controls-tiers-button"
          >
            <LayersIcon className="mr-1.5 size-3.5" aria-hidden />
            {interfaceText("agentControlsTiersButton")}
          </Button>
        )}
        <span className="min-w-0 truncate text-sm text-muted-foreground">
          {lastSyncLabel(lastFetchedAt)}
        </span>
      </div>
      {(field === "permission" || field === "model") && agentControls?.unreadable && (
        <div
          role="alert"
          data-testid="agent-controls-unreadable-banner"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-destructive/50 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          <span>{interfaceText("agentControlsUnreadableBanner")}</span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={resettingUnreadable}
            data-testid="agent-controls-reset-unreadable"
            onClick={() => {
              setResettingUnreadable(true);
              void resetAgentControlsDoc()
                .catch((err: unknown) => {
                  if (alive.current) setError(errorText(err));
                })
                .finally(() => {
                  if (alive.current) setResettingUnreadable(false);
                });
            }}
          >
            {interfaceText("agentControlsResetAll")}
          </Button>
        </div>
      )}
      {(error !== null || catalogQuery.error || agentControlsQuery.error) && (
        <p role="alert" className="text-sm text-destructive">
          {error ?? errorText(catalogQuery.error ?? agentControlsQuery.error)}
        </p>
      )}
      {searchTerm &&
        !registry.isLoading &&
        !installedAgents.isFetching &&
        visibleHarnesses.length === 0 &&
        detailRows.length === 0 && (
          <p role="status" className="text-sm text-muted-foreground">
            {interfaceText("agentsNoSearchMatch")}
          </p>
        )}
      {(visibleHarnesses.length > 0 || detailRows.length > 0) && (
        <>
          {mobile && host && hostList.length > 1 && hostChoices(false)}
          {field === "prompt" || field === "provider" ? (
            <AgentContextTable
              field={field}
              hosts={hostList}
              visibleHostId={mobile ? host?.host_id : undefined}
              harnesses={visibleHarnesses}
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
              agentControls={agentControls}
              field={field}
              harnesses={visibleHarnesses}
              names={names}
              agentIds={agentIds}
              linkToDetails
              detailRows={detailRows}
              foldUnavailable
              onRefreshCatalog={async (hostId, harness) => {
                await syncCallingDefaults({ hostId, harness });
                await reloadCatalogs();
              }}
              onEditAgentPermissions={
                field === "permission" && agentControls
                  ? (harness) => setEditingPermissionHarness(harness)
                  : undefined
              }
              onEditAgentModels={
                field === "model" && agentControls
                  ? (harness) => setEditingModelHarness(harness)
                  : undefined
              }
              onChange={(next, before) => saveCallingDefaults(before, next)}
            />
          )}
        </>
      )}
      {field === "model" && (
        <>
          {earlierDrafts.length > 0 && (
            <details className="space-y-2 rounded-lg border p-3 text-sm">
              <summary
                {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "legacyDrafts")}
                className="cursor-pointer"
              >
                {interfaceText("overrideLegacyDrafts")}
              </summary>
              <p className="text-muted-foreground">{interfaceText("overrideLegacyDraftsHelp")}</p>
              {earlierDrafts.map((draft) => {
                if (!draft || typeof draft !== "object") return null;
                return (
                  <div key={JSON.stringify(draft)} className="space-y-1">
                    {Object.entries(draft).flatMap(([hostId, rows]) => {
                      if (!rows || typeof rows !== "object") return [];
                      return Object.entries(rows).map(([harness, values]) => {
                        if (!values || typeof values !== "object") return null;
                        return (
                          <p key={`${hostId}/${harness}`} className="break-all">
                            {hosts?.find((candidate) => candidate.host_id === hostId)?.name ??
                              hostId}{" "}
                            · {harness}
                            {" · "}
                            {Object.entries(values)
                              .filter(
                                ([, value]) =>
                                  typeof value === "string" || typeof value === "boolean",
                              )
                              .map(([key, value]) => `${key}: ${String(value)}`)
                              .join(" · ")}
                          </p>
                        );
                      });
                    })}
                  </div>
                );
              })}
            </details>
          )}
          <ModelOverridesPanel open={overridesOpen} onOpenChange={setOverridesOpen} />
        </>
      )}
      {agentControls && editingPermissionHarness !== null && (
        <AgentPermissionEditorSheet
          open={editingPermissionHarness !== null}
          onOpenChange={(open) => {
            if (!open) setEditingPermissionHarness(null);
          }}
          harness={editingPermissionHarness}
          agentName={names[editingPermissionHarness] ?? editingPermissionHarness}
          agent={agentControls.agents[editingPermissionHarness] ?? null}
          document={agentControls.document}
          onSaveDocument={saveAgentControlsDoc}
        />
      )}
      {agentControls && editingModelHarness !== null && (
        <AgentModelEditorSheet
          open={editingModelHarness !== null}
          onOpenChange={(open) => {
            if (!open) setEditingModelHarness(null);
          }}
          harness={editingModelHarness}
          agentName={names[editingModelHarness] ?? editingModelHarness}
          agent={agentControls.agents[editingModelHarness] ?? null}
          document={agentControls.document}
          hosts={hostList}
          initialHostId={mobile ? host?.host_id : undefined}
          catalogs={catalogs}
          syncingCatalogs={syncing}
          onSyncModels={async (hostId, harness) => {
            const rows = await syncCallingDefaults(hostId ? { hostId, harness } : undefined);
            await reloadCatalogs();
            return rows;
          }}
          onSaveDocument={saveAgentControlsDoc}
        />
      )}
      {agentControls && (
        <CompositeTiersEditorSheet
          open={tiersEditorOpen}
          onOpenChange={setTiersEditorOpen}
          tiers={agentControls.tiers}
          document={agentControls.document}
          onSaveDocument={saveAgentControlsDoc}
        />
      )}
      <SettingsPager label={interfaceText("agentsServerPages")} {...serverPager} />
      <SettingsPager label={interfaceText("agentsYourPages")} {...ownedPager} />
      <details id="calling-defaults" className="border-t border-border pt-4">
        <summary
          data-settings-control={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:sessionOptions`}
          className="cursor-pointer text-ui font-medium"
        >
          New session options
        </summary>
        <div className="mt-4 flex min-w-0 flex-col gap-4">
          <div className="flex items-start gap-2 text-sm text-muted-foreground">
            <p>Defaults by host and harness. Projects can override them.</p>
            <HelpTip
              label="How session defaults are chosen"
              data-settings-control={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:sessionHelp`}
            >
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
              {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "carryOver")}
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
                hostChoices(true)
              )}
              {host && (
                <div className="flex min-w-0 flex-col gap-2 rounded-md border p-3">
                  <span className="text-ui font-medium">New project agent</span>
                  {templateAgents.length > COMBOBOX_OPTION_THRESHOLD ? (
                    <div data-testid="new-project-agent">
                      <SettingsOwner entry={AGENT_CALLING_DEFAULTS_ENTRY} part="projectAgent">
                        <Combobox
                          settingsRuntimeName="agent"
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
                      </SettingsOwner>
                    </div>
                  ) : (
                    <SettingsControl entry={AGENT_CALLING_DEFAULTS_ENTRY} part="projectAgent">
                      <Select
                        value={templates[host.host_id] ?? "__none__"}
                        onValueChange={(value) =>
                          setProjectHostAgent(host.host_id, value === "__none__" ? null : value)
                        }
                      >
                        <SelectTrigger
                          {...settingsControlProps(AGENT_CALLING_DEFAULTS_ENTRY, "projectAgent")}
                          id="new-project-agent"
                          className="w-full min-w-0"
                          data-testid="new-project-agent"
                        >
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent
                          data-settings-overlay-owner={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:projectAgent`}
                          position="popper"
                          className="w-(--radix-select-trigger-width)"
                        >
                          <SelectItem value="__none__">No template</SelectItem>
                          {templateAgents.map((agent) => (
                            <SelectItem
                              data-settings-runtime-choice={`${AGENT_CALLING_DEFAULTS_ENTRY.id}:projectAgent`}
                              key={agent.id}
                              value={agent.id}
                            >
                              {agent.display_name}
                            </SelectItem>
                          ))}
                          {templates[host.host_id] &&
                            !templateAgents.some(
                              (agent) => agent.id === templates[host.host_id],
                            ) && (
                              <SelectItem value={templates[host.host_id]!} disabled>
                                Unavailable agent
                              </SelectItem>
                            )}
                        </SelectContent>
                      </Select>
                    </SettingsControl>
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
