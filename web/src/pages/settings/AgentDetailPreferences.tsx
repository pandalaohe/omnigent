import { interfaceText } from "@/lib/interfaceText";
import { useId, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AgentDefaultsTable, type AgentField } from "@/components/AgentDefaultsTable";
import { AgentContextLimits } from "@/components/ContextUsageSettings";
import { KeepWarmTable } from "@/components/KeepWarmTable";
import { SettingsFormGrid, SettingsFormRow } from "@/components/SettingsFields";
import { Switch } from "@/components/ui/switch";
import { useAgentCatalog, useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useAgentRegistry } from "@/hooks/useAgentRegistry";
import { useHiddenPickerAgents } from "@/hooks/useHiddenPickerAgents";
import { useHosts } from "@/hooks/useHosts";
import { useAgentPins } from "@/lib/agentPins";
import { useHarnessCapabilities } from "@/lib/agentLabels";
import { useAgentControls } from "@/lib/agentControlsApi";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { agentConfiguredOnHost, agentSettingsPath } from "@/lib/agentSettings";
import { callingDefaultCatalogQueryKey } from "@/lib/callingDefaultCatalogQuery";
import {
  callingDefaultsPatch,
  patchCallingDefaults,
  useCallingDefaults,
} from "@/lib/callingDefaults";
import { listCallingDefaultCatalogs, syncCallingDefaults } from "@/lib/callingDefaultsApi";
import { customAgentForPicker, useCustomAgents } from "@/lib/customAgentsApi";
import { setPickerAgentHidden } from "@/lib/pickerEntryVisibility";
import { useProjectHostAgents } from "@/lib/projectHostAgents";
import { Link } from "@/lib/routing";
import type { AgentMatrixOwner, HarnessDetailOwner } from "./search/catalog/harnesses";
import { SettingsDataRegion } from "./search/settingsOwnership";

const DEFAULT_FIELDS: readonly { id: AgentField; label: string }[] = [
  { id: "model", label: "Model" },
  { id: "effort", label: "Thinking" },
  { id: "permission", label: "Permission" },
  { id: "speed", label: "Speed" },
];

