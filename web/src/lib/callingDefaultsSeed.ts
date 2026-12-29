// New Chat seeding from the server calling-defaults chain (K8).
//
// A project visit resolves its agent / model / effort through
// `GET /v1/calling-defaults/resolve` once the host is known, so the chain
// stays server-side. Carry-over ON prefers `calling_last`'s last agent for
// this project × host, and that agent's model / effort, but only while the
// host still offers them; each field falls back to the resolve result on its
// own. Touched-field rules (D28, D30): a user pick survives a host switch
// only when the new host still offers it — otherwise the resolved value
// replaces it with a notice the composer shows. Nothing here mutates a
// session; the dialog sends the values it shows.

import {
  listCallingDefaultCatalogs,
  resolveCallingDefaults,
  type CallingDefaultsCatalogRow,
  type CallingDefaultsProblem,
  type CallingDefaultsResolution,
} from "./callingDefaultsApi";
import {
  effectiveCatalogModelFor,
  effectiveCatalogModelRow,
  isAgAcpCatalogHarness,
  isCatalogModelAvailable,
  isPiCatalogHarness,
  mappedModelForHarness,
  type AgentControlsSnapshot,
} from "./agentControlsApi";
import { readCallingLast, type CallingLastHostEntry } from "./callingDefaults";
import { effortLevelsFor, findPiModelRow } from "./modelEffortOptions";
import { canonicalNativeHarness } from "./nativeHarnessModes";
import { reconcileSpeed } from "./speedTiers";
import type { NativeModelOption } from "./types";

export interface CallingSeedTouched {
  agent: boolean;
  model: boolean;
  effort: boolean;
  speed?: boolean;
  permission?: boolean;
}

/** The composer's current picks; "" means "no override". */
export interface CallingSeedCurrent {
  agentId: string | null;
  model: string;
  effort: string;
  speed?: string;
  permission?: string;
}

export interface CallingSeed {
  agentId: string | null;
  harness: string | null;
  model: string | null;
  effort: string | null;
  speed?: string | null;
  permission?: string | null;
  problems: CallingDefaultsProblem[];
  notices: string[];
  /** Server-resolved default when `sources.model === "agent_default"`. */
  serverDefaultModel?: string | null;
}

export interface CallingSeedInput {
  projectId: string;
  /** `null` on a hostless target (a managed sandbox): project layers only. */
  hostId: string | null;
  /**
   * The managed provider a hostless target launches on. With `hostId === null`
   * it makes the server resolve Default against that provider's catalog, which
   * is the model create actually starts.
   */
  sandboxProvider?: string | null;
  hostLabel: string;
  current: CallingSeedCurrent;
  touched: CallingSeedTouched;
  /** Plain New Chat keeps its remembered agent while resolving master defaults for it. */
  preserveAgent?: boolean;
  /** An explicit SDK brain chosen for this same Agent. */
  harnessOverride?: string | null;
  /** Owner's carry-over switch; off = resolve only. */
  carryEnabled: boolean;
  /** Last-used entry for this project × host, when carry-over is on. */
  carry: CallingLastHostEntry | null;
  /** Agent model mapping rules, so catalog/effort/speed checks inspect the target model. */
  agentControls?: AgentControlsSnapshot | null;
  /** Whether an agent is selectable and ready on this host. */
  isAgentUsable: (agentId: string) => boolean;
  /** Display label for an agent id; `null` names the resolved default. */
  agentLabel: (agentId: string | null) => string;
}

/** The carry-over switch and this project × host's entry, read synchronously. */
export function callingLastContext(
  projectId: string,
  hostId: string,
): { enabled: boolean; carry: CallingLastHostEntry | null } {
  const last = readCallingLast();
  return {
    enabled: last.enabled,
    carry: last.projects[`p:${projectId}`]?.[hostId] ?? null,
  };
}

function canonicalCatalogEffortHarness(harness: string | null): string | null {
  if (!harness) return harness;
  const normalized = harness.trim().toLowerCase();
  const canonical = canonicalNativeHarness(normalized);
  if (canonical === "pi" || canonical === "pi-native") return canonical;
  if (normalized === "ag-acp" || normalized === "acp:ag-acp") return normalized;
  return harness;
}

function findCatalogRowForTarget(
  catalog: CallingDefaultsCatalogRow | undefined,
  target: string | null,
): NativeModelOption | undefined {
  if (!target || !catalog || catalog.error || catalog.models.length === 0) return undefined;
  if (isPiCatalogHarness(catalog.harness)) {
    return findPiModelRow(catalog.models, target);
  }
  if (isAgAcpCatalogHarness(catalog.harness)) {
    return catalog.models.find((row) => row.id === target);
  }
  return catalog.models.find((row) => row.id === target || row.model === target);
}

/**
 * A missing / stale / empty catalog cannot judge a value (matching the
 * server's `check_offered`), so an unverifiable value counts as offered.
 */
function isModelOffered(catalog: CallingDefaultsCatalogRow | undefined, model: string): boolean {
  if (!catalog || catalog.error || catalog.models.length === 0) return true;
  return findCatalogRowForTarget(catalog, model) !== undefined;
}

