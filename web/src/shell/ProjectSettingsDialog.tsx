// Project settings: entry folders and per-host session defaults first;
// repositories and worktree options on the second page. Entry/default changes
// apply on Save; repository actions save immediately. Label-only folders are
// promoted to projects on Save. Unset fields inherit their existing defaults.

import {
  ChevronDownIcon,
  MoreHorizontalIcon,
  PencilIcon,
  RotateCcwIcon,
  Trash2Icon,
} from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, type FormEvent, useEffect, useId, useMemo, useRef, useState } from "react";
import { BlockedAgentsSection } from "@/components/BlockedAgentsSection";
import { SessionDefaultModeSelect } from "@/components/SessionDefaultModeSelect";
import {
  normalizeOrchestrationDraft,
  ProjectOrchestrationView,
  seedOrchestrationDraft,
  type ProjectOrchestrationDraft,
} from "@/components/ProjectOrchestrationView";
import { ProjectAttentionSettingsSection } from "@/pages/taskBoard/TaskAttentionSettings";
import { PickerShell } from "@/components/PickerShell";
import { SelectionList, type PickerItem } from "@/components/SelectionList";
import { resolveMulti, summarizeMulti, type MultiValue } from "@/lib/multiSelection";
import { HelpTip } from "@/components/HelpTip";
import {
  sessionDefaultModeOptions,
  sessionModeHandler,
  type HarnessCapabilityMap,
} from "@/lib/sessionDefaultModes";
import { useHarnessCapabilities } from "@/lib/agentLabels";
import { AgentNameTag, nonNativeAgentKind } from "@/components/AgentNameTag";
import {
  ALL_HOSTS_BLOCK_KEY,
  normalizeBlockedAgents,
  projectBlockedAgents,
} from "@/lib/projectAgentBlocks";
import { normalizeAgyPermissionTier } from "@/lib/nativeHarnessModes";
import { reconcileSpeed } from "@/lib/speedTiers";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { MODEL_SELECT_DEFAULT } from "@/components/HarnessConfigControls";
import { LevelMeter } from "@/components/ui/level-meter";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { FactoryOptInField } from "@/projectHome/FactoryOptInField";
import { FactorySlackLinksSettings } from "@/projectHome/FactorySlackLinksSettings";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useProjectConfig, useUpdateProjectConfig } from "@/hooks/useConversations";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { useHosts, type Host } from "@/hooks/useHosts";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { isSdkAgent, selectableSessionAgents } from "@/lib/agentGrouping";
import {
  callingDefaultParent,
  callingHarnessLabel,
  resolveProjectInheritedField,
  setCallingDefaultField,
  useCallingDefaults,
  type CallingDefaultField,
} from "@/lib/callingDefaults";
import {
  listCallingDefaultCatalogs,
  syncCallingDefaults,
  type CallingDefaultsCatalogRow,
} from "@/lib/callingDefaultsApi";
import { sandboxOptionLabel } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { nativeModelLabel, normalizeEffortLabel } from "@/lib/composerModelLabel";
import { shouldGuardDialogDismiss } from "@/lib/dialogDismissGuard";
import { harnessReadinessOnHost } from "@/lib/harnessSetup";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import { effortLevelsFor } from "@/lib/modelEffortOptions";
import {
  isNativeCodingAgent,
  nativeAgentHasCapability,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import {
  createProject,
  deleteProjectEntry,
  getProjectCollaboration,
  getProject,
  listProjects,
  listProjectEntries,
  patchProjectCallingDefaults,
  putProjectEntry,
  type PostBindResult,
  type ProjectConfig,
  type ProjectHostEntry,
  type Project,
} from "@/lib/projectsApi";
import { ApiError } from "@/lib/sessionsApi";
import type { NativeModelOption } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import { AgentHarnessPicker } from "./NewChatDialog";
import { ProjectCodeSection } from "./ProjectCodeSection";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";

/** Select sentinel for "no default" — Radix Select can't hold an empty value. */
const NONE = "__none__";

/** List-row id for the legacy all-hosts fallback row (never a real host id). */
const ALL_HOSTS = "__all_hosts__";

function ResetDefaultsHelp({
  harness,
  capabilities,
}: {
  harness: string;
  capabilities?: HarnessCapabilityMap;
}) {
  if (callingDefaultParent(harness, capabilities)) {
    return (
      <>
        Clears this row; model first tries All hosts for the same agent, then all values use this
        host&apos;s Settings defaults, then Native host defaults, then the agent&apos;s own default.
      </>
    );
  }
  return (
    <>
      Clears this row; model first tries All hosts for the same agent, then all values use this
      host&apos;s Settings defaults, then the agent&apos;s own default.
    </>
  );
}

function CallingFieldLabel({ field }: { field: CallingDefaultField }) {
  if (field === "model") return <>Model</>;
  if (field === "effort") return <>Effort</>;
  if (field === "speed") return <>Speed</>;
  return <>Permission</>;
}

/** A labeled row: label + optional hint on the left, the control on the right. */
function Field({
  label,
  hint,
  htmlFor,
  switchRow = false,
  children,
}: {
  label: string;
  hint?: string;
  htmlFor?: string;
  switchRow?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div
      className={
        switchRow
          ? "grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-start gap-3 sm:grid-cols-[minmax(0,1fr)_18rem]"
          : "grid min-w-0 grid-cols-1 gap-1.5 sm:grid-cols-[minmax(0,1fr)_18rem] sm:gap-4"
      }
    >
      <label htmlFor={htmlFor} className="flex min-w-0 flex-col pt-1.5">
        <span className="flex items-center gap-2 font-medium text-ui">
          {label}
          {hint && <HelpTip label={`About ${label.toLowerCase()}`}>{hint}</HelpTip>}
        </span>
      </label>
      <div className="min-w-0 w-full">{children}</div>
    </div>
  );
}

/** Trim a text input to `undefined` when blank, so an empty field stores no
 *  default (an unset key) rather than an empty string. */
function trimOrUndef(value: string): string | undefined {
  const trimmed = value.trim();
  return trimmed === "" ? undefined : trimmed;
}

/** A draft entry row: one project directory per host. */
interface DirectoryRow {
  hostId: string;
  path: string;
}

/** One harness entry inside a host's calling-defaults draft. */
interface HarnessSetDraft {
  speed?: string | null;
  permission?: string | null;
  model: string | null;
  effort: string | null;
}

/** One host's draft: its directory entry plus `config.calling_defaults[host]`. */
interface HostRowDraft extends DirectoryRow {
  agentId: string | null;
  /** Per-harness overrides; only the effective default agent's harness is
   *  rendered and persisted on Save. */
  harnesses: Record<string, HarnessSetDraft>;
}

interface CopySelection {
  hostId: string;
  harness: string;
  source: Project;
  targets: Project[];
  selection: MultiValue;
  fields: Record<CallingDefaultField, boolean>;
  targetEntries: Record<string, ProjectHostEntry[] | null>;
  entryErrors: Record<string, string>;
}

/**
 * Seed the directory rows from the project's stored entries. With no entry
 * yet, the config's legacy `workspace` stands in when it names a concrete
 * default host: for a label-only folder Save promotes that row into an entry,
 * while a real project only shows it and keeps the stored value on Save.
 */
function seedDirectoryRows(entries: ProjectHostEntry[], config: ProjectConfig): DirectoryRow[] {
  if (entries.length > 0) {
    return entries.map((entry) => ({ hostId: entry.host_id, path: entry.workspace }));
  }
  const hostId = config.host_id;
  const workspace = trimOrUndef(config.workspace ?? "");
  if (hostId !== undefined && hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE && workspace) {
    return [{ hostId, path: workspace }];
  }
  return [];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function sameDefaults(left: unknown, right: unknown): boolean {
  const canonical = (value: unknown): string => {
    if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
    if (isRecord(value)) {
      return `{${Object.keys(value)
        .sort()
        .map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`)
        .join(",")}}`;
    }
    return JSON.stringify(value) ?? "null";
  };
  return canonical(left) === canonical(right);
}

function sanitizeHarnessSet(value: unknown): HarnessSetDraft {
  const set: HarnessSetDraft = { model: null, effort: null };
  if (!isRecord(value)) return set;
  if (typeof value.model === "string" && value.model !== "") set.model = value.model;
  if (typeof value.effort === "string" && value.effort !== "") set.effort = value.effort;
  for (const field of ["speed", "permission"] as const) {
    if (typeof value[field] === "string" && value[field] !== "") set[field] = value[field];
  }
  return set;
}

/** Parse one stored `calling_defaults[host]`; malformed fields are dropped. */
function sanitizeHostDefault(value: unknown): {
  agentId: string | null;
  harnesses: Record<string, HarnessSetDraft>;
} {
  const parsed: { agentId: string | null; harnesses: Record<string, HarnessSetDraft> } = {
    agentId: null,
    harnesses: {},
  };
  if (!isRecord(value)) return parsed;
  if (typeof value.agent_id === "string" && value.agent_id !== "") parsed.agentId = value.agent_id;
  if (isRecord(value.harnesses)) {
    for (const [harness, entry] of Object.entries(value.harnesses)) {
      if (harness !== "") parsed.harnesses[harness] = sanitizeHarnessSet(entry);
    }
  }
  return parsed;
}

/**
 * Seed the host rows from the entries plus the stored calling defaults. A host
 * with a stored default but no entry still gets a row, so its setting stays
 * visible (and deletable) instead of being dropped by the next save.
 */
function seedHostRows(entries: ProjectHostEntry[], config: ProjectConfig): HostRowDraft[] {
  const rows: HostRowDraft[] = seedDirectoryRows(entries, config).map((row) => ({
    ...row,
    agentId: null,
    harnesses: {},
  }));
  const defaults = isRecord(config.calling_defaults) ? config.calling_defaults : {};
  for (const [hostId, value] of Object.entries(defaults)) {
    if (hostId === "") continue;
    const parsed = sanitizeHostDefault(value);
    const existing = rows.find((row) => row.hostId === hostId);
    if (existing) {
      existing.agentId = parsed.agentId;
      existing.harnesses = parsed.harnesses;
    } else {
      rows.push({ hostId, path: "", ...parsed });
    }
  }
  const blocked = isRecord(config.blocked_agents) ? config.blocked_agents : {};
  for (const hostId of Object.keys(blocked)) {
    if (hostId === "" || hostId === ALL_HOSTS_BLOCK_KEY) continue;
    if (!rows.some((row) => row.hostId === hostId)) {
      rows.push({ hostId, path: "", agentId: null, harnesses: {} });
    }
  }
  return rows;
}

/** Build the server-shaped `config.calling_defaults`, keeping only each host's
 *  effective default agent's harness row when agents are resolved. */
function buildCallingDefaults(
  rows: readonly HostRowDraft[],
  agents?: readonly AvailableAgent[],
  projectAgentId?: string | null,
): ProjectConfig["calling_defaults"] {
  const defaults: NonNullable<ProjectConfig["calling_defaults"]> = {};
  for (const row of rows) {
    const entry: NonNullable<ProjectConfig["calling_defaults"]>[string] = {};
    if (row.agentId) entry.agent_id = row.agentId;
    const effectiveAgentId = row.agentId ?? projectAgentId ?? null;
    const resolvedAgent =
      agents && effectiveAgentId ? (agents.find((a) => a.id === effectiveAgentId) ?? null) : null;
    const keepOnlyHarness =
      agents && (effectiveAgentId === null || resolvedAgent !== null)
        ? selectedHarnessFor(resolvedAgent)
        : undefined;
    const harnesses: NonNullable<typeof entry.harnesses> = {};
    for (const [harness, set] of Object.entries(row.harnesses)) {
      if (keepOnlyHarness !== undefined && harness !== keepOnlyHarness) continue;
      const clean: { model?: string; effort?: string; speed?: string; permission?: string } = {};
      if (set.model) clean.model = set.model;
      if (set.effort) clean.effort = set.effort;
      if (set.speed) clean.speed = set.speed;
      if (set.permission) clean.permission = set.permission;
      if (Object.keys(clean).length > 0) harnesses[harness] = clean;
    }
    if (Object.keys(harnesses).length > 0) entry.harnesses = harnesses;
    if (Object.keys(entry).length > 0) defaults[row.hostId] = entry;
  }
  return Object.keys(defaults).length > 0 ? defaults : undefined;
}

/** The harness's ladder, keeping a stored value the catalog doesn't list. */
function effortLevelsForSet(
  harness: string,
  models: readonly NativeModelOption[],
  set: HarnessSetDraft,
): string[] {
  const levels = Array.from(new Set(effortLevelsFor(harness, models, set.model) ?? []));
  if (set.effort && !levels.includes(set.effort)) levels.unshift(set.effort);
  return levels;
}

/** Inherited effort, else the default effort the effective model advertises. */
function inheritedEffortForSet(
  inherited: string | null,
  models: readonly NativeModelOption[],
  effectiveModel: string | null,
): string | null {
  if (inherited !== null) return inherited;
  const model = effectiveModel
    ? models.find((row) => row.id === effectiveModel)
    : models.find((row) => row.isDefault);
  return model?.defaultReasoningEffort ?? null;
}

/** The canonical harness an agent runs, or null for an unknown bundle. */
function agentHarness(agent: AvailableAgent): string | null {
  return nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness ?? null;
}

/** A joint agent stores no model / effort of its own — its members do. */
function isJointAgent(agent: AvailableAgent): boolean {
  return agent.id.startsWith("ca_") || (agent.members?.length ?? 0) > 1;
}

/** The harness whose model / effort the host detail shows as "the set". */
function selectedHarnessFor(agent: AvailableAgent | null): string | null {
  if (agent === null || isJointAgent(agent)) return null;
  return agentHarness(agent);
}

/** Same usability rule as the composer picker: unready agents aren't offered. */
function agentUsableOnHost(agent: AvailableAgent, host: Host | undefined): boolean {
  if (agent.id.startsWith("ca_") && !agent.harness) return true;
  return harnessReadinessOnHost(agent.harness, host).selectable;
}

function pairKey(hostId: string, harness: string): string {
  return `${hostId}\u0000${harness}`;
}

function catalogFor(
  catalogs: readonly CallingDefaultsCatalogRow[],
  hostId: string,
  harness: string,
): CallingDefaultsCatalogRow | undefined {
  return catalogs.find((row) => row.host_id === hostId && row.harness === harness);
}

/** Whether a catalog row accepts *model*: the server matches `id` or `model`. */
function catalogAccepts(row: CallingDefaultsCatalogRow, model: string): boolean {
  return row.models.some((option) => option.id === model || option.model === model);
}

/** Merge filtered-sync rows over the loaded list, replacing matching pairs. */
function mergeCatalogRows(
  previous: readonly CallingDefaultsCatalogRow[],
  next: readonly CallingDefaultsCatalogRow[],
): CallingDefaultsCatalogRow[] {
  const byPair = new Map(previous.map((row) => [pairKey(row.host_id, row.harness), row]));
  for (const row of next) byPair.set(pairKey(row.host_id, row.harness), row);
  return [...byPair.values()];
}

function catalogModelLabel(
  catalogs: readonly CallingDefaultsCatalogRow[],
  hostId: string,
  harness: string,
  model: string | null,
): string | null {
  if (!model) return null;
  const option = catalogFor(catalogs, hostId, harness)?.models.find(
    (candidate) => candidate.id === model,
  );
  return option ? nativeModelLabel(option) : model;
}

const CALLING_FIELDS = ["model", "effort", "speed", "permission"] as const;
/** The list row's chip: agent · model · effort, or the unset fallback. */
function hostRowSummary(
  row: HostRowDraft,
  agents: readonly AvailableAgent[],
  catalogs: readonly CallingDefaultsCatalogRow[],
  projectAgentId: string | null,
): string {
  const effectiveAgentId = row.agentId ?? projectAgentId;
  const agent = effectiveAgentId ? (agents.find((a) => a.id === effectiveAgentId) ?? null) : null;
  if (agent === null && effectiveAgentId) {
    // Discovery hasn't resolved the stored agent; show its id, not "Not set".
    return effectiveAgentId;
  }
  if (agent) {
    const parts = [row.agentId ? agent.display_name : `Project agent · ${agent.display_name}`];
    if (isJointAgent(agent)) {
      parts.push("Set by members");
    } else {
      const harness = selectedHarnessFor(agent);
      const set = harness ? row.harnesses[harness] : undefined;
      const model = harness
        ? catalogModelLabel(catalogs, row.hostId, harness, set?.model ?? null)
        : null;
      if (model) parts.push(model);
      if (set?.effort) parts.push(normalizeEffortLabel(set.effort));
    }
    return parts.join(" · ");
  }
  return "Agent not set";
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong. Try again.";
}

/** Hook statuses surfaced as a warning and that keep the dialog open on Save. */
const WARNING_HOOK_STATUSES = new Set(["failed", "timed_out", "unreachable"]);

function hookStatusLabel(status: string): string {
  return status === "timed_out" ? "timed out" : status;
}

const SYNC_ALL_KEY = ["calling-defaults", "sync-all"] as const;
const SYNC_ALL_STALE_MS = 5 * 60_000;

/**
 * The cached `(host, harness)` catalogs behind the model dropdowns. Opening
 * the dialog lists the cached rows and starts one full sync (every online
 * host × configured harness, same as Settings › Calling defaults › "Sync
 * models"), replacing the list when it lands. Failures are ignored — the
 * cached rows stay, and a missing pair still offers the stored value +
 * Default. Reopens within five minutes share the in-flight / fresh sync.
 */
function useCallingDefaultCatalogs(open: boolean) {
  const queryClient = useQueryClient();
  const [catalogs, setCatalogs] = useState<CallingDefaultsCatalogRow[]>([]);
  const [refreshing, setRefreshing] = useState(false);
  const requestedPairs = useRef(new Set<string>());
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  useEffect(() => {
    if (!open) return;
    // Scoped to this opening: responses from an earlier opening are dropped,
    // and a list answering after the sync must not overwrite its rows.
    let active = true;
    let synced = false;
    requestedPairs.current.clear();
    void listCallingDefaultCatalogs()
      .then((rows) => {
        if (active && !synced) setCatalogs(rows);
      })
      .catch(() => {
        // Dropdowns fall back to the stored value + Default.
      });
    const lastSync = queryClient.getQueryState(SYNC_ALL_KEY);
    const fresh =
      lastSync?.status === "success" && Date.now() - lastSync.dataUpdatedAt < SYNC_ALL_STALE_MS;
    if (!fresh) {
      setRefreshing(true);
      void queryClient
        .fetchQuery({
          queryKey: SYNC_ALL_KEY,
          queryFn: () => syncCallingDefaults(),
          staleTime: SYNC_ALL_STALE_MS,
        })
        .then((rows) => {
          if (!active) return;
          synced = true;
          // The sync is the snapshot; only pairs a per-host dropdown synced
          // during this opening survive it.
          setCatalogs((previous) =>
            mergeCatalogRows(
              previous.filter((row) =>
                requestedPairs.current.has(pairKey(row.host_id, row.harness)),
              ),
              rows,
            ),
          );
        })
        .catch(() => {
          // A failed sync leaves the cached rows in place.
        })
        .finally(() => {
          if (active) setRefreshing(false);
        });
    }
    return () => {
      active = false;
      setRefreshing(false);
    };
  }, [open, queryClient]);
  const ensureCatalog = (hostId: string, harness: string) => {
    if (catalogFor(catalogs, hostId, harness) !== undefined) return;
    const key = pairKey(hostId, harness);
    if (requestedPairs.current.has(key)) return;
    requestedPairs.current.add(key);
    void syncCallingDefaults({ hostId, harness })
      .then((rows) => {
        if (alive.current) setCatalogs((previous) => mergeCatalogRows(previous, rows));
      })
      .catch(() => {
        // A failed sync leaves the pair absent; the dropdown stays usable.
      });
  };
  return { catalogs, ensureCatalog, refreshing };
}

// Inside the <form>, Radix's hidden native <select> reports a new controlled
// value it has no option for yet as ""; no item has value "", so it's no pick.
function onPick(handler: (value: string) => void): (value: string) => void {
  return (value) => {
    if (value !== "") handler(value);
  };
}

/** A "Default"-clearing model dropdown for one (host, harness) catalog pair. */
function HostModelSelect({
  value,
  models,
  testId,
  disabled,
  onOpen,
  onOpenChange,
  onChange,
  inheritLabel,
}: {
  value: string | null;
  models: readonly NativeModelOption[];
  testId: string;
  disabled?: boolean;
  onOpen?: () => void;
  onOpenChange?: (open: boolean) => void;
  onChange: (model: string | null) => void;
  inheritLabel?: string;
}) {
  const options = models.map((model) => ({ id: model.id, label: nativeModelLabel(model) }));
  if (value && !options.some((option) => option.id === value)) {
    options.unshift({ id: value, label: value });
  }
  return (
    <Select
      value={value ?? MODEL_SELECT_DEFAULT}
      onValueChange={onPick((next) => onChange(next === MODEL_SELECT_DEFAULT ? null : next))}
      onOpenChange={(open) => {
        if (open) onOpen?.();
        onOpenChange?.(open);
      }}
      disabled={disabled}
    >
      <SelectTrigger className="h-8 w-full min-w-0" aria-label="Model" data-testid={testId}>
        <SelectValue>{value === null ? (inheritLabel ?? "Default") : undefined}</SelectValue>
      </SelectTrigger>
      <SelectContent position="popper" align="start" className="w-(--radix-select-trigger-width)">
        <SelectItem value={MODEL_SELECT_DEFAULT}>Default</SelectItem>
        {options.map((option) => (
          <SelectItem key={option.id} value={option.id}>
            <span className="block min-w-0 truncate" title={option.label}>
              {option.label}
            </span>
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

/** A "Default"-clearing effort meter over the harness's effort ladder. */
function HostEffortMeter({
  value,
  levels,
  testId,
  disabled,
  onOpen,
  onChange,
  inherited,
  resetTestId,
}: {
  value: string | null;
  levels: readonly string[];
  testId: string;
  disabled?: boolean;
  onOpen?: () => void;
  onChange: (effort: string | null) => void;
  inherited?: string | null;
  /** Id of the Reset button this meter replaces. */
  resetTestId?: string;
}) {
  return (
    <div
      data-testid={testId}
      onFocusCapture={() => onOpen?.()}
      ref={(node) => {
        if (node === null || resetTestId === undefined) return;
        node
          .querySelector('button[aria-label="Reset Effort"]')
          ?.setAttribute("data-testid", resetTestId);
      }}
    >
      <LevelMeter
        label="Effort"
        options={levels.map((level) => ({
          value: level,
          label: normalizeEffortLabel(level),
          testId: `${testId}-${level}`,
        }))}
        value={value}
        inherited={inherited}
        onChange={onChange}
        disabled={disabled}
        stretch
      />
    </div>
  );
}

interface ProjectSettingsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** First-class project id, or `null` for a label-only folder (promoted on
   *  save — a row is created under `projectName` so its config can be stored). */
  projectId: string | null;
  projectName: string;
  onArchive?: () => void;
}

export function ProjectSettingsDialog(props: ProjectSettingsDialogProps) {
  // A label-only project can acquire an id while this dialog stays open.
  return <ProjectSettingsForm key={props.projectName} {...props} />;
}

function ProjectSettingsForm({
  open,
  onOpenChange,
  projectId,
  projectName,
  onArchive,
}: ProjectSettingsDialogProps) {
  const queryClient = useQueryClient();
  const capabilities = useHarnessCapabilities();
  // A label-only folder has no row to read; its config starts empty and the
  // save promotes it. Fetch only runs for a first-class project.
  const { data: stored, isLoading, isError } = useProjectConfig(open ? projectId : null);
  // A failed config GET for a first-class project must NOT be treated as "no
  // config" — saving the resulting blank draft would send `{}` and wipe the
  // project's stored defaults. Block Save (and surface the error) until the
  // fetch succeeds. A label-only folder (no id) has nothing to load, so it's
  // never in this state.
  const loadFailed = projectId !== null && isError;
  const updateConfig = useUpdateProjectConfig();
  const hosts = useHosts();
  // Pin the stored default agent into discovery so an already-configured
  // session-scoped agent (archived / paginated out of the scan) still
  // resolves here — matching what the composer's prefill will see.
  const { data: agents } = useAvailableAgents({
    pinnedAgentIds: stored?.agent_id != null ? [stored.agent_id] : [],
  });
  const info = useServerInfo();
  const isCompact = useIsMobileViewport();
  // A label-only folder has no repository settings until Save creates it.
  const isRealProject = projectId !== null;
  // Shared with the Code section (same query key): the code repository's
  // default branch feeds the base-branch hint.
  const { data: collaboration } = useQuery({
    queryKey: ["project-collaboration", projectId],
    queryFn: () => getProjectCollaboration(projectId as string),
    enabled: open && projectId !== null,
    retry: false,
  });
  const codeRepository =
    collaboration?.repositories.find((repository) => repository.role === "code") ?? null;
  const baseBranchHint =
    codeRepository && codeRepository.default_branch !== ""
      ? `Leave blank to use the code repository's default branch (${codeRepository.default_branch}); if unavailable, use Settings › Git's base branch, then the checkout's current HEAD.`
      : "Leave blank to use Settings › Git's base branch, then the checkout's current HEAD.";
  // Sandbox is only a real default when the server can provision managed
  // sandbox hosts — mirror the composer's gate so we don't offer a target that
  // can only fail on create.
  const managedSandboxesEnabled = info !== "loading" && info.managed_sandboxes_enabled;
  const sandboxProvider = info !== "loading" ? info.sandbox_provider : null;

  // Draft fields. Seeded from the stored config + entries each time the dialog
  // opens (or the fetches arrive); local until saved.
  const [hostId, setHostId] = useState<string>(NONE);
  const [orchestrationDraft, setOrchestrationDraft] = useState<
    ProjectOrchestrationDraft | undefined
  >();
  const [blockedByHost, setBlockedByHost] = useState<Record<string, string[]>>({});
  const [runningEntrySetupFor, setRunningEntrySetupFor] = useState<string | null>(null);
  // One row per host: its directory entry plus its `calling_defaults` draft.
  // The Host field above is the default host; the rows are independent of it.
  const [hostRows, setHostRows] = useState<HostRowDraft[]>([]);
  // Which row's detail is shown: a host id or ALL_HOSTS; null below md when
  // the accordion is collapsed. Below md this is the single open accordion
  // row; at >= md it's the highlighted list row.
  const [selectedRowId, setSelectedRowId] = useState<string | null>(ALL_HOSTS);
  // Which row's filesystem browser is expanded (host id), if any.
  const [openRow, setOpenRow] = useState<string | null>(null);
  // The first entry write to fail on Save: its server message renders on that
  // row, the sequence stops, and no config is written.
  const [entriesError, setEntriesError] = useState<{ hostId: string; message: string } | null>(
    null,
  );
  // Non-entry save failures (project promotion / config PATCH) — rendered with
  // the same alert as `updateConfig.error`.
  const [saveError, setSaveError] = useState<string | null>(null);
  const [initializationNotice, setInitializationNotice] = useState<string | null>(null);
  const [blockedTemplateNotice, setBlockedTemplateNotice] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveSucceeded, setSaveSucceeded] = useState(false);
  // Post-bind outcome per host from the last Save, so the row can show a
  // warning under its path.
  const [entryHookOutcomes, setEntryHookOutcomes] = useState<ReadonlyMap<string, PostBindResult>>(
    () => new Map(),
  );
  // The entry writes already persisted (host id → path), seeded from the
  // fetched rows and advanced as each write succeeds. Save derives its PUT /
  // DELETE plan from this baseline, not from the server rows, so a retry
  // after a partial failure (a DELETE that landed, a config PATCH that did
  // not) sends only what is still pending instead of repeating a DELETE that
  // now 404s.
  const [savedEntries, setSavedEntries] = useState<ReadonlyMap<string, string>>(() => new Map());
  // The dialog open (or project) whose drafts have been seeded, so a later
  // entries refetch (another client's folder change) can't overwrite edited drafts.
  const seededKeyRef = useRef<string | null>(null);
  // The parent may still have a label-only row when a second Save starts.
  const promotedProjectIdRef = useRef<string | null>(null);
  // Undefined keeps inheritance live while the account default refreshes.
  const alwaysUseWorktree = useAlwaysUseWorktree();
  const [worktreeOverride, setWorktreeOverride] = useState<boolean | undefined>();
  const useWorktree = worktreeOverride ?? alwaysUseWorktree;
  // Base branch a new worktree forks from; blank stores no default (falls
  // through to the user-global default in Settings › Git). Only meaningful
  // alongside the worktree default, but kept independent so it survives toggling.
  const [baseBranch, setBaseBranch] = useState("");
  // Legacy "All hosts" defaults (`config.agent_id` / `config.model`), shown in
  // the All hosts row's detail.
  const [agentId, setAgentId] = useState<string | null>(null);
  // Default model for new sessions, only meaningful when the default agent is
  // a native harness with a model choice; NONE stores no default (unset key).
  const [model, setModel] = useState<string>(NONE);
  const [activeTab, setActiveTab] = useState("defaults");
  const masterDefaults = useCallingDefaults();
  const [copySelection, setCopySelection] = useState<CopySelection | null>(null);
  const [copyPickerOpen, setCopyPickerOpen] = useState(false);
  const [copyPickerBefore, setCopyPickerBefore] = useState<MultiValue | null>(null);
  const [copyBusy, setCopyBusy] = useState(false);
  const [copyMessage, setCopyMessage] = useState<string | null>(null);
  const [copyResults, setCopyResults] = useState<string[]>([]);
  const [copyFeedbackFor, setCopyFeedbackFor] = useState<string | null>(null);
  const [masterSelection, setMasterSelection] = useState<{
    hostId: string;
    harness: string;
  } | null>(null);
  const tabsId = useId();
  const { catalogs, ensureCatalog, refreshing } = useCallingDefaultCatalogs(open);
  // The single host-row set. A label-only folder has no stored project yet, so
  // there is nothing to fetch until Save promotes it.
  const {
    data: storedEntries,
    isPending: entriesPending,
    isError: entriesErrorState,
  } = useQuery({
    queryKey: ["project-entries", projectId],
    queryFn: () => listProjectEntries(projectId as string),
    enabled: open && projectId !== null,
    retry: false,
    staleTime: 30_000,
  });
  // Same rationale as `loadFailed`: a failed entries GET must not be read as
  // "no entries" — Save would reuse a blank row set and could delete/overwrite
  // rows it never saw.
  const entriesLoadFailed = projectId !== null && entriesErrorState;
  const entriesLoading = projectId !== null && entriesPending;
  const entries = useMemo(() => storedEntries ?? [], [storedEntries]);
  const hostsById = useMemo(
    () => new Map((hosts.data ?? []).map((host) => [host.host_id, host])),
    [hosts.data],
  );
  // Hosts the user owns that no row covers yet — the "Add host" choices.
  // Sandbox hosts are server-provisioned launch targets, never entry hosts
  // (the entries API refuses them).
  const addableHosts = (hosts.data ?? []).filter(
    (host) => !host.sandbox_provider && !hostRows.some((row) => row.hostId === host.host_id),
  );

  useEffect(() => {
    if (open) {
      setActiveTab("defaults");
      setCopySelection(null);
      setMasterSelection(null);
      setCopyResults([]);
      setCopyMessage(null);
      setCopyFeedbackFor(null);
      // Outcomes are dialog-session state; a refetch must not wipe a warning
      // the user still needs to see.
      setEntryHookOutcomes(new Map());
    } else {
      // A close re-arms the one-time seed for the next opening.
      seededKeyRef.current = null;
      promotedProjectIdRef.current = null;
      setSaveSucceeded(false);
    }
  }, [open]);

  useEffect(() => {
    if (!saveSucceeded) return;
    const timeout = window.setTimeout(() => setSaveSucceeded(false), 5000);
    return () => window.clearTimeout(timeout);
  }, [saveSucceeded]);

  // The agent picker and the host Select portal their dropdowns OUTSIDE
  // DialogContent, so their dismiss (pick an option / click the body while
  // open) can bubble up as an outside-interaction and close the whole modal.
  // Track open dropdowns + a grace window and swallow only those dismisses —
  // real backdrop clicks and Escape still close. (Mirrors the scheduled-task
  // dialog, whose guard helper we reuse.) Making the picker's dropdown modal is
  // what lets it scroll inside the Dialog's scroll-lock; this guard is the
  // trade-off that keeps that modal dropdown from closing the settings dialog.
  const dropdownOpenCountRef = useRef(0);
  const dropdownClosedAtRef = useRef(0);
  const [moreOpenFor, setMoreOpenFor] = useState<string | null>(null);
  useEffect(() => {
    if (!open) setMoreOpenFor(null);
  }, [open]);
  const onDropdownOpenChange = (isOpen: boolean) => {
    if (isOpen) {
      dropdownOpenCountRef.current += 1;
    } else {
      dropdownOpenCountRef.current = Math.max(0, dropdownOpenCountRef.current - 1);
      dropdownClosedAtRef.current = Date.now();
    }
  };
  const guardDialogDismiss = (event: {
    target: EventTarget | null;
    preventDefault: () => void;
  }) => {
    if (openRow !== null) {
      event.preventDefault();
      return;
    }
    if (
      shouldGuardDialogDismiss(event.target, {
        selectOpen: dropdownOpenCountRef.current > 0,
        msSinceSelectClose: Date.now() - dropdownClosedAtRef.current,
      })
    ) {
      event.preventDefault();
    }
  };

  useEffect(() => {
    if (!open) return;
    // Don't seed a blank draft from a failed load — Save is blocked anyway, and
    // clobbering the fields would risk sending `{}` if the guard ever regressed.
    if (loadFailed || entriesLoadFailed) return;
    // Wait for the config and the entry rows, or the config-fallback row would
    // be seeded and then immediately replaced by the fetched rows.
    if (isLoading || entriesLoading) return;
    // Seed once per opening (or project): a folder refetch updates
    // entries, and re-seeding then would discard unsaved Session-default edits.
    const seedKey = projectId ?? "__label_only__";
    if (seededKeyRef.current === seedKey) return;
    seededKeyRef.current = seedKey;
    const c: ProjectConfig = stored ?? {};
    setHostId(c.host_id ?? NONE);
    setOrchestrationDraft(seedOrchestrationDraft(c.orchestration));
    setBlockedByHost(normalizeBlockedAgents(c.blocked_agents) ?? {});
    const rows = seedHostRows(entries, c);
    if (
      c.host_id &&
      c.host_id !== NONE &&
      c.host_id !== SANDBOX_HOST_CHOICE &&
      !rows.some((row) => row.hostId === c.host_id)
    ) {
      rows.push({ hostId: c.host_id, path: "", agentId: null, harnesses: {} });
    }
    setHostRows(rows);
    setSelectedRowId(
      rows.find((row) => row.hostId === c.host_id)?.hostId ?? rows[0]?.hostId ?? ALL_HOSTS,
    );
    setSavedEntries(new Map(entries.map((entry) => [entry.host_id, entry.workspace])));
    setWorktreeOverride(c.use_worktree);
    setBaseBranch(c.base_branch ?? "");
    setAgentId(c.agent_id ?? null);
    setModel(c.model ?? NONE);
    setOpenRow(null);
    setEntriesError(null);
    setSaveError(null);
    setInitializationNotice(null);
    setBlockedTemplateNotice(false);
  }, [open, projectId, stored, isLoading, loadFailed, entriesLoadFailed, entriesLoading, entries]);

  // Entry sync derived from the persisted baseline + draft rows: PUTs for
  // rows whose path changed (or that are new), DELETEs for persisted rows the
  // user removed. Comparing against `savedEntries` (not the query's rows) is
  // what lets a retry converge after a partial failure.
  const changedRows = hostRows.filter((row) => {
    const path = row.path.trim();
    return path !== "" && savedEntries.get(row.hostId) !== path;
  });
  const removedHostIds = [...savedEntries.keys()].filter(
    (entryHostId) => !hostRows.some((row) => row.hostId === entryHostId && row.path.trim() !== ""),
  );
  // The default host's row supplies the config's `workspace` mirror. A missing
  // row, a blank path, or the sandbox default host leaves it unset.
  const defaultRow =
    hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE
      ? hostRows.find((row) => row.hostId === hostId)
      : undefined;
  const defaultHostRowPath = defaultRow ? trimOrUndef(defaultRow.path) : undefined;

  const addHostRow = (rowHostId: string) => {
    setEntriesError(null);
    setHostRows((rows) =>
      rows.some((row) => row.hostId === rowHostId)
        ? rows
        : [...rows, { hostId: rowHostId, path: "", agentId: null, harnesses: {} }],
    );
    setSelectedRowId(rowHostId);
  };

  const removeHostRow = (rowHostId: string) => {
    const index = hostRows.findIndex((row) => row.hostId === rowHostId);
    const neighbour = hostRows[index + 1] ?? hostRows[index - 1];
    setEntriesError(null);
    setOpenRow((current) => (current === rowHostId ? null : current));
    setHostRows((rows) => rows.filter((row) => row.hostId !== rowHostId));
    setBlockedByHost((current) => {
      if (!(rowHostId in current)) return current;
      const next = { ...current };
      Reflect.deleteProperty(next, rowHostId);
      return next;
    });
    setSelectedRowId((current) =>
      current === rowHostId ? (neighbour?.hostId ?? ALL_HOSTS) : current,
    );
  };

  // Below md a row tap toggles the single-open accordion; at >= md it only
  // moves the highlight (the detail pane is always visible).
  const selectRow = (rowId: string) => {
    setSelectedRowId((current) => (isCompact && current === rowId ? null : rowId));
  };

  const setDirectoryPath = (rowHostId: string, path: string) => {
    setEntriesError(null);
    setHostRows((rows) => rows.map((row) => (row.hostId === rowHostId ? { ...row, path } : row)));
  };

  const setRowAgent = (rowHostId: string, nextAgentId: string | null) => {
    setHostRows((rows) =>
      rows.map((row) => (row.hostId === rowHostId ? { ...row, agentId: nextAgentId } : row)),
    );
  };

  const addBlockedAgent = (hostKey: string, targetAgentId: string) => {
    setBlockedByHost((current) => {
      const existing = current[hostKey] ?? [];
      if (existing.includes(targetAgentId)) return current;
      return { ...current, [hostKey]: [...existing, targetAgentId] };
    });
  };

  const removeBlockedAgent = (hostKey: string, targetAgentId: string) => {
    setBlockedByHost((current) => {
      const existing = current[hostKey];
      if (!existing) return current;
      const remaining = existing.filter((id) => id !== targetAgentId);
      if (remaining.length > 0) return { ...current, [hostKey]: remaining };
      const next = { ...current };
      Reflect.deleteProperty(next, hostKey);
      return next;
    });
  };

  const runEntrySetupAgain = async (rowHostId: string, workspace: string) => {
    if (!projectId || runningEntrySetupFor !== null) return;
    setRunningEntrySetupFor(rowHostId);
    setEntriesError(null);
    try {
      const written = await putProjectEntry(projectId, rowHostId, workspace);
      const postBind = written.post_bind;
      setEntryHookOutcomes((current) => {
        const next = new Map(current);
        if (postBind) next.set(rowHostId, postBind);
        else next.delete(rowHostId);
        return next;
      });
      void queryClient.invalidateQueries({ queryKey: ["project-collaboration", projectId] });
    } catch (error) {
      setEntriesError({ hostId: rowHostId, message: errorMessage(error) });
    } finally {
      setRunningEntrySetupFor(null);
    }
  };

  const setHarnessField = (
    rowHostId: string,
    harness: string,
    field: "model" | "effort" | "speed" | "permission",
    value: string | null,
  ) => {
    setHostRows((rows) =>
      rows.map((row) => {
        if (row.hostId !== rowHostId) return row;
        const current = row.harnesses[harness] ?? { model: null, effort: null };
        const next = { ...current, [field]: value };
        if (
          field === "model" &&
          sessionModeHandler(harness, "speed", capabilities) === "codex-service-tier"
        ) {
          const models = catalogFor(catalogs, rowHostId, harness)?.models ?? [];
          if (next.speed) {
            const effectiveModel = value ?? inheritedFor(row, harness, "model").value;
            next.speed = reconcileSpeed(next.speed, models, effectiveModel);
          }
        }
        return {
          ...row,
          harnesses: { ...row.harnesses, [harness]: next },
        };
      }),
    );
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    // Guard against submitting a blank draft seeded from a failed load, which
    // the server would read as "clear the stored defaults".
    if (loadFailed || entriesLoadFailed || saving) return;
    // Preserve config keys owned by other dialogs, then replace only the fields
    // this form edits.
    const idBeforeSave = projectId ?? promotedProjectIdRef.current;
    const latest =
      projectId === null && idBeforeSave !== null
        ? queryClient.getQueryData<ProjectConfig>(["project-config", idBeforeSave])
        : stored;
    const config: ProjectConfig = { ...(latest ?? {}) };
    const normalizedOrchestration = normalizeOrchestrationDraft(orchestrationDraft);
    if (normalizedOrchestration) config.orchestration = normalizedOrchestration;
    else delete config.orchestration;
    const normalizedBlocked = normalizeBlockedAgents(blockedByHost);
    if (normalizedBlocked) config.blocked_agents = normalizedBlocked;
    else delete config.blocked_agents;
    if (hostId !== NONE) config.host_id = hostId;
    else delete config.host_id;
    // The single-host mirror follows the same draft that the entry writes use.
    if (defaultHostRowPath) config.workspace = defaultHostRowPath;
    else delete config.workspace;
    if (agentId) config.agent_id = agentId;
    else delete config.agent_id;
    if (worktreeOverride !== undefined) config.use_worktree = worktreeOverride;
    else delete config.use_worktree;
    // A base branch only forks a worktree, so it's only meaningful when the
    // worktree default is on — drop it otherwise so it can't linger as a stale,
    // invisible default after the toggle is turned off.
    const base = useWorktree ? trimOrUndef(baseBranch) : undefined;
    if (base) config.base_branch = base;
    else delete config.base_branch;
    // A model default is only meaningful for an agent whose harness takes a
    // model override — drop it otherwise so a stale alias can't linger after
    // the default agent changes to one without a model choice. While the
    // stored default agent hasn't resolved from discovery yet, its capability
    // is unknowable — keep the stored model (already in the spread) so an
    // unrelated save during that window can't silently delete a valid default.
    const agentUnresolved = agentId != null && selectedAgent === null;
    if (supportsModelDefault && model !== NONE) config.model = model;
    else if (!agentUnresolved) delete config.model;
    // Per-host sets are rebuilt from the drafts: only the default agent's own
    // harness row is written so inert other-harness rows drop on save.
    const callingDefaults = buildCallingDefaults(
      hostRows,
      agents !== undefined ? agentList : undefined,
      agentId,
    );
    if (callingDefaults) config.calling_defaults = callingDefaults;
    else delete config.calling_defaults;

    setEntriesError(null);
    setSaveError(null);
    setInitializationNotice(null);
    setBlockedTemplateNotice(false);
    setSaveSucceeded(false);
    setSaving(true);
    let id = idBeforeSave;
    // Whether any entry PUT / DELETE committed this run: the finally block
    // refreshes host-roots + collaboration even when a later write fails.
    let entryWriteCommitted = false;
    // Preserve the row already selected for an entry or setup notice.
    let entryNoticeSeen = false;
    try {
      if (id === null) {
        // A label-only folder is promoted first; the entry writes below use the
        // returned id.
        try {
          id = (await createProject(projectName)).id;
          promotedProjectIdRef.current = id;
          seededKeyRef.current = id;
        } catch (error) {
          setSaveError(errorMessage(error));
          return;
        }
      }
      // PUT changed rows, DELETE removed rows, sequentially: the first failure
      // stops the sequence, its server message lands on that row, the dialog
      // stays open and no config is written. Sequential by design — the next
      // write must not start after a failure. Each success advances the
      // baseline so a retry only sends what is still pending.
      for (const row of changedRows) {
        const path = row.path.trim();
        let written: ProjectHostEntry & { post_bind?: PostBindResult };
        try {
          const entryArgs: Parameters<typeof putProjectEntry> =
            !savedEntries.has(row.hostId) && (row.agentId || agentId !== (latest?.agent_id ?? null))
              ? [id, row.hostId, path, { agent_id: row.agentId, project_agent_id: agentId }]
              : [id, row.hostId, path];
          // eslint-disable-next-line no-await-in-loop
          written = await putProjectEntry(...entryArgs);
        } catch (error) {
          // Select the row so its detail (where the message renders) is on
          // screen; the user may have been editing another host.
          setSelectedRowId(row.hostId);
          setActiveTab("defaults");
          setEntriesError({ hostId: row.hostId, message: errorMessage(error) });
          return;
        }
        entryWriteCommitted = true;
        if (
          written.host_agent_id &&
          !savedEntries.has(row.hostId) &&
          !latest?.calling_defaults?.[row.hostId]?.agent_id &&
          !row.agentId &&
          !agentId
        ) {
          const draftBlocked = projectBlockedAgents(config, row.hostId);
          if (draftBlocked.has(written.host_agent_id)) {
            setBlockedTemplateNotice(true);
            setSelectedRowId(row.hostId);
            entryNoticeSeen = true;
          } else {
            config.calling_defaults ??= {};
            config.calling_defaults[row.hostId] = {
              ...config.calling_defaults[row.hostId],
              agent_id: written.host_agent_id,
            };
            setRowAgent(row.hostId, written.host_agent_id);
          }
        }
        if (written.initialization_notice) {
          setInitializationNotice(written.initialization_notice);
          setSelectedRowId(row.hostId);
          entryNoticeSeen = true;
        }
        setSavedEntries((current) => new Map(current).set(row.hostId, path));
        const postBind = written.post_bind;
        if (postBind && WARNING_HOOK_STATUSES.has(postBind.status)) {
          if (!entryNoticeSeen) setSelectedRowId(row.hostId);
          entryNoticeSeen = true;
          setActiveTab("defaults");
        }
        setEntryHookOutcomes((current) => {
          const next = new Map(current);
          if (postBind) next.set(row.hostId, postBind);
          else next.delete(row.hostId);
          return next;
        });
      }
      for (const removedHostId of removedHostIds) {
        try {
          // eslint-disable-next-line no-await-in-loop
          await deleteProjectEntry(id, removedHostId);
        } catch (error) {
          // Already gone (a committed earlier attempt, or another tab):
          // the goal state holds, so the save continues.
          if (!(error instanceof ApiError && error.status === 404)) {
            setEntriesError({ hostId: removedHostId, message: errorMessage(error) });
            setActiveTab("defaults");
            return;
          }
        }
        entryWriteCommitted = true;
        setSavedEntries((current) => {
          const next = new Map(current);
          next.delete(removedHostId);
          return next;
        });
      }
      try {
        await updateConfig.mutateAsync({ id, name: projectName, config });
      } catch {
        // updateConfig.isError renders the server message below.
        return;
      }
      void queryClient.invalidateQueries({ queryKey: ["project-entries", id] });
      setSaveSucceeded(true);
    } finally {
      if (entryWriteCommitted && id !== null) {
        // Partial progress included: the folder readers (Code tab / host
        // roots) must see rows this Save already wrote.
        void queryClient.invalidateQueries({ queryKey: ["project-host-roots", id] });
        void queryClient.invalidateQueries({ queryKey: ["project-collaboration", id] });
      }
      setSaving(false);
    }
  };

  // Offer only online hosts (an offline host can only fail on create), plus the
  // sandbox when the server supports it. If the project's stored host is no
  // longer online, keep it as a labeled fallback item so opening + saving the
  // dialog doesn't silently drop the saved default.
  const onlineHosts = (hosts.data ?? []).filter((h) => h.status === "online");
  const storedHostMissing =
    hostId !== NONE &&
    hostId !== SANDBOX_HOST_CHOICE &&
    !onlineHosts.some((h) => h.host_id === hostId);
  // The filesystem browser needs a concrete, online host to list against — so
  // it's only offered when a real host is the default (not sandbox / no-default
  // / an offline stored host). Otherwise the field is a plain path input.
  const browsableHostId =
    hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE && !storedHostMissing ? hostId : null;

  // Selecting the default host also opens its entry/defaults row.
  const onHostChange = (nextHostId: string) => {
    if (nextHostId !== hostId) setOpenRow(null);
    setHostId(nextHostId);
    if (nextHostId !== NONE && nextHostId !== SANDBOX_HOST_CHOICE) addHostRow(nextHostId);
  };

  // Agent picker groups, mirroring the composer's split (native harness CLIs vs
  // SDK / bundle agents). The picker takes both lists and a selection.
  // Same resolver as the composer's picker (selectableSessionAgents): the two
  // surfaces must offer the SAME set, or a project could pin a default the
  // composer refuses to show — and then silently substitutes another for.
  const agentList = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);
  const harnessEntries = useMemo(() => agentList.filter(isNativeCodingAgent), [agentList]);
  const agentEntries = useMemo(() => agentList.filter((a) => !isNativeCodingAgent(a)), [agentList]);
  const selectedAgent = agentList.find((a) => a.id === agentId) ?? null;
  const agentLabel = selectedAgent ? selectedAgent.display_name : "No default";
  // Model default is offered for harnesses whose create call carries a model
  // override — the declared modelPicker capability, plus Codex, whose picker
  // is host-resolved rather than capability-flagged (mirrors the composer's
  // model_override gate in NewChatDialog).
  const selectedNativeSpec = nativeCodingAgentForAvailableAgent(selectedAgent);
  const harnessTakesModel =
    nativeAgentHasCapability(selectedAgent, "modelPicker") ||
    selectedNativeSpec?.harness === "codex-native";
  // Mirror the server's create-time offered check: it reads each placement
  // host's cached catalog, skips errored / empty rows, and matches `id` or `model`.
  const offerRows = useMemo(
    () =>
      catalogs.filter(
        (row) =>
          row.harness === selectedNativeSpec?.harness &&
          row.error === null &&
          row.models.length > 0,
      ),
    [catalogs, selectedNativeSpec],
  );
  const modelOptions = useMemo(() => {
    const [first, ...rest] = offerRows;
    if (!first) return [];
    return first.models
      .filter((option) => rest.every((row) => catalogAccepts(row, option.id)))
      .map((option) => ({ id: option.id, label: nativeModelLabel(option) }));
  }, [offerRows]);
  // Keep a stored model the offer doesn't list as a labeled fallback item, so
  // opening + saving the dialog doesn't silently drop the default.
  const storedModelMissing = model !== NONE && !modelOptions.some((m) => m.id === model);
  // Flag only what the server would refuse; with no qualifying row it checks nothing.
  const storedModelNotOffered =
    storedModelMissing &&
    offerRows.length > 0 &&
    !offerRows.every((row) => catalogAccepts(row, model));
  // With no options and nothing stored, the select could only render "No
  // default" — an action it can't perform. Disable it and say why.
  const modelPickerEmpty = modelOptions.length === 0 && model === NONE;
  const modelHint = refreshing
    ? "Refreshing models…"
    : storedModelNotOffered
      ? "Not offered by every host — pick another model or set it per host below"
      : modelPickerEmpty
        ? offerRows.length === 0
          ? "No model catalog available — connect a host to choose from its models"
          : "No model is offered by every host — set the model per host below"
        : "Default model for new sessions with this agent";
  // Offer the control only for a model-taking harness; when it can only render
  // "No default" it stays visible but disabled with an explanatory hint.
  const supportsModelDefault = harnessTakesModel;
  // The host the agent picker's readiness badges check against (its config
  // hints show whether a harness is set up there). Null when no concrete host.
  const warningHost = onlineHosts.find((h) => h.host_id === browsableHostId) ?? null;
  const draftConfig: ProjectConfig = {
    ...(stored ?? {}),
    calling_defaults: buildCallingDefaults(
      hostRows,
      agents !== undefined ? agentList : undefined,
      agentId,
    ),
    blocked_agents: normalizeBlockedAgents(blockedByHost),
    orchestration: normalizeOrchestrationDraft(orchestrationDraft),
    agent_id: agentId ?? undefined,
    model: model === NONE ? undefined : model,
  };
  const sourceSaved =
    !isLoading &&
    !entriesLoading &&
    !loadFailed &&
    !entriesLoadFailed &&
    changedRows.length === 0 &&
    removedHostIds.length === 0 &&
    hostId === (stored?.host_id ?? NONE) &&
    agentId === (stored?.agent_id ?? null) &&
    model === (stored?.model ?? NONE) &&
    worktreeOverride === stored?.use_worktree &&
    baseBranch === (stored?.base_branch ?? "") &&
    sameDefaults(
      normalizeOrchestrationDraft(orchestrationDraft) ?? {},
      seedOrchestrationDraft(stored?.orchestration) ?? {},
    ) &&
    sameDefaults(
      normalizeBlockedAgents(blockedByHost) ?? {},
      normalizeBlockedAgents(stored?.blocked_agents) ?? {},
    ) &&
    sameDefaults(
      buildCallingDefaults(hostRows, agents !== undefined ? agentList : undefined, agentId) ?? {},
      buildCallingDefaults(
        seedHostRows([], stored ?? {}),
        agents !== undefined ? agentList : undefined,
        stored?.agent_id ?? null,
      ) ?? {},
    );

  const inheritedFor = (row: HostRowDraft, harness: string, field: CallingDefaultField) => {
    const effectiveAgentId = row.agentId ?? agentId;
    const agent = agentList.find((candidate) => candidate.id === effectiveAgentId);
    return resolveProjectInheritedField(
      draftConfig,
      masterDefaults,
      row.hostId,
      harness,
      field,
      agent && selectedHarnessFor(agent) === harness ? effectiveAgentId : null,
      capabilities,
    );
  };

  const inheritedFieldLabel = (row: HostRowDraft, harness: string, field: CallingDefaultField) => {
    const inherited = inheritedFor(row, harness, field).value ?? null;
    const normalizedPermission = normalizeAgyPermissionTier(inherited);
    const value =
      field === "permission" && sessionModeHandler(harness, field, capabilities) === "agy-tier"
        ? (normalizedPermission ?? null)
        : inherited;
    if (value === null) return "Default";
    if (field === "model") return catalogModelLabel(catalogs, row.hostId, harness, value) ?? value;
    if (field === "effort") return normalizeEffortLabel(value);
    const models = catalogFor(catalogs, row.hostId, harness)?.models ?? [];
    const effectiveModel =
      row.harnesses[harness]?.model ?? inheritedFor(row, harness, "model").value;
    return (
      sessionDefaultModeOptions(
        harness,
        field,
        models,
        effectiveModel,
        "default",
        capabilities,
      ).find((option) => option.value === value)?.label ?? value
    );
  };

  const planCopyTarget = (
    selection: CopySelection,
    target: Project,
    targetEntries: ProjectHostEntry[] | null,
  ) => {
    const { hostId: sourceHost, harness, source } = selection;
    const fields: Partial<Record<CallingDefaultField, string | null>> = {};
    const skipped: string[] = [];
    if (targetEntries === null) {
      return { fields, skipped, copyAgent: false, blocked: "entry folders unavailable" };
    }
    const hasEntry =
      targetEntries.some((entry) => entry.host_id === sourceHost && entry.workspace) ||
      (target.config?.host_id === sourceHost && !!target.config.workspace);
    if (!hasEntry) {
      return { fields, skipped, copyAgent: false, blocked: "no entry folder on this host" };
    }
    const targetHost = hostsById.get(sourceHost);
    if (!harnessReadinessOnHost(harness, targetHost).selectable) {
      return {
        fields,
        skipped,
        copyAgent: false,
        blocked: "matching harness is unavailable on this host",
      };
    }
    if (!target.config_revision) {
      return { fields, skipped, copyAgent: false, blocked: "this server has no project revision" };
    }
    const sourceSet = source.config?.calling_defaults?.[sourceHost]?.harnesses?.[harness] ?? {};
    const targetSet = target.config?.calling_defaults?.[sourceHost]?.harnesses?.[harness] ?? {};
    const catalog = catalogFor(catalogs, sourceHost, harness);
    const options = catalog?.models ?? [];
    const sourceAgent =
      source.config?.calling_defaults?.[sourceHost]?.agent_id ?? source.config?.agent_id ?? null;
    if (sourceAgent && projectBlockedAgents(target.config, sourceHost).has(sourceAgent)) {
      const blockedReason = { label: "default agent is blocked on this host" }.label;
      return {
        fields,
        skipped,
        copyAgent: false,
        blocked: blockedReason,
      };
    }
    const copyAgent = sourceAgent !== null;
    if (copyAgent && sourceAgent) {
      const selected = agentList.find((agent) => agent.id === sourceAgent);
      if (
        !selected ||
        selectedHarnessFor(selected) !== harness ||
        !agentUsableOnHost(selected, targetHost)
      ) {
        const unavailableReason = { label: "Agent unavailable" }.label;
        return {
          fields: {},
          skipped: [unavailableReason],
          copyAgent: false,
          blocked: unavailableReason,
        };
      }
    }
    const targetAgent = copyAgent
      ? (sourceAgent ?? target.config?.agent_id ?? null)
      : (target.config?.calling_defaults?.[sourceHost]?.agent_id ??
        target.config?.agent_id ??
        null);
    const inheritedModel = resolveProjectInheritedField(
      target.config ?? {},
      masterDefaults,
      sourceHost,
      harness,
      "model",
      targetAgent,
      capabilities,
    ).value;
    let targetModel = targetSet.model ?? inheritedModel;
    for (const field of CALLING_FIELDS) {
      if (!selection.fields[field]) continue;
      const value = sourceSet[field] ?? null;
      if (value === null) {
        fields[field] = null;
        if (field === "model") targetModel = inheritedModel;
        continue;
      }
      const supported =
        field === "model"
          ? !!catalog && catalog.error === null && catalogAccepts(catalog, value)
          : field === "effort"
            ? (effortLevelsFor(harness, options, targetModel ?? null)?.length ?? 0) > 0 &&
              effortLevelsFor(harness, options, targetModel ?? null)?.includes(value) === true
            : sessionDefaultModeOptions(
                harness,
                field,
                options,
                targetModel ?? null,
                "default",
                capabilities,
              ).length > 0 &&
              sessionDefaultModeOptions(
                harness,
                field,
                options,
                targetModel ?? null,
                "default",
                capabilities,
              ).some((option) => option.value === value);
      if (!supported) {
        skipped.push(`${field} unavailable`);
        continue;
      }
      fields[field] = value;
      if (field === "model") targetModel = value;
    }
    return { fields, skipped, copyAgent, blocked: null };
  };

  const copyPickerItems = (selection: CopySelection): PickerItem[] =>
    selection.targets.map((target) => {
      const plan = planCopyTarget(selection, target, selection.targetEntries[target.id]);
      const fields = [...Object.keys(plan.fields), ...(plan.copyAgent ? ["Agent"] : [])];
      return {
        id: target.id,
        label: target.name,
        unavailableReason: plan.blocked ? (selection.entryErrors[target.id] ?? plan.blocked) : null,
        description: `Apply: ${fields.join(", ") || "none"}${plan.skipped.length ? ` · Skip: ${plan.skipped.join(", ")}` : ""}`,
      };
    });

  const resetHarnessRow = (rowHostId: string, harness: string) => {
    setHostRows((rows) =>
      rows.map((row) => {
        if (row.hostId !== rowHostId) return row;
        const next = { ...row.harnesses };
        Reflect.deleteProperty(next, harness);
        return { ...row, harnesses: next };
      }),
    );
  };

  const openCopy = async (row: HostRowDraft, harness: string) => {
    setCopyFeedbackFor(pairKey(row.hostId, harness));
    if (projectId === null || !sourceSaved) {
      setCopyMessage("Save this project's changes before applying its saved defaults.");
      return;
    }
    setCopyMessage(null);
    setCopyResults([]);
    setCopyBusy(true);
    try {
      const [source, projects] = await Promise.all([getProject(projectId), listProjects()]);
      if (
        !source.config_revision ||
        !sameDefaults(
          buildCallingDefaults(
            seedHostRows([], source.config ?? {}),
            agents !== undefined ? agentList : undefined,
            source.config?.agent_id ?? null,
          )?.[row.hostId] ?? {},
          buildCallingDefaults([row], agents !== undefined ? agentList : undefined, agentId)?.[
            row.hostId
          ] ?? {},
        )
      ) {
        setCopyMessage("The source project changed. Reopen its settings before applying defaults.");
        return;
      }
      const targets = projects.filter((project) => project.id !== source.id);
      const entryReads = await Promise.allSettled(
        targets.map((target) => listProjectEntries(target.id)),
      );
      const targetEntries: Record<string, ProjectHostEntry[] | null> = {};
      const entryErrors: Record<string, string> = {};
      targets.forEach((target, index) => {
        const result = entryReads[index];
        targetEntries[target.id] = result.status === "fulfilled" ? result.value : null;
        if (result.status === "rejected") entryErrors[target.id] = errorMessage(result.reason);
      });
      setCopySelection({
        hostId: row.hostId,
        harness,
        source,
        targets,
        selection: { mode: "except", ids: [] },
        fields: { model: true, effort: true, speed: true, permission: true },
        targetEntries,
        entryErrors,
      });
      setMasterSelection(null);
    } catch (error) {
      setCopyMessage(errorMessage(error));
    } finally {
      setCopyBusy(false);
    }
  };

  const applyCopy = async () => {
    if (!copySelection || copyBusy) return;
    if (!sourceSaved) {
      setCopyResults(["Save this project before applying its defaults."]);
      return;
    }
    setCopyBusy(true);
    const results: string[] = [];
    const { hostId: sourceHost, harness, source } = copySelection;
    try {
      const currentSource = await getProject(source.id);
      if (currentSource.config_revision !== source.config_revision) {
        setCopyResults(["Source project changed. Reopen its settings before applying defaults."]);
        setCopyBusy(false);
        return;
      }
    } catch (error) {
      setCopyResults([`Source project: failed — ${errorMessage(error)}`]);
      setCopyBusy(false);
      return;
    }
    const sourceAgent =
      source.config?.calling_defaults?.[sourceHost]?.agent_id ?? source.config?.agent_id ?? null;
    const selectedIds = new Set(
      resolveMulti(copySelection.selection, copyPickerItems(copySelection)),
    );
    for (const target of copySelection.targets.filter((item) => selectedIds.has(item.id))) {
      try {
        // Read each target immediately before writing; the server checks this
        // revision again inside the transaction.
        // eslint-disable-next-line no-await-in-loop
        const [fresh, targetEntries] = await Promise.all([
          getProject(target.id),
          listProjectEntries(target.id),
        ]);
        if (fresh.config_revision !== target.config_revision) {
          results.push(`${target.name}: failed — settings changed since preview.`);
          continue;
        }
        const { fields, skipped, copyAgent, blocked } = planCopyTarget(
          copySelection,
          fresh,
          targetEntries,
        );
        if (blocked) {
          results.push(`${target.name}: skipped — ${blocked}.`);
          continue;
        }
        if (Object.keys(fields).length === 0 && !copyAgent) {
          results.push(`${target.name}: skipped — ${skipped.join(", ") || "no fields selected"}.`);
          continue;
        }
        // eslint-disable-next-line no-await-in-loop
        const updated = await patchProjectCallingDefaults(target.id, {
          expected_revision: fresh.config_revision as string,
          host_id: sourceHost,
          harness,
          fields,
          copy_agent: copyAgent,
          ...(copyAgent ? { agent_id: sourceAgent } : {}),
        });
        queryClient.setQueryData(["project-config", target.id], updated.config ?? {});
        results.push(
          `${target.name}: applied ${[...Object.keys(fields), ...(copyAgent ? ["Agent"] : [])].join(", ")}${skipped.length ? `; skipped ${skipped.join(", ")}` : ""}.`,
        );
      } catch (error) {
        results.push(`${target.name}: failed — ${errorMessage(error)}`);
      }
    }
    setCopyResults(results.length ? results : ["No projects selected."]);
    setCopyBusy(false);
  };

  const applyMaster = async (row: HostRowDraft, harness: string) => {
    if (!projectId) return;
    if (!sourceSaved) {
      setCopyMessage("Save this project before updating master defaults.");
      return;
    }
    setCopyBusy(true);
    try {
      const source = await getProject(projectId);
      if (
        !source.config_revision ||
        !sameDefaults(
          buildCallingDefaults(
            seedHostRows([], source.config ?? {}),
            agents !== undefined ? agentList : undefined,
            source.config?.agent_id ?? null,
          )?.[row.hostId] ?? {},
          buildCallingDefaults([row], agents !== undefined ? agentList : undefined, agentId)?.[
            row.hostId
          ] ?? {},
        ) ||
        source.config?.agent_id !== stored?.agent_id ||
        source.config?.model !== stored?.model
      ) {
        setCopyMessage(
          "The source project changed. Reopen its settings before updating master defaults.",
        );
        return;
      }
      for (const field of CALLING_FIELDS) {
        const value = row.harnesses[harness]?.[field] ?? inheritedFor(row, harness, field).value;
        setCallingDefaultField(row.hostId, harness, field, value ?? null);
      }
      setMasterSelection(null);
      setCopyMessage("Host defaults saved. Projects with their own changes keep them.");
    } catch (error) {
      setCopyMessage(errorMessage(error));
    } finally {
      setCopyBusy(false);
    }
  };

  const allHostsSummaryText = [
    selectedAgent?.display_name ?? agentId,
    model !== NONE ? (modelOptions.find((o) => o.id === model)?.label ?? model) : undefined,
  ]
    .filter(Boolean)
    .join(" · ");

  const renderDirectoryField = (row: HostRowDraft) => {
    const rowHost = hostsById.get(row.hostId);
    const browsable = rowHost?.status === "online";
    const rowOpen = openRow === row.hostId;
    const disabled = isLoading || saving;
    return (
      <div className="flex min-w-0 flex-col gap-1.5">
        {browsable ? (
          // A compact trigger showing the row's current path; clicking opens
          // the shared workspace browser dialog. Navigation there is
          // provisional until the user confirms a folder, which becomes this
          // row's path.
          <>
            <button
              type="button"
              onClick={() => setOpenRow(row.hostId)}
              aria-expanded={rowOpen}
              disabled={disabled}
              data-testid={`project-settings-entry-browse-${row.hostId}`}
              aria-label={`Project directory on ${rowHost?.name ?? row.hostId}`}
              className="flex h-8 w-full items-center justify-between gap-2 rounded-md border border-input bg-transparent px-3 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
            >
              <span
                className={
                  row.path ? "min-w-0 truncate font-mono" : "truncate text-muted-foreground"
                }
                title={row.path || undefined}
              >
                {row.path || "Browse…"}
              </span>
              <ChevronDownIcon
                className={`size-4 shrink-0 opacity-50 transition-transform ${
                  rowOpen ? "rotate-180" : ""
                }`}
              />
            </button>
            <WorkspacePickerDialog
              open={rowOpen}
              onOpenChange={(next) => setOpenRow(next ? row.hostId : null)}
              hostId={row.hostId}
              initialPath={row.path}
              onConfirm={(path) => setDirectoryPath(row.hostId, path)}
            />
          </>
        ) : (
          <input
            data-testid={`project-settings-entry-path-${row.hostId}`}
            aria-label={`Project directory on ${rowHost?.name ?? row.hostId}`}
            className="w-full rounded-md border bg-transparent px-3 py-2 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
            placeholder="/path/to/repo"
            value={row.path}
            title={row.path || undefined}
            onChange={(e) => setDirectoryPath(row.hostId, e.target.value)}
            disabled={disabled}
          />
        )}
      </div>
    );
  };

  const renderEntryOutcome = (row: HostRowDraft) => {
    const rowOutcome = entryHookOutcomes.get(row.hostId);
    const rowOutcomeWarning = rowOutcome ? WARNING_HOOK_STATUSES.has(rowOutcome.status) : false;
    const savedPath = savedEntries.get(row.hostId);
    const canRerun =
      rowOutcomeWarning &&
      projectId !== null &&
      savedPath !== undefined &&
      savedPath === row.path.trim() &&
      hostsById.get(row.hostId)?.status === "online";
    const rowError = entriesError?.hostId === row.hostId ? entriesError : null;
    if (!rowOutcomeWarning && !rowError && !canRerun) return null;
    return (
      <>
        {rowOutcomeWarning && rowOutcome && (
          <div
            className="text-destructive text-ui"
            role="status"
            data-testid={`project-settings-entry-post-bind-${row.hostId}`}
          >
            Directory saved; host setup command {hookStatusLabel(rowOutcome.status)}
            {rowOutcome.error ? `: ${rowOutcome.error}` : ""}
            {typeof rowOutcome.exit_code === "number" ? ` (exit code ${rowOutcome.exit_code})` : ""}
            {rowOutcome.output ? (
              <pre className="mt-1 whitespace-pre-wrap">{rowOutcome.output}</pre>
            ) : null}
          </div>
        )}
        {canRerun && savedPath && rowOutcome && (
          <div
            className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground"
            data-testid={`project-settings-entry-setup-${row.hostId}`}
          >
            <span>Host setup command: {hookStatusLabel(rowOutcome.status)}</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7"
              disabled={saving || runningEntrySetupFor !== null}
              onClick={() => void runEntrySetupAgain(row.hostId, savedPath)}
              data-testid={`project-settings-entry-rerun-${row.hostId}`}
            >
              Run again
            </Button>
          </div>
        )}
        {rowError && (
          <p
            className="text-destructive text-ui"
            role="alert"
            data-testid={`project-settings-entry-error-${row.hostId}`}
          >
            {rowError.message}
          </p>
        )}
      </>
    );
  };

  const renderAgentSelect = (row: HostRowDraft) => {
    const rowHost = hostsById.get(row.hostId);
    const blockedForRow = projectBlockedAgents(draftConfig, row.hostId);
    const candidates = agentList.filter(
      (agent) =>
        !blockedForRow.has(agent.id) &&
        (agentUsableOnHost(agent, rowHost) || agent.id === row.agentId),
    );
    const sdkAgents = candidates.filter(isSdkAgent);
    const otherAgents = candidates.filter((agent) => !isSdkAgent(agent));
    const storedMissing =
      row.agentId !== null &&
      !blockedForRow.has(row.agentId) &&
      !agentList.some((a) => a.id === row.agentId);
    const renderItem = (agent: AvailableAgent) => (
      <SelectItem key={agent.id} value={agent.id}>
        <span className="block min-w-0 truncate" title={agent.display_name}>
          <AgentNameTag
            agentId={agent.id}
            name={agent.display_name}
            harness={agent.harness}
            kindTag={nonNativeAgentKind(agent.harness)}
          />
        </span>
      </SelectItem>
    );
    return (
      <Select
        value={row.agentId ?? NONE}
        onValueChange={onPick((value) => setRowAgent(row.hostId, value === NONE ? null : value))}
        onOpenChange={onDropdownOpenChange}
        disabled={isLoading || saving}
      >
        <SelectTrigger
          className="w-full min-w-0"
          data-testid={`project-settings-host-agent-${row.hostId}`}
        >
          <SelectValue placeholder="Use project agent" />
        </SelectTrigger>
        <SelectContent position="popper" align="start" className="w-(--radix-select-trigger-width)">
          <SelectItem value={NONE}>
            <span className="block min-w-0 truncate" title={selectedAgent?.display_name}>
              {agentId
                ? `Use project agent · ${selectedAgent?.display_name ?? agentId}`
                : "No project agent set"}
            </span>
          </SelectItem>
          {sdkAgents.length > 0 && (
            <SelectGroup>
              <SelectLabel>SDK</SelectLabel>
              {sdkAgents.map(renderItem)}
            </SelectGroup>
          )}
          {otherAgents.length > 0 && (
            <SelectGroup>
              <SelectLabel>Agents</SelectLabel>
              {otherAgents.map(renderItem)}
            </SelectGroup>
          )}
          {storedMissing && row.agentId !== null && (
            <SelectItem value={row.agentId}>{row.agentId}</SelectItem>
          )}
        </SelectContent>
      </Select>
    );
  };

  const renderHarnessSetFields = (row: HostRowDraft, harness: string) => {
    const set = row.harnesses[harness] ?? { model: null, effort: null };
    const models = catalogFor(catalogs, row.hostId, harness)?.models ?? [];
    const effectiveModel = set.model ?? inheritedFor(row, harness, "model").value;
    const levels = effortLevelsForSet(harness, models, { ...set, model: effectiveModel });
    const resetFieldButton = (field: "model" | "speed" | "permission") => (
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        className="h-8 w-8 shrink-0 text-muted-foreground hover:text-foreground"
        onClick={() => setHarnessField(row.hostId, harness, field, null)}
        disabled={isLoading || saving || !set[field]}
        data-testid={`project-settings-host-reset-${field}-${row.hostId}`}
        aria-label={
          field === "model" ? "Reset model" : field === "speed" ? "Reset speed" : "Reset permission"
        }
        title={
          field === "model" ? "Reset model" : field === "speed" ? "Reset speed" : "Reset permission"
        }
      >
        <RotateCcwIcon className="size-3.5" aria-hidden="true" />
      </Button>
    );
    return (
      <>
        <Field label="Model" hint="Default model for new sessions on this host">
          <div className="flex min-w-0 gap-1">
            <HostModelSelect
              value={set.model}
              models={models}
              inheritLabel={inheritedFieldLabel(row, harness, "model")}
              testId={`project-settings-host-model-${row.hostId}`}
              disabled={isLoading || saving}
              onOpen={() => ensureCatalog(row.hostId, harness)}
              onOpenChange={onDropdownOpenChange}
              onChange={(next) => setHarnessField(row.hostId, harness, "model", next)}
            />
            {resetFieldButton("model")}
          </div>
        </Field>
        <Field label="Effort" hint="Default thinking effort for new sessions on this host">
          <div className="flex min-w-0 gap-1">
            <HostEffortMeter
              value={set.effort}
              levels={levels}
              inherited={inheritedEffortForSet(
                inheritedFor(row, harness, "effort").value,
                models,
                effectiveModel,
              )}
              testId={`project-settings-host-effort-${row.hostId}`}
              resetTestId={`project-settings-host-reset-effort-${row.hostId}`}
              disabled={isLoading || saving}
              onOpen={() => ensureCatalog(row.hostId, harness)}
              onChange={(next) => setHarnessField(row.hostId, harness, "effort", next)}
            />
          </div>
        </Field>
        {(["speed", "permission"] as const).map((field) =>
          sessionDefaultModeOptions(harness, field, models, effectiveModel, "default", capabilities)
            .length > 0 ? (
            <Field key={field} label={field === "speed" ? "Speed" : "Permission"}>
              <div className="flex min-w-0 gap-1">
                <SessionDefaultModeSelect
                  harness={harness}
                  field={field}
                  value={set[field]}
                  models={models}
                  model={effectiveModel}
                  capabilities={capabilities}
                  inheritLabel={inheritedFieldLabel(row, harness, field)}
                  label={field === "speed" ? "Speed" : "Permission"}
                  testId={`project-settings-host-${field}-${row.hostId}`}
                  disabled={isLoading || saving}
                  onOpenChange={onDropdownOpenChange}
                  onChange={(next) => setHarnessField(row.hostId, harness, field, next)}
                />
                {resetFieldButton(field)}
              </div>
            </Field>
          ) : null,
        )}
      </>
    );
  };

  const renderHarnessActions = (row: HostRowDraft, harness: string) => (
    <div className="flex min-w-0 flex-col gap-2">
      <div className="flex flex-wrap items-center justify-end gap-2">
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={saving || copyBusy}
            onClick={() => resetHarnessRow(row.hostId, harness)}
            data-testid={`project-settings-host-reset-row-${row.hostId}-${harness}`}
          >
            Reset to defaults
          </Button>
          <HelpTip label="About resetting defaults">
            <ResetDefaultsHelp harness={harness} capabilities={capabilities} />
          </HelpTip>
        </div>
        <DropdownMenu
          open={moreOpenFor === pairKey(row.hostId, harness)}
          onOpenChange={(nextOpen) => {
            setMoreOpenFor(nextOpen ? pairKey(row.hostId, harness) : null);
            onDropdownOpenChange(nextOpen);
          }}
        >
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              disabled={saving || copyBusy}
              aria-label="More actions"
              title="More actions"
              data-testid={`project-settings-host-more-${row.hostId}-${harness}`}
            >
              <MoreHorizontalIcon className="size-4" aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="max-w-[calc(100vw-2rem)] whitespace-normal">
            <DropdownMenuItem
              className="whitespace-normal"
              disabled={!sourceSaved || projectId === null}
              onSelect={() => void openCopy(row, harness)}
              data-testid={`project-settings-host-copy-${row.hostId}-${harness}`}
            >
              Apply to other projects
            </DropdownMenuItem>
            <DropdownMenuItem
              className="whitespace-normal"
              disabled={!sourceSaved || projectId === null}
              onSelect={() => {
                setCopyFeedbackFor(pairKey(row.hostId, harness));
                setMasterSelection({ hostId: row.hostId, harness });
                setCopySelection(null);
                setCopyMessage(null);
              }}
              data-testid={`project-settings-host-master-${row.hostId}-${harness}`}
            >
              Set as agent defaults
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      {!sourceSaved && <p className="text-xs text-muted-foreground">Save this project first.</p>}
      {copySelection?.hostId === row.hostId && copySelection.harness === harness && (
        <div
          className="flex min-w-0 flex-col gap-2 rounded-md border p-3"
          data-testid="project-settings-copy-panel"
        >
          <p className="text-ui font-medium">
            Apply saved {callingHarnessLabel(harness, capabilities)} defaults
          </p>
          <p className="text-xs text-muted-foreground">
            Copies the default agent and selected fields on{" "}
            {hostsById.get(row.hostId)?.name ?? row.hostId}; default fields clear the target&apos;s
            changes, and entry folders stay the same.
          </p>
          {!sourceSaved && (
            <p className="text-xs text-muted-foreground">Save this project first.</p>
          )}
          <div className="flex flex-wrap gap-3">
            {CALLING_FIELDS.map((field) => {
              const ariaLabel =
                field === "model"
                  ? "Copy model"
                  : field === "effort"
                    ? "Copy effort"
                    : field === "speed"
                      ? "Copy speed"
                      : "Copy permission";
              return (
                <label key={field} className="flex items-center gap-1 text-ui">
                  <Switch
                    aria-label={ariaLabel}
                    checked={copySelection.fields[field]}
                    onCheckedChange={(checked) =>
                      setCopySelection((current) =>
                        current
                          ? {
                              ...current,
                              fields: { ...current.fields, [field]: checked },
                            }
                          : null,
                      )
                    }
                    data-testid={`project-settings-copy-field-${field}`}
                  />
                  <CallingFieldLabel field={field} />
                </label>
              );
            })}
          </div>
          <div
            className="flex min-w-0 flex-wrap items-center gap-2 text-sm"
            data-testid="project-settings-copy-summary"
          >
            <span>
              Apply to:{" "}
              {summarizeMulti(copySelection.selection, copyPickerItems(copySelection)).text}
            </span>
            <PickerShell
              title="Apply to which projects"
              open={copyPickerOpen}
              onOpenChange={(next) => {
                if (next) setCopyPickerBefore(copySelection.selection);
                else if (copyPickerBefore)
                  setCopySelection((current) =>
                    current ? { ...current, selection: copyPickerBefore } : null,
                  );
                setCopyPickerOpen(next);
              }}
              trigger={
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setCopyPickerBefore(copySelection.selection);
                    setCopyPickerOpen(true);
                  }}
                >
                  Change…
                </Button>
              }
              footer={
                <>
                  <Button
                    type="button"
                    variant="ghost"
                    onClick={() => {
                      setCopySelection((current) =>
                        current && copyPickerBefore
                          ? { ...current, selection: copyPickerBefore }
                          : current,
                      );
                      setCopyPickerBefore(null);
                      setCopyPickerOpen(false);
                    }}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    onClick={() => {
                      setCopyPickerBefore(null);
                      setCopyPickerOpen(false);
                    }}
                  >
                    Use selected projects
                  </Button>
                </>
              }
            >
              <SelectionList
                mode="multi"
                items={copyPickerItems(copySelection)}
                value={copySelection.selection}
                onChange={(selection) =>
                  setCopySelection((current) => (current ? { ...current, selection } : null))
                }
                searchLabel="Search projects"
                onConfirm={() => {
                  setCopyPickerBefore(null);
                  setCopyPickerOpen(false);
                }}
              />
            </PickerShell>
          </div>
          {copySelection.targets.length === 0 && <p className="text-ui">No other projects.</p>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="ghost" onClick={() => setCopySelection(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              onClick={() => void applyCopy()}
              disabled={
                copyBusy ||
                !sourceSaved ||
                summarizeMulti(copySelection.selection, copyPickerItems(copySelection)).applies ===
                  0
              }
            >
              Apply selected fields
            </Button>
          </div>
        </div>
      )}
      {masterSelection?.hostId === row.hostId && masterSelection.harness === harness && (
        <div
          className="flex min-w-0 flex-col gap-2 rounded-md border p-3"
          data-testid="project-settings-master-panel"
        >
          <p className="text-ui font-medium">
            Defaults for {callingHarnessLabel(harness, capabilities)} on{" "}
            {hostsById.get(row.hostId)?.name ?? row.hostId}
          </p>
          <p className="text-xs text-muted-foreground">
            Applies on {hostsById.get(row.hostId)?.name ?? row.hostId} to every project on this
            host; projects with their own changes keep them, and the default agent is not changed.
          </p>
          {CALLING_FIELDS.map((field) => {
            const value =
              row.harnesses[harness]?.[field] ?? inheritedFor(row, harness, field).value;
            return (
              <p key={field} className="text-ui">
                <CallingFieldLabel field={field} />: {value ?? "automatic"}
              </p>
            );
          })}
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" onClick={() => setMasterSelection(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              onClick={() => void applyMaster(row, harness)}
              disabled={copyBusy || !sourceSaved}
            >
              Save host defaults
            </Button>
          </div>
        </div>
      )}
      {copyFeedbackFor === pairKey(row.hostId, harness) && copyMessage && (
        <p role="status" className="text-ui">
          {copyMessage}
        </p>
      )}
      {copyFeedbackFor === pairKey(row.hostId, harness) && copyResults.length > 0 && (
        <div role="status" className="text-ui" data-testid="project-settings-copy-results">
          {copyResults.map((result) => (
            <p key={result}>{result}</p>
          ))}
        </div>
      )}
    </div>
  );

  const renderHostDetail = (row: HostRowDraft) => {
    const rowHost = hostsById.get(row.hostId);
    const effectiveAgentId = row.agentId ?? agentId;
    const agent = effectiveAgentId
      ? (agentList.find((a) => a.id === effectiveAgentId) ?? null)
      : null;
    const harness = selectedHarnessFor(agent);
    const joint = agent !== null && isJointAgent(agent);
    const inheritedBlocked = blockedByHost[ALL_HOSTS_BLOCK_KEY] ?? [];
    const ownBlocked = blockedByHost[row.hostId] ?? [];
    const blockedForRow = projectBlockedAgents(draftConfig, row.hostId);
    const hostOnline = rowHost?.status === "online";
    const addDisabledReason = !rowHost
      ? ("host-unreported" as const)
      : !hostOnline
        ? ("host-offline" as const)
        : null;
    const addCandidates = hostOnline
      ? agentList.filter(
          (candidate) =>
            !isJointAgent(candidate) &&
            agentUsableOnHost(candidate, rowHost) &&
            candidate.id !== effectiveAgentId &&
            !blockedForRow.has(candidate.id),
        )
      : [];
    return (
      <div
        className="flex min-w-0 flex-col gap-3 rounded-md border p-3"
        data-testid={`project-settings-host-detail-${row.hostId}`}
      >
        <Field
          label="Entry folder"
          hint="The usual folder where New Chat sessions open on this host. Each host has its own path. Sessions opened by agents or tools follow their parent's folder unless another folder is specified."
        >
          {renderDirectoryField(row)}
        </Field>
        <Field
          label="Default agent"
          hint={`For this project on ${hostsById.get(row.hostId)?.name ?? row.hostId}.`}
        >
          {renderAgentSelect(row)}
        </Field>
        {joint ? (
          <Field label="Model & effort" hint="Joint agents take their members' settings">
            <span
              className="text-ui text-muted-foreground"
              data-testid={`project-settings-host-members-${row.hostId}`}
            >
              Set by members
            </span>
          </Field>
        ) : harness ? (
          <>
            {renderHarnessSetFields(row, harness)}
            {renderHarnessActions(row, harness)}
          </>
        ) : null}
        <BlockedAgentsSection
          hostKey={row.hostId}
          ownBlocked={ownBlocked}
          inheritedBlocked={inheritedBlocked}
          allAgents={agentList}
          addCandidates={addCandidates}
          isAgentInstalled={(candidate) => agentUsableOnHost(candidate, rowHost)}
          addDisabledReason={addDisabledReason}
          disabled={isLoading || saving}
          onAdd={(targetId) => addBlockedAgent(row.hostId, targetId)}
          onRemove={(targetId) => removeBlockedAgent(row.hostId, targetId)}
          onDropdownOpenChange={onDropdownOpenChange}
        />
        {renderEntryOutcome(row)}
      </div>
    );
  };

  const renderHostRowSummaryContent = (row: HostRowDraft) => {
    const effectiveAgentId = row.agentId ?? agentId;
    const agent = effectiveAgentId
      ? (agentList.find((a) => a.id === effectiveAgentId) ?? null)
      : null;
    if (agent === null && effectiveAgentId) {
      return effectiveAgentId;
    }
    if (!agent) {
      return <span>Agent not set</span>;
    }
    const agentPart = row.agentId ? (
      agent.display_name
    ) : (
      <span>Project agent · {agent.display_name}</span>
    );
    if (isJointAgent(agent)) {
      return (
        <>
          {agentPart} · <span>Set by members</span>
        </>
      );
    }
    const harness = selectedHarnessFor(agent);
    const set = harness ? row.harnesses[harness] : undefined;
    const modelLabel = harness
      ? catalogModelLabel(catalogs, row.hostId, harness, set?.model ?? null)
      : null;
    const effortLabel = set?.effort ? normalizeEffortLabel(set.effort) : null;
    return (
      <>
        {agentPart}
        {modelLabel ? ` · ${modelLabel}` : ""}
        {effortLabel ? ` · ${effortLabel}` : ""}
      </>
    );
  };

  const renderHostRow = (row: HostRowDraft) => {
    const rowHost = hostsById.get(row.hostId);
    const name = rowHost?.name ?? row.hostId;
    const summary = hostRowSummary(row, agentList, catalogs, agentId);
    const blockedCount = projectBlockedAgents(draftConfig, row.hostId).size;
    const selected = selectedRowId === row.hostId;
    return (
      <div
        role="button"
        tabIndex={0}
        data-testid={`project-settings-entry-${row.hostId}`}
        className={cn(
          "flex min-w-0 cursor-pointer flex-col gap-1 rounded-md border p-2 text-left",
          selected && "border-primary/60 bg-muted/40",
        )}
        onClick={() => selectRow(row.hostId)}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            selectRow(row.hostId);
          }
        }}
      >
        <div className="flex min-w-0 items-center gap-1">
          <span className="min-w-0 flex-1 truncate text-ui font-medium" title={name}>
            {name}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="shrink-0 text-muted-foreground"
            aria-label={`Edit ${name}`}
            title="Edit"
            onClick={(event) => {
              event.stopPropagation();
              selectRow(row.hostId);
            }}
            data-testid={`project-settings-entry-edit-${row.hostId}`}
          >
            <PencilIcon />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="shrink-0 text-muted-foreground hover:text-destructive"
            aria-label={`Delete ${name}`}
            title="Delete"
            onClick={(event) => {
              event.stopPropagation();
              removeHostRow(row.hostId);
            }}
            disabled={isLoading || saving}
            data-testid={`project-settings-entry-remove-${row.hostId}`}
          >
            <Trash2Icon />
          </Button>
        </div>
        {
          <span
            className={cn(
              "min-w-0 truncate text-xs",
              row.path ? "font-mono" : "text-muted-foreground",
            )}
            title={row.path || undefined}
            data-testid={`project-settings-host-path-${row.hostId}`}
          >
            {row.path || "No directory"}
          </span>
        }
        <div className="flex min-w-0 flex-wrap items-center gap-1">
          <span
            className="min-w-0 max-w-full truncate rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
            title={summary}
            data-testid={`project-settings-host-summary-${row.hostId}`}
          >
            {renderHostRowSummaryContent(row)}
          </span>
          {blockedCount > 0 && (
            <span
              className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
              data-testid={`project-settings-host-blocked-count-${row.hostId}`}
            >
              Blocked {blockedCount}
            </span>
          )}
        </div>
      </div>
    );
  };

  const renderAllHostsRow = () => {
    const selected = selectedRowId === ALL_HOSTS;
    const allBlockedCount = (blockedByHost[ALL_HOSTS_BLOCK_KEY] ?? []).length;
    return (
      <div
        role="button"
        tabIndex={0}
        data-testid="project-settings-all-hosts"
        className={cn(
          "flex min-w-0 cursor-pointer flex-col gap-1 rounded-md border p-2 text-left",
          selected && "border-primary/60 bg-muted/40",
        )}
        onClick={() => selectRow(ALL_HOSTS)}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            selectRow(ALL_HOSTS);
          }
        }}
      >
        <div className="flex min-w-0 items-center gap-1">
          <span className="min-w-0 flex-1 truncate text-ui font-medium">All hosts</span>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="shrink-0 text-muted-foreground"
            aria-label="Edit the all-hosts defaults"
            title="Edit"
            onClick={(event) => {
              event.stopPropagation();
              selectRow(ALL_HOSTS);
            }}
            data-testid="project-settings-all-hosts-edit"
          >
            <PencilIcon />
          </Button>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-1">
          <span
            className="min-w-0 max-w-full truncate rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
            title={allHostsSummaryText || undefined}
            data-testid="project-settings-all-hosts-summary"
          >
            {allHostsSummaryText || "Not set"}
          </span>
          {allBlockedCount > 0 && (
            <span
              className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
              data-testid="project-settings-all-hosts-blocked-count"
            >
              Blocked {allBlockedCount}
            </span>
          )}
        </div>
      </div>
    );
  };

  const renderAllHostsDetail = () => {
    const allHostsBlocked = blockedByHost[ALL_HOSTS_BLOCK_KEY] ?? [];
    const allHostsBlockedSet = new Set(allHostsBlocked);
    const inheritedBlockedOnAnyRow = new Set<string>(allHostsBlocked);
    for (const row of hostRows) {
      if (row.agentId === null) {
        for (const id of blockedByHost[row.hostId] ?? []) inheritedBlockedOnAnyRow.add(id);
      }
    }
    const selectableAllHostsAgents = agentEntries.filter(
      (agent) => !inheritedBlockedOnAnyRow.has(agent.id),
    );
    const selectableAllHostsHarnesses = harnessEntries.filter(
      (agent) => !inheritedBlockedOnAnyRow.has(agent.id),
    );
    const hostDefaultIds = new Set<string>(
      [agentId, ...hostRows.map((row) => row.agentId)].filter(
        (value): value is string => value !== null,
      ),
    );
    const allHostsAddCandidates =
      onlineHosts.length > 0
        ? agentList.filter(
            (candidate) =>
              !isJointAgent(candidate) &&
              onlineHosts.some((host) => agentUsableOnHost(candidate, host)) &&
              !hostDefaultIds.has(candidate.id) &&
              !allHostsBlockedSet.has(candidate.id),
          )
        : [];
    return (
      <div
        className="flex min-w-0 flex-col gap-3 rounded-md border p-3"
        data-testid="project-settings-all-hosts-detail"
      >
        <HelpTip label="About all-host defaults">
          Used for hosts without their own defaults.
        </HelpTip>
        <Field label="Agent" hint="Default agent / harness for new sessions">
          <div className="flex flex-col items-end gap-1" data-testid="project-settings-agent">
            <AgentHarnessPicker
              agentEntries={selectableAllHostsAgents}
              harnessEntries={selectableAllHostsHarnesses}
              effectiveAgentId={agentId}
              agentLabel={agentLabel}
              hasAgents={agentList.length > 0}
              host={warningHost}
              onSelectAgent={(a) => {
                // A model default belongs to the picked harness's vocab —
                // don't carry an alias onto a different agent.
                if (a.id !== agentId) setModel(NONE);
                setAgentId(a.id);
              }}
              pendingAgent={null}
              pendingAgentId="__unused_pending_agent__"
              onSelectPending={() => {}}
              // No interactive create flow here, so hide the "Create custom
              // agent" action and leave the handler inert.
              onCreateCustomAgent={() => {}}
              allowCreateCustomAgent={false}
              sandboxSelected={hostId === SANDBOX_HOST_CHOICE}
              // Modal so the menu establishes its own scroll context and can
              // scroll inside the Dialog's scroll-lock (a non-modal dropdown
              // portals outside that lock and can't scroll). The dismiss
              // guard on DialogContent keeps this modal dropdown's own close
              // from bubbling up and closing the settings dialog.
              dropdownModal
              onOpenChange={onDropdownOpenChange}
              // Bound the menu height so it scrolls inside the modal instead
              // of running off the bottom; fixed width matches the composer.
              contentClassName="max-h-80 w-80"
              contentAlign="end"
              // Fill the field column and match the sibling <Select> triggers
              // (full width, bordered, h-8) so the control right-aligns with
              // the host / effort dropdowns instead of floating mid-row.
              triggerClassName="h-8 w-full justify-between rounded-md border border-input bg-transparent px-3 text-foreground hover:bg-transparent hover:text-foreground"
              triggerLabelClassName="max-w-none text-ui"
            />
            {agentId && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-auto p-0 text-muted-foreground text-sm hover:bg-transparent"
                onClick={() => {
                  setAgentId(null);
                  setModel(NONE);
                }}
              >
                Clear agent and model
              </Button>
            )}
          </div>
        </Field>
        {supportsModelDefault && (
          <Field label="Model" hint={modelHint}>
            <Select
              value={model}
              onValueChange={setModel}
              onOpenChange={onDropdownOpenChange}
              disabled={isLoading || modelPickerEmpty}
            >
              <SelectTrigger className="w-full" data-testid="project-settings-model">
                <SelectValue placeholder="No default" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>No default</SelectItem>
                {modelOptions.map((m) => (
                  <SelectItem key={m.id} value={m.id}>
                    {m.label}
                  </SelectItem>
                ))}
                {storedModelMissing && (
                  <SelectItem value={model}>
                    {storedModelNotOffered ? `${model} (not offered by every host)` : model}
                  </SelectItem>
                )}
              </SelectContent>
            </Select>
          </Field>
        )}
        <BlockedAgentsSection
          hostKey={ALL_HOSTS_BLOCK_KEY}
          ownBlocked={allHostsBlocked}
          allAgents={agentList}
          addCandidates={allHostsAddCandidates}
          addDisabledReason={onlineHosts.length === 0 ? "no-online-hosts" : null}
          disabled={isLoading || saving}
          onAdd={(targetId) => addBlockedAgent(ALL_HOSTS_BLOCK_KEY, targetId)}
          onRemove={(targetId) => removeBlockedAgent(ALL_HOSTS_BLOCK_KEY, targetId)}
          onDropdownOpenChange={onDropdownOpenChange}
        />
      </div>
    );
  };

  const selectedRow = hostRows.find((row) => row.hostId === selectedRowId) ?? null;

  const worktreeFields = (
    <div className="flex flex-col gap-4">
      <Field
        switchRow
        label="Random worktree"
        hint="New Chat sessions start in a separate Git worktree with a random branch name, overriding Settings › Git."
      >
        <div className="flex justify-end">
          <Switch
            data-testid="project-settings-worktree"
            checked={useWorktree}
            onCheckedChange={(value) =>
              setWorktreeOverride(value === alwaysUseWorktree ? undefined : value)
            }
            disabled={isLoading || saving}
          />
        </div>
      </Field>
      {useWorktree && (
        <Field label="Base branch" hint={baseBranchHint} htmlFor="project-settings-base-branch">
          <input
            id="project-settings-base-branch"
            data-testid="project-settings-base-branch"
            className="w-full rounded-md border bg-transparent px-3 py-2 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
            placeholder="e.g. main"
            value={baseBranch}
            onChange={(e) => setBaseBranch(e.target.value)}
            disabled={isLoading || saving}
          />
        </Field>
      )}
    </div>
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        onClick={(e) => e.stopPropagation()}
        className="flex w-[calc(100%-1rem)] max-w-[calc(100%-1rem)] flex-col gap-0 overflow-hidden rounded-2xl p-0 max-h-[85dvh] sm:max-w-[45rem] sm:rounded-[30px]"
        // Keep a nested dropdown's dismiss (pick an option, or click the modal
        // body while it's open) from closing the whole Dialog. See
        // `guardDialogDismiss`; real backdrop clicks and Escape still close.
        onPointerDownOutside={guardDialogDismiss}
        onInteractOutside={guardDialogDismiss}
        onEscapeKeyDown={(event) => {
          // Escape from More must not discard the dialog's unsaved draft.
          if (moreOpenFor !== null) {
            event.preventDefault();
            setMoreOpenFor(null);
            onDropdownOpenChange(false);
          }
        }}
      >
        <DialogHeader className="shrink-0 border-b px-5 pt-5 sm:px-6 sm:pt-6">
          <DialogTitle>Project settings</DialogTitle>
          <DialogDescription>{projectName}</DialogDescription>
          {isRealProject && (
            <Tabs value={activeTab} onValueChange={setActiveTab} className="w-full">
              <TabsList variant="line" className="mt-3 -mb-px w-full justify-start gap-4 px-0">
                <TabsTrigger
                  value="defaults"
                  id={`${tabsId}-defaults-tab`}
                  aria-controls="project-settings-defaults-form"
                  className="flex-none px-2 pb-3"
                >
                  Session defaults
                </TabsTrigger>
                <TabsTrigger
                  value="code"
                  id={`${tabsId}-code-tab`}
                  aria-controls={`${tabsId}-code-panel`}
                  className="flex-none px-2 pb-3"
                >
                  Code
                </TabsTrigger>
              </TabsList>
            </Tabs>
          )}
        </DialogHeader>
        <form
          id="project-settings-defaults-form"
          role={isRealProject ? "tabpanel" : undefined}
          aria-labelledby={isRealProject ? `${tabsId}-defaults-tab` : undefined}
          tabIndex={isRealProject ? 0 : undefined}
          onSubmit={onSubmit}
          hidden={activeTab !== "defaults"}
          className={
            activeTab === "defaults"
              ? "flex min-h-0 min-w-0 flex-1 flex-col gap-4 overflow-y-auto overflow-x-hidden px-5 py-5 sm:px-6"
              : "hidden"
          }
        >
          <Field
            label="Default host"
            hint="Where New Chat sessions run by default. Select its entry folder below before choosing the usual agent and model."
          >
            <Select
              value={hostId}
              onValueChange={onPick(onHostChange)}
              onOpenChange={onDropdownOpenChange}
              disabled={isLoading}
            >
              <SelectTrigger className="w-full" data-testid="project-settings-host">
                <SelectValue placeholder="No default" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>No default</SelectItem>
                {managedSandboxesEnabled && (
                  <SelectItem value={SANDBOX_HOST_CHOICE}>
                    {sandboxOptionLabel(sandboxProvider)}
                  </SelectItem>
                )}
                {onlineHosts.map((h) => (
                  <SelectItem key={h.host_id} value={h.host_id}>
                    {h.name}
                  </SelectItem>
                ))}
                {storedHostMissing && (
                  <SelectItem value={hostId}>
                    {stored?.host_id === hostId ? `${hostId} (unavailable)` : hostId}
                  </SelectItem>
                )}
              </SelectContent>
            </Select>
          </Field>

          {/* One row per host: its project directory plus its per-host session
              defaults. At >= md the selected row's detail shows in the right
              pane; below md each row expands inline (single-open). The "All
              hosts" row carries the legacy config.agent_id / config.model. */}
          <div className="grid min-w-0 grid-cols-1 gap-2">
            <div className="flex min-w-0 flex-col">
              <span className="flex items-center gap-2 font-medium text-ui">
                Hosts
                <HelpTip label="About host folders and defaults">
                  Each host has one usual entry folder and its own agent, model and effort defaults.
                  Changes on this page apply when you Save.
                </HelpTip>
              </span>
            </div>
            <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-[minmax(0,15rem)_minmax(0,1fr)]">
              <div
                className="flex min-w-0 flex-col gap-2"
                data-testid="project-settings-directories"
              >
                {hostRows.length === 0 && (
                  <p
                    className="rounded-md border border-dashed px-3 py-2 text-muted-foreground text-ui"
                    data-testid="project-settings-directories-empty"
                  >
                    Select a host to set its entry folder
                  </p>
                )}
                {hostRows.map((row) =>
                  isCompact ? (
                    <div key={row.hostId} className="flex min-w-0 flex-col gap-2">
                      {renderHostRow(row)}
                      {selectedRowId === row.hostId && renderHostDetail(row)}
                    </div>
                  ) : (
                    <Fragment key={row.hostId}>{renderHostRow(row)}</Fragment>
                  ),
                )}
                {renderAllHostsRow()}
                {isCompact && selectedRowId === ALL_HOSTS && renderAllHostsDetail()}
                {addableHosts.length > 0 && (
                  // A menu-shaped Select: its value never changes, so picking a
                  // host adds a defaults row and the trigger keeps its label.
                  <Select
                    value={NONE}
                    onValueChange={(value) => {
                      if (value !== NONE) addHostRow(value);
                    }}
                    onOpenChange={onDropdownOpenChange}
                    disabled={isLoading || saving}
                  >
                    <SelectTrigger className="w-full" data-testid="project-settings-add-host">
                      <SelectValue placeholder="Add host defaults" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE}>Add host defaults</SelectItem>
                      {addableHosts.map((host) => (
                        <SelectItem key={host.host_id} value={host.host_id}>
                          {host.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
                {entriesError && !hostRows.some((row) => row.hostId === entriesError.hostId) && (
                  // A DELETE that failed has no row left to carry the message.
                  <p
                    className="text-destructive text-ui"
                    role="alert"
                    data-testid="project-settings-entries-error"
                  >
                    {entriesError.message}
                  </p>
                )}
              </div>
              {!isCompact && (
                <div className="min-w-0">
                  {selectedRow ? (
                    renderHostDetail(selectedRow)
                  ) : selectedRowId === ALL_HOSTS ? (
                    renderAllHostsDetail()
                  ) : (
                    <p className="text-muted-foreground text-ui">
                      Select a host to edit its defaults.
                    </p>
                  )}
                </div>
              )}
            </div>
          </div>

          {!isRealProject && worktreeFields}
          {isRealProject && !isLoading && !loadFailed && (
            <>
              <ProjectOrchestrationView
                value={orchestrationDraft}
                onChange={setOrchestrationDraft}
                disabled={isLoading || saving}
              />
              {projectId && (
                <ProjectAttentionSettingsSection projectId={projectId} projectName={projectName} />
              )}
            </>
          )}
          {projectId !== null && <FactoryOptInField projectId={projectId} />}
          {projectId !== null && <FactorySlackLinksSettings projectId={projectId} />}
        </form>
        {projectId !== null && (
          <div
            id={`${tabsId}-code-panel`}
            role="tabpanel"
            aria-labelledby={`${tabsId}-code-tab`}
            tabIndex={0}
            hidden={activeTab !== "code"}
            className="min-h-0 min-w-0 flex-1 overflow-y-auto overflow-x-hidden px-5 py-5 sm:px-6"
          >
            <div className="flex flex-col gap-6">
              <ProjectCodeSection projectId={projectId} />
              {worktreeFields}
            </div>
          </div>
        )}
        {(loadFailed ||
          entriesLoadFailed ||
          saveError ||
          blockedTemplateNotice ||
          initializationNotice ||
          updateConfig.isError) && (
          <div className="px-5 py-2 sm:px-6">
            {loadFailed && (
              <p
                className="text-destructive text-ui"
                role="alert"
                data-testid="project-settings-load-error"
              >
                Couldn't load this project's settings. Close and reopen to try again — saving is
                disabled so your existing defaults aren't overwritten.
              </p>
            )}
            {entriesLoadFailed && (
              <p
                className="text-destructive text-ui"
                role="alert"
                data-testid="project-settings-entries-load-error"
              >
                Couldn't load this project's directories. Close and reopen to try again — saving is
                disabled so they aren't overwritten.
              </p>
            )}
            {blockedTemplateNotice && (
              <p className="text-muted-foreground text-ui" role="alert">
                New project agent unavailable on this host. Using the project's existing agent
                selection rules.
              </p>
            )}
            {initializationNotice && (
              <p className="text-muted-foreground text-ui" role="alert">
                {initializationNotice}
              </p>
            )}
            {(saveError ??
              (updateConfig.isError ? (updateConfig.error as Error).message : null)) && (
              <p className="text-destructive text-ui" role="alert">
                {saveError ?? (updateConfig.error as Error).message}
              </p>
            )}
          </div>
        )}
        <DialogFooter className="m-0 shrink-0 rounded-none border-t bg-popover px-5 py-4 sm:px-6 sm:py-4">
          <>
            {projectId && onArchive && (
              <Button type="button" variant="outline" className="mr-auto" onClick={onArchive}>
                Archive project
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              onClick={() => onOpenChange(false)}
              disabled={updateConfig.isPending || saving}
            >
              Cancel
            </Button>
            <div className="flex items-center">
              <span role="status" className="text-success text-ui whitespace-nowrap not-empty:me-2">
                {saveSucceeded ? "Saved" : ""}
              </span>
              <Button
                type="submit"
                form="project-settings-defaults-form"
                data-testid="project-settings-save"
                className="flex-1 sm:flex-none"
                loading={updateConfig.isPending || saving}
                disabled={isLoading || entriesLoading || loadFailed || entriesLoadFailed}
              >
                Save project
              </Button>
            </div>
          </>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
