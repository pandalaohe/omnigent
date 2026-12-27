import { skipToken, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { OverflowTooltip } from "@/components/ui/overflow-tooltip";
import { useHosts } from "@/hooks/useHosts";
import { authenticatedFetch } from "@/lib/identity";
import { NATIVE_CODING_AGENTS } from "@/lib/nativeCodingAgents";
import { ApiError, apiErrorFromResponse } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";

import { SKILL_INVENTORY_ENTRY } from "./search/catalog/skills";
import { settingsControlProps } from "./search/settingsControl";
import { SettingsItem } from "./search/SettingsItem";

interface SkillInventoryItem {
  name: string;
  path: string;
  target: string | null;
  readers: string[];
  scope: "user" | "project";
  project_ids: string[];
  source: string;
  version: string | null;
  generation: string | null;
  status: "ready" | "dangling" | "unreadable";
}

interface SkillInventory {
  items: SkillInventoryItem[];
  projects: { id: string; name: string }[];
  warnings: string[];
}

const SELECT_CLASS =
  "h-11 w-full min-w-0 rounded-md border border-input bg-background ps-2 pe-7 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

const STATUS_LABELS: Record<SkillInventoryItem["status"], string> = {
  ready: "Ready",
  dangling: "Dangling link",
  unreadable: "Unreadable",
};

const READER_LABELS = new Map<string, string>(
  NATIVE_CODING_AGENTS.map(({ key, displayName }) => [key, displayName]),
);

function readerLabel(reader: string) {
  return READER_LABELS.get(reader) ?? reader;
}

async function fetchSkillInventory(hostId: string, signal: AbortSignal): Promise<SkillInventory> {
  const params = new URLSearchParams({ host_id: hostId });
  const response = await authenticatedFetch(`/v1/skill-inventory?${params}`, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as SkillInventory;
}

function inventoryErrorMessage(error: Error) {
  if (error instanceof ApiError && (error.status === 409 || error.status === 503)) {
    return "This host is offline.";
  }
  if (error instanceof ApiError && error.status === 426) {
    return "This host’s Omnigent version does not support the skill inventory. Update the host to view its skills.";
  }
  return "Couldn’t load skills for this host.";
}

export function SettingsSkillsSection() {
  const hosts = useHosts();
  const [selectedHostId, setSelectedHostId] = useState("");
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [selectedReader, setSelectedReader] = useState("");
  const ownedHosts = hosts.data ?? [];
  const host =
    ownedHosts.find((candidate) => candidate.host_id === selectedHostId) ??
    ownedHosts.find((candidate) => candidate.status === "online") ??
    ownedHosts[0];
  const inventory = useQuery({
    queryKey: ["skill-inventory", host?.host_id],
    queryFn:
      host?.status === "online"
        ? ({ signal }) => fetchSkillInventory(host.host_id, signal)
        : skipToken,
    retry: false,
  });

  const data = host?.status === "online" && !inventory.isError ? inventory.data : undefined;
  const projects = data?.projects ?? [];
  const items = data?.items ?? [];
  const readers = [...new Set(items.flatMap((item) => item.readers))].sort((first, second) =>
    readerLabel(first).localeCompare(readerLabel(second)),
  );
  const projectId = projects.some((project) => project.id === selectedProjectId)
    ? selectedProjectId
    : "";
  const reader = readers.includes(selectedReader) ? selectedReader : "";
  const visibleItems = items.filter(
    (item) =>
      (!projectId || item.project_ids.includes(projectId)) &&
      (!reader || item.readers.includes(reader)),
  );

  let status: string | undefined;
  let error: string | undefined;
  if (!host) {
    if (hosts.isPending) status = "Loading hosts…";
    else if (hosts.isError) error = "Couldn’t load your hosts.";
    else status = "Connect a host to view its skills.";
  } else if (host.status === "offline") {
    status = "This host is offline.";
  } else if (inventory.isError) {
    error = inventoryErrorMessage(inventory.error);
  } else if (!data) {
    status = "Loading skills…";
  } else if (!items.length) {
    status = "No skills found on this host.";
  } else if (!visibleItems.length) {
    status = "No skills match the selected filters.";
  }

  const hostLabel = host
    ? `${host.name || host.host_id}${host.status === "offline" ? " (offline)" : ""}`
    : "";
  const projectLabel = projects.find((project) => project.id === projectId)?.name ?? "All projects";
  const agentLabel = reader ? readerLabel(reader) : "All agents";

  return (
    <SettingsItem entry={SKILL_INVENTORY_ENTRY} className="min-w-0 space-y-4">
      <p className="text-sm text-muted-foreground">{SKILL_INVENTORY_ENTRY.description}</p>
      {host && (
        <div className="grid grid-cols-1 gap-3 @sm/settings:grid-cols-2 @lg/settings:grid-cols-3">
          <label className="flex min-w-0 flex-col gap-1.5 text-sm font-medium @sm/settings:col-span-2 @lg/settings:col-span-1">
            {SKILL_INVENTORY_ENTRY.parts.host}
            <OverflowTooltip text={hostLabel}>
              <span className="flex min-w-0">
                {/* Keep the native picker click from closing the touch tooltip. */}
                <select
                  {...settingsControlProps(SKILL_INVENTORY_ENTRY, "host")}
                  className={SELECT_CLASS}
                  value={host.host_id}
                  onClick={(event) => event.stopPropagation()}
                  onChange={(event) => {
                    setSelectedHostId(event.target.value);
                    setSelectedProjectId("");
                    setSelectedReader("");
                  }}
                >
                  {ownedHosts.map((candidate) => (
                    <option key={candidate.host_id} value={candidate.host_id}>
                      {candidate.name || candidate.host_id}
                      {candidate.status === "offline" ? " (offline)" : ""}
                    </option>
                  ))}
                </select>
              </span>
            </OverflowTooltip>
          </label>
          {projects.length > 0 && (
            <label className="flex min-w-0 flex-col gap-1.5 text-sm font-medium">
              {SKILL_INVENTORY_ENTRY.parts.project}
              <OverflowTooltip text={projectLabel}>
                <span className="flex min-w-0">
                  {/* Keep the native picker click from closing the touch tooltip. */}
                  <select
                    {...settingsControlProps(SKILL_INVENTORY_ENTRY, "project")}
                    className={SELECT_CLASS}
                    value={projectId}
                    onClick={(event) => event.stopPropagation()}
                    onChange={(event) => setSelectedProjectId(event.target.value)}
                  >
                    <option value="">All projects</option>
                    {projects.map((project) => (
                      <option key={project.id} value={project.id}>
                        {project.name}
                      </option>
                    ))}
                  </select>
                </span>
              </OverflowTooltip>
            </label>
          )}
          {readers.length > 0 && (
            <label className="flex min-w-0 flex-col gap-1.5 text-sm font-medium">
              {SKILL_INVENTORY_ENTRY.parts.agent}
              <OverflowTooltip text={agentLabel}>
                <span className="flex min-w-0">
                  {/* Keep the native picker click from closing the touch tooltip. */}
                  <select
                    {...settingsControlProps(SKILL_INVENTORY_ENTRY, "agent")}
                    className={SELECT_CLASS}
                    value={reader}
                    onClick={(event) => event.stopPropagation()}
                    onChange={(event) => setSelectedReader(event.target.value)}
                  >
                    <option value="">All agents</option>
                    {readers.map((candidate) => (
                      <option key={candidate} value={candidate}>
                        {readerLabel(candidate)}
                      </option>
                    ))}
                  </select>
                </span>
              </OverflowTooltip>
            </label>
          )}
        </div>
      )}
      {!!data?.warnings.length && (
        <aside className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm wrap-anywhere">
          <h2 className="font-medium text-amber-800 dark:text-amber-300">Inventory warnings</h2>
          <ul className="mt-1 list-disc space-y-1 ps-5">
            {[...new Set(data.warnings)].map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </aside>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {status && (
        <p role="status" className="text-sm text-muted-foreground">
          {status}
        </p>
      )}
      {visibleItems.length > 0 && (
        <ul aria-label="Skill inventory" className="divide-y rounded-lg border">
          {visibleItems.map((item) => (
            <SkillInventoryRow key={`${item.scope}:${item.path}`} item={item} />
          ))}
        </ul>
      )}
    </SettingsItem>
  );
}

function SkillInventoryRow({ item }: { item: SkillInventoryItem }) {
  const metadata = [
    { label: "Agents that look here", value: item.readers.map(readerLabel).join(", ") || "None" },
    { label: "Source", value: item.source },
    { label: "Scope", value: item.scope === "user" ? "User" : "Project" },
    { label: "Version", value: item.version },
    { label: "Generation", value: item.generation },
  ];

  return (
    <li className="min-w-0 space-y-3 p-3 wrap-anywhere @lg/settings:p-4">
      <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="min-w-0 text-sm font-semibold">{item.name}</h2>
        <Badge
          variant={item.status === "unreadable" ? "destructive" : "outline"}
          className={cn(
            "text-xs",
            item.status === "ready" &&
              "border-emerald-500/30 text-emerald-800 dark:text-emerald-300",
            item.status === "dangling" && "border-amber-500/30 text-amber-800 dark:text-amber-300",
          )}
        >
          {STATUS_LABELS[item.status]}
        </Badge>
      </div>
      <dl className="grid min-w-0 gap-3 text-sm @lg/settings:grid-cols-2">
        <div className="min-w-0 @lg/settings:col-span-2">
          <dt className="text-xs text-muted-foreground">Location</dt>
          <dd>
            <code className="text-xs wrap-anywhere">{item.path}</code>
          </dd>
        </div>
        {item.target !== null && (
          <div className="min-w-0 @lg/settings:col-span-2">
            <dt className="text-xs text-muted-foreground">Link target</dt>
            <dd>
              <code className="text-xs wrap-anywhere">{item.target}</code>
            </dd>
          </div>
        )}
        {metadata.map(
          ({ label, value }) =>
            value !== null && (
              <div key={label} className="min-w-0">
                <dt className="text-xs text-muted-foreground">{label}</dt>
                <dd>{value}</dd>
              </div>
            ),
        )}
      </dl>
    </li>
  );
}
