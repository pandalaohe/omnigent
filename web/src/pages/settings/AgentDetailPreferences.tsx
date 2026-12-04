import { interfaceText } from "@/lib/interfaceText";
import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AgentDefaultsTable, type AgentField } from "@/components/AgentDefaultsTable";
import { AgentContextLimits } from "@/components/ContextUsageSettings";
import { KeepWarmTable } from "@/components/KeepWarmTable";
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

const DEFAULT_FIELDS: AgentField[] = ["model", "effort", "permission", "speed"];

function AgentCallingDefaults({ harness, readOnly }: { harness: string; readOnly?: boolean }) {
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
  return (
    <section className="space-y-3" aria-label={interfaceText("agentDetailDefaults")}>
      <h3 className="text-ui font-medium">{interfaceText("agentDetailDefaults")}</h3>
      {(catalogs.isError || syncFailed) && (
        <p role="alert" className="text-sm text-destructive">
          {interfaceText("agentDetailModelsUnavailable")}
        </p>
      )}
      {applicable.map((host) => (
        <div key={host.host_id} className="space-y-2">
          <h4 className="text-sm font-medium wrap-anywhere">{host.name || host.host_id}</h4>
          {DEFAULT_FIELDS.map((field) => (
            <AgentDefaultsTable
              key={field}
              field={field}
              detail={{ harness, host: host.host_id, readOnly }}
              hosts={hosts}
              harnesses={[harness]}
              master={master}
              capabilities={capabilities}
              catalogs={catalogs.data ?? []}
              agentControls={agentControls}
              onChange={(next) => patchCallingDefaults(callingDefaultsPatch(master, next))}
              onLoadCatalog={(hostId, key) => {
                if (
                  catalogs.data?.some(
                    (row) =>
                      row.host_id === hostId && row.harness === key && !row.stale && !row.error,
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
              }}
            />
          ))}
        </div>
      ))}
    </section>
  );
}

function AgentPickerVisibility({ id, name }: { id: string; name: string }) {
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
  return (
    <label className="flex min-w-0 flex-wrap items-center gap-3 text-sm">
      <span>{interfaceText("agentDetailPickerVisibility")}</span>
      {readOnly ? (
        <span className="text-muted-foreground">
          {interfaceText(
            hidden.has(entry.name) ? "agentDetailPickerHidden" : "agentDetailPickerShown",
          )}
        </span>
      ) : (
        <Switch
          checked={!hidden.has(entry.name)}
          onCheckedChange={(shown) => setPickerAgentHidden(entry.name, !shown)}
        />
      )}
    </label>
  );
}

export function HarnessAgentPreferences({
  harness,
  agentId,
  name,
}: {
  harness: string;
  agentId?: string;
  name: string;
}) {
  const registry = useAgentRegistry();
  const product = agentId ? registry.legacyProducts[agentId] : undefined;
  const key = `harness:${harness}`;
  return (
    <>
      {agentId && <AgentPickerVisibility id={agentId} name={product?.name ?? name} />}
      <AgentCallingDefaults harness={harness} />
      <AgentContextLimits agentName={product?.name ?? name} harness={harness} />
      <KeepWarmTable detail={{ row: key }} />
    </>
  );
}

export function InstalledAgentPreferences({
  agentId,
  name,
  harness,
}: {
  agentId: string;
  name?: string;
  harness: string | null;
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
      {name && <AgentPickerVisibility id={agentId} name={name} />}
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
          <AgentCallingDefaults harness={harness} readOnly />
          {ownName ? (
            <AgentContextLimits agentName={ownName} harness={harness} />
          ) : product?.name ? (
            <AgentContextLimits agentName={product.name} harness={harness} readOnly />
          ) : null}
          {own ? (
            <KeepWarmTable detail={{ row: agentId }} />
          ) : (
            product && <KeepWarmTable detail={{ row: product.key, readOnly: true }} />
          )}
        </>
      )}
    </>
  );
}