function isEffortOffered(
  catalog: CallingDefaultsCatalogRow | undefined,
  harness: string | null,
  model: string | null,
  effort: string,
  selectedRow?: NativeModelOption,
): boolean {
  if (!catalog || catalog.error || catalog.models.length === 0) return true;
  const normalizedHarness = canonicalCatalogEffortHarness(harness);
  const ladder =
    selectedRow &&
    selectedRow.id &&
    (isPiCatalogHarness(normalizedHarness) || isAgAcpCatalogHarness(normalizedHarness))
      ? effortLevelsFor(normalizedHarness, [selectedRow], selectedRow.id)
      : effortLevelsFor(normalizedHarness, catalog.models, model);
  if (ladder === null || ladder.length === 0) return true;
  return ladder.includes(effort);
}

/** Keep the requested default in the picker; create applies its rule once. */
function requestedCallingModel(resolution: CallingDefaultsResolution): string | null {
  const resolved = resolution.model;
  if (resolved === null) return null;
  for (const note of [...(resolution.notes ?? [])].reverse()) {
    if (
      (note.outcome === "mapped" || note.outcome === "unverified" || note.outcome === "missing") &&
      note.model === resolved &&
      note.saved
    ) {
      return note.saved;
    }
  }
  return resolved;
}

function quoted(value: string | null): string {
  return value === null ? "the default" : `"${value}"`;
}

function modelNotice(oldValue: string, next: string | null, hostLabel: string): string {
  return `Model "${oldValue}" is not available on ${hostLabel}; using ${quoted(next)}.`;
}

function effortNotice(oldValue: string, next: string | null, hostLabel: string): string {
  return `Effort "${oldValue}" is not available on ${hostLabel}; using ${quoted(next)}.`;
}

/**
 * Resolve one seed for (project, host, effective agent).
 *
 * Fetches the base resolution (no agent), keeps a touched agent that is still
 * usable, then fetches the resolution for the effective agent when it differs
 * so model / effort come from that agent's harness. The catalog is read only
 * when an offered check is actually needed (carry-over values or touched
 * fields); a failed catalog read degrades to "unverifiable" rather than
 * blocking the seed.
 */