function AgentCallingDefaults({
  harness,
  readOnly,
  owner,
}: {
  harness: string;
  readOnly?: boolean;
  owner?: AgentMatrixOwner;
}) {
  const { data: hosts = [] } = useHosts();
  const master = useCallingDefaults();
  const capabilities = useHarnessCapabilities();
  const { data: agentControls } = useAgentControls();
  const client = useQueryClient();
  const queryKey = callingDefaultCatalogQueryKey();
  const catalogs = useQuery({ queryKey, queryFn: listCallingDefaultCatalogs });
  const syncing = useRef(new Set<string>());
  const [syncFailed, setSyncFailed] = useState(false);
  const applicable = hosts.filter((host) => agentConfiguredOnHost(harness, host, capabilities));
  if (applicable.length === 0) return null;
  const loadCatalog = (hostId: string, key: string) => {
    if (
      catalogs.data?.some(
        (row) => row.host_id === hostId && row.harness === key && !row.stale && !row.error,
      )
    )
      return;
    if (syncing.current.has(hostId)) return;
    syncing.current.add(hostId);
    setSyncFailed(false);
    void syncCallingDefaults({ hostId, harness: key })
      .then(() => client.invalidateQueries({ queryKey, exact: true }))
      .catch(() => setSyncFailed(true))
      .finally(() => syncing.current.delete(hostId));
  };
  const sharedProps = {
    hosts,
    harnesses: [harness],
    master,
    capabilities,
    catalogs: catalogs.data ?? [],
    agentControls,
    onChange: (next: Parameters<typeof callingDefaultsPatch>[1]) =>
      patchCallingDefaults(callingDefaultsPatch(master, next)),
    onLoadCatalog: loadCatalog,
  };
  return (
    <section className="space-y-1.5" aria-label={interfaceText("agentDetailDefaults")}>
      <h3 className="text-ui font-medium">{interfaceText("agentDetailDefaults")}</h3>
      {(catalogs.isError || syncFailed) && (
        <p role="alert" className="text-sm text-destructive">
          {interfaceText("agentDetailModelsUnavailable")}
        </p>
      )}
      <div
        role="region"
        tabIndex={0}
        aria-label={interfaceText("agentDetailDefaults")}
        data-settings-control={owner ? `${owner.id}:defaultsMatrix` : undefined}
        data-testid="agent-defaults-matrix"
        className="max-w-full outline-none focus-visible:ring-2 focus-visible:ring-ring @[40rem]/settings:overflow-x-auto @[40rem]/settings:rounded-lg @[40rem]/settings:border @[40rem]/settings:border-border"
      >
        <table
          aria-label={interfaceText("agentDetailDefaults")}
          className="block w-full text-sm @[40rem]/settings:table @[40rem]/settings:border-separate @[40rem]/settings:border-spacing-0"
        >
          <thead className="hidden @[40rem]/settings:table-header-group">
            <tr>
              <th
                scope="col"
                className="sticky left-0 z-10 w-40 border-r border-b border-border bg-muted/40 px-3 py-1 text-left text-xs font-medium text-muted-foreground"
              >
                {interfaceText("agentDetailDefaultsHostColumn")}
              </th>
              {DEFAULT_FIELDS.map((field) => (
                <th
                  key={field.id}
                  scope="col"
                  className="border-r border-b border-border bg-muted/40 px-2.5 py-1 text-left text-xs font-medium text-muted-foreground last:border-r-0"
                >
                  {field.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="flex flex-col gap-1.5 @[40rem]/settings:table-row-group">
            {applicable.map((host) => (
              <SettingsDataRegion
                as="tr"
                entry={owner}
                region="defaultsCells"
                key={host.host_id}
                data-testid={`agent-defaults-host-${host.host_id}`}
                className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1 rounded-lg border border-border p-2 @[40rem]/settings:table-row @[40rem]/settings:rounded-none @[40rem]/settings:border-0 @[40rem]/settings:p-0"
              >
                <th
                  scope="row"
                  className="col-span-2 block pb-0.5 text-left text-xs font-medium text-foreground @[40rem]/settings:sticky @[40rem]/settings:left-0 @[40rem]/settings:z-10 @[40rem]/settings:table-cell @[40rem]/settings:border-r @[40rem]/settings:border-b @[40rem]/settings:border-border @[40rem]/settings:bg-background @[40rem]/settings:px-3 @[40rem]/settings:py-1 @[40rem]/settings:text-ui [tr:last-child_&]:@[40rem]/settings:border-b-0"
                >
                  <span
                    className="block min-w-0 wrap-anywhere @[40rem]/settings:max-w-44 @[40rem]/settings:truncate"
                    title={host.name || host.host_id}
                  >
                    {host.name || host.host_id}
                  </span>
                </th>
                {DEFAULT_FIELDS.map((field) => (
                  <td
                    key={`${host.host_id}:${field.id}`}
                    data-settings-region-row={owner ? true : undefined}
                    className="col-span-2 grid grid-cols-subgrid items-center @[40rem]/settings:table-cell @[40rem]/settings:border-r @[40rem]/settings:border-b @[40rem]/settings:border-border @[40rem]/settings:px-2.5 @[40rem]/settings:py-1 @[40rem]/settings:align-middle @[40rem]/settings:last:border-r-0 [tr:last-child_&]:@[40rem]/settings:border-b-0"
                  >
                    <span className="min-w-0 text-ui text-foreground @[40rem]/settings:hidden">
                      {field.label}
                    </span>
                    <AgentDefaultsTable
                      {...sharedProps}
                      field={field.id}
                      detail={{
                        harness,
                        host: host.host_id,
                        readOnly,
                        cellOnly: true,
                        settingsOwned: !!owner,
                      }}
                    />
                  </td>
                ))}
              </SettingsDataRegion>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function AgentPickerVisibility({
  id,
  name,
  inline = false,
}: {
  id: string;
  name: string;
  inline?: boolean;
}) {
  const switchId = useId();
  const { storedIds } = useAgentPins();
  const projectAgents = useProjectHostAgents();
  const configured = Object.values(projectAgents).filter(
    (agent): agent is string => agent !== null,
  );
  const catalog = useAgentCatalog();
  const agents = useAvailableAgents({
    pinnedAgentIds: [id, ...(storedIds ?? []), ...configured],
  });
  const library = useCustomAgents();
  const hidden = useHiddenPickerAgents();
  if (!agents.data || agents.isPlaceholderData || !library.data) return null;
  const entries = selectableSessionAgents([
    ...agents.data.filter((agent) => !agent.templateId || configured.includes(agent.id)),
    ...library.data.map(customAgentForPicker),
  ]);
  const entry = entries.find((candidate) => candidate.id === id);
  if (!entry || entry.name !== name) return null;
  const shared = [...entries, ...catalog.harnessAgents].some(
    (candidate) => candidate.id !== id && candidate.name === entry.name,
  );
  const readOnly = shared || !catalog.complete || agents.sessionDiscoveryError || library.isError;
  const control = readOnly ? (
    <span className="text-muted-foreground">
      {interfaceText(hidden.has(entry.name) ? "agentDetailPickerHidden" : "agentDetailPickerShown")}
    </span>
  ) : (
    <Switch
      id={switchId}
      checked={!hidden.has(entry.name)}
      onCheckedChange={(shown) => setPickerAgentHidden(entry.name, !shown)}
    />
  );
  if (inline) {
    return (
      <div className="inline-flex min-w-0 items-center gap-2 text-ui">
        {readOnly ? (
          <span>{interfaceText("agentDetailPickerVisibility")}</span>
        ) : (
          <label htmlFor={switchId} className="cursor-pointer">
            {interfaceText("agentDetailPickerVisibility")}
          </label>
        )}
        {control}
      </div>
    );
  }
  return (
    <SettingsFormRow
      label={interfaceText("agentDetailPickerVisibility")}
      htmlFor={readOnly ? undefined : switchId}
      kind="inline"
    >
      {control}
    </SettingsFormRow>
  );
}

export function HarnessPickerVisibility({
  agentId,
  name,
  inline = false,
}: {
  agentId?: string;
  name: string;
  inline?: boolean;
}) {
  const registry = useAgentRegistry();
  if (!agentId) return null;
  const product = registry.legacyProducts[agentId];
  return <AgentPickerVisibility id={agentId} name={product?.name ?? name} inline={inline} />;
}

export function HarnessAgentPreferences({
  harness,
  agentId,
  name,
  omitPickerVisibility = false,
  owner,
}: {
  harness: string;
  agentId?: string;
  name: string;
  omitPickerVisibility?: boolean;
  owner?: HarnessDetailOwner;
}) {
  const registry = useAgentRegistry();
  const product = agentId ? registry.legacyProducts[agentId] : undefined;
  const key = `harness:${harness}`;
  return (
    <>
      {!omitPickerVisibility && agentId && (
        <SettingsFormGrid>
          <AgentPickerVisibility id={agentId} name={product?.name ?? name} />
        </SettingsFormGrid>
      )}
      <AgentCallingDefaults harness={harness} owner={owner} />
      <KeepWarmTable detail={{ row: key }} />
      <AgentContextLimits agentName={product?.name ?? name} harness={harness} owner={owner} />
    </>
  );
}

export function InstalledAgentPreferences({
  agentId,
  name,
  harness,
  omitPickerVisibility = false,
  owner,
}: {
  agentId: string;
  name?: string;
  harness: string | null;
  omitPickerVisibility?: boolean;
  owner?: AgentMatrixOwner;
}) {
  const registry = useAgentRegistry();
  const product = registry.items.find((item) => item.key === `harness:${harness}`);
  const own = registry.items.find((item) => item.key === agentId);
  const ownName =
    name &&
    own?.name === name &&
    !own.aliasKeys?.length &&
    !registry.items.some(
      (item) =>
        item.key !== agentId &&
        item.harness === harness &&
        item.name?.toLocaleLowerCase() === name.toLocaleLowerCase(),
    )
      ? name
      : null;
  return (
    <>
      {!omitPickerVisibility && name && (
        <SettingsFormGrid>
          <AgentPickerVisibility id={agentId} name={name} />
        </SettingsFormGrid>
      )}
      {harness && (
        <>
          {product && (
            <p className="text-sm text-muted-foreground">
              {interfaceText("agentDetailSharedWith")}{" "}
              <Link to={agentSettingsPath(harness)} className="underline">
                {product.label}
              </Link>
            </p>
          )}
          <AgentCallingDefaults harness={harness} readOnly owner={owner} />
          {own ? (
            <KeepWarmTable detail={{ row: agentId }} />
          ) : (
            product && <KeepWarmTable detail={{ row: product.key, readOnly: true }} />
          )}
          {ownName ? (
            <AgentContextLimits agentName={ownName} harness={harness} owner={owner} />
          ) : product?.name ? (
            <AgentContextLimits agentName={product.name} harness={harness} readOnly owner={owner} />
          ) : null}
        </>
      )}
    </>
  );
}