export async function resolveCallingSeed(input: CallingSeedInput): Promise<CallingSeed> {
  const { projectId, hostId, hostLabel, current, touched } = input;
  // A hostless target has no `calling_last` entry to prefer and no catalog to
  // judge against; resolve alone seeds it.
  const carry = hostId === null ? null : input.carry;
  const sandboxProvider = hostId === null ? (input.sandboxProvider ?? null) : null;
  const base = await resolveCallingDefaults({ projectId, hostId, sandboxProvider });
  const notices: string[] = [];

  let agentId: string | null;
  if (input.preserveAgent && current.agentId !== null) {
    agentId = current.agentId;
  } else if (touched.agent && current.agentId !== null) {
    if (input.isAgentUsable(current.agentId)) {
      agentId = current.agentId;
    } else {
      agentId = base.agent_id;
      if (agentId !== current.agentId) {
        notices.push(
          `${input.agentLabel(current.agentId)} is not available on ${hostLabel}; using ${input.agentLabel(agentId)}.`,
        );
      }
    }
  } else if (
    input.carryEnabled &&
    carry?.last_agent_id &&
    input.isAgentUsable(carry.last_agent_id)
  ) {
    agentId = carry.last_agent_id;
  } else {
    agentId = base.agent_id;
  }

  let resolution: CallingDefaultsResolution = base;
  const harnessOverride = agentId === current.agentId ? input.harnessOverride : null;
  if (
    agentId !== null &&
    (agentId !== base.agent_id || (harnessOverride && harnessOverride !== base.harness))
  ) {
    resolution = await resolveCallingDefaults({
      projectId,
      hostId,
      agentId,
      sandboxProvider,
      ...(harnessOverride ? { harness: harnessOverride } : {}),
    });
  }
  // The switch gates carry-over; a remembered entry is only a preference while
  // the toggle is on, even when it names the resolved default.
  const carriedEntry =
    input.carryEnabled && agentId !== null && carry?.last_agent_id === agentId
      ? carry.agents[agentId]
      : undefined;
  const carryModel = carriedEntry?.model ?? null;
  const carryEffort = carriedEntry?.effort ?? null;
  const carrySpeed = carriedEntry?.speed ?? null;

  let catalog: CallingDefaultsCatalogRow | undefined;
  if (
    touched.model ||
    touched.effort ||
    touched.speed ||
    carryModel !== null ||
    carryEffort !== null ||
    carrySpeed !== null ||
    (input.preserveAgent && (current.model !== "" || current.effort !== ""))
  ) {
    let rows: CallingDefaultsCatalogRow[];
    try {
      rows = await listCallingDefaultCatalogs();
    } catch {
      // The offered check is a courtesy; resolve alone still seeds.
      rows = [];
    }
    catalog =
      hostId === null
        ? undefined
        : rows.find((row) => row.host_id === hostId && row.harness === resolution.harness);
  }

  const effectiveModelFor = (candidate: string | null): string | null => {
    if (!candidate) return candidate;
    return effectiveCatalogModelFor(
      catalog?.models ?? [],
      input.agentControls,
      resolution.harness,
      candidate,
    );
  };

  const matchCatalogRow = (candidate: string | null): NativeModelOption | undefined => {
    if (!candidate || !catalog || catalog.error || catalog.models.length === 0) {
      return undefined;
    }
    return effectiveCatalogModelRow(
      catalog.models,
      input.agentControls,
      resolution.harness,
      candidate,
    );
  };

  const isSelectableModelOffered = (candidate: string): boolean => {
    if (!catalog || catalog.error || catalog.models.length === 0) return true;
    const mapped = mappedModelForHarness(input.agentControls, resolution.harness, candidate);
    if (mapped && mapped !== candidate) {
      if (isPiCatalogHarness(catalog.harness)) {
        return matchCatalogRow(candidate) !== undefined;
      }
      return isCatalogModelAvailable(
        catalog.models,
        input.agentControls,
        resolution.harness,
        candidate,
      );
    }
    return isModelOffered(catalog, candidate);
  };

  let model: string | null;
  let modelFromResolution = false;
  if (touched.model || (input.preserveAgent && current.model !== "")) {
    if (current.model === "" || isSelectableModelOffered(current.model)) {
      model = current.model === "" ? null : current.model;
    } else {
      model = requestedCallingModel(resolution);
      modelFromResolution = true;
      notices.push(modelNotice(current.model, model, hostLabel));
    }
  } else if (carryModel !== null && isSelectableModelOffered(carryModel)) {
    model = carryModel;
  } else {
    model = requestedCallingModel(resolution);
    modelFromResolution = true;
  }
  // Effort and speed belong to the concrete catalog row; only map a Default
  // when the server itself resolves a concrete default model on create.
  const defaultCatalogRow = catalog?.models.find((row) => row.isDefault);
  const serverDefaultModel =
    resolution.default_model ??
    (resolution.sources.model === "agent_default" ? resolution.model : null);
  let catalogSelectionModel: string | null;
  let selectedCatalogRow: NativeModelOption | undefined;
  if (modelFromResolution && resolution.model) {
    catalogSelectionModel = resolution.model;
    selectedCatalogRow = findCatalogRowForTarget(catalog, resolution.model);
  } else if (model !== null) {
    selectedCatalogRow = matchCatalogRow(model);
    catalogSelectionModel = effectiveModelFor(model);
  } else if (serverDefaultModel) {
    selectedCatalogRow = findCatalogRowForTarget(catalog, serverDefaultModel);
    catalogSelectionModel = selectedCatalogRow?.id ?? serverDefaultModel;
  } else {
    selectedCatalogRow = defaultCatalogRow;
    catalogSelectionModel = defaultCatalogRow?.id ?? null;
  }

  let effort: string | null;
  let effortFromResolution = false;
  if (touched.effort || (input.preserveAgent && current.effort !== "")) {
    if (
      current.effort === "" ||
      isEffortOffered(
        catalog,
        resolution.harness,
        catalogSelectionModel,
        current.effort,
        selectedCatalogRow,
      )
    ) {
      effort = current.effort === "" ? null : current.effort;
    } else {
      effort = resolution.effort;
      effortFromResolution = true;
      notices.push(effortNotice(current.effort, effort, hostLabel));
    }
  } else if (
    carryEffort !== null &&
    isEffortOffered(
      catalog,
      resolution.harness,
      catalogSelectionModel,
      carryEffort,
      selectedCatalogRow,
    )
  ) {
    effort = carryEffort;
  } else {
    effort = resolution.effort;
    effortFromResolution = true;
  }

  const speedRows = catalog?.models ?? [];
  const offered = (candidate: string | null | undefined) =>
    candidate == null || speedRows.length === 0
      ? (candidate ?? null)
      : reconcileSpeed(candidate, speedRows, catalogSelectionModel);
  const speed = touched.speed
    ? current.speed === ""
      ? null
      : (offered(current.speed) ?? offered(resolution.speed))
    : (offered(carrySpeed) ?? offered(resolution.speed));
  if (
    touched.speed &&
    current.speed &&
    speed !== (current.speed === "priority" ? "fast" : current.speed)
  ) {
    notices.push(
      `Speed "${current.speed}" is not available on ${hostLabel}; using ${quoted(speed)}.`,
    );
  }
  const permission = touched.permission
    ? current.permission || null
    : (resolution.permission ?? null);

  const problems = (resolution.problems ?? []).filter(
    (problem) =>
      (problem.field !== "model" || modelFromResolution) &&
      (problem.field !== "effort" || effortFromResolution) &&
      // New Chat launches a saved joint agent through its library path, so
      // the resolve preview's "server-side creates cannot launch it" does not
      // apply to this surface.
      !(problem.field === "agent" && (agentId?.startsWith("ca_") ?? false)),
  );

  return {
    agentId,
    harness: resolution.harness,
    model,
    effort,
    speed,
    permission,
    problems,
    notices,
    serverDefaultModel,
  };
}
