import { useQuery, useQueryClient } from "@tanstack/react-query";

import { authenticatedFetch } from "@/lib/identity";
import { findPiModelRow } from "@/lib/modelEffortOptions";
import { splitModelId } from "@/lib/modelReference";
import {
  AGY_NATIVE_PERMISSION_TIERS,
  PI_PERMISSION_TIERS,
  canonicalNativeHarness,
  permissionModeConcept,
} from "@/lib/nativeHarnessModes";
import type { NativeModelOption } from "@/lib/types";

export const AGENT_CONTROLS_QUERY_KEY = ["agent-controls"] as const;

export interface EffectivePermissionEntry {
  id: string;
  label: string;
  description: string;
  concept: string;
  contexts: ("create" | "default")[];
  mode: string | null;
  launch_args: string[] | null;
  base: string | null;
  answerer: "user" | "rules";
  live_switch: boolean;
  source: "builtin" | "custom" | "composite";
  hidden: boolean;
  stance: string;
  marks: string[];
  default_mode: string | null;
  default_launch_args: string[] | null;
  recipe_digest: string | null;
  failure: { host: string; date: string; message: string } | null;
}

export interface CompositeTierSpec {
  id: string;
  label: string;
  answerer: "rules";
  agents: "all" | string[];
  builtin: boolean;
  supported_agents: string[];
}

export interface AgentControlFailure {
  host: string;
  date: string;
  message: string;
}

export interface AgentControlsAgent {
  harness: string;
  customized: boolean;
  allow_terminals?: boolean;
  supports_composite: boolean;
  composite_relabel_only: boolean;
  known_modes: { value: string; label: string }[];
  entries: EffectivePermissionEntry[];
  model_map?: Record<string, string>;
  model_customized?: boolean;
  model_failures?: Record<string, AgentControlFailure>;
  /** Vendor rule text this agent passes through at launch, if any. */
  official_rules?: OfficialRulesKind | null;
}

export type OfficialRulesKind = "claude_auto_mode" | "codex_auto_review";

export const CLAUDE_AUTO_MODE_LISTS = ["environment", "allow", "soft_deny", "hard_deny"] as const;
export type ClaudeAutoModeList = (typeof CLAUDE_AUTO_MODE_LISTS)[number];

export interface OfficialRules {
  auto_mode?: Partial<Record<ClaudeAutoModeList, string[]>>;
  auto_review_policy?: string;
}

export interface AgentControlsDocument {
  version: 1;
  tiers?: Record<
    string,
    {
      label?: string;
      answerer?: "rules";
      agents?: "all" | string[];
    }
  >;
  agents?: Record<
    string,
    {
      allow_terminals?: boolean;
      permission?: {
        entries?: Record<
          string,
          {
            native?: { mode?: string; launch_args?: string[] };
            base?: string;
          }
        >;
        hidden?: string[];
      };
      model?: {
        map?: Record<string, string>;
      };
      official?: OfficialRules;
    }
  >;
  failures?: Record<string, Record<string, AgentControlFailure>>;
}

export interface AgentControlsSnapshot {
  version: 1;
  unreadable: boolean;
  warnings: string[];
  document: AgentControlsDocument;
  tiers: Record<string, CompositeTierSpec>;
  agents: Record<string, AgentControlsAgent>;
  provider_aliases?: Record<string, string[]>;
}

export interface EffectivePermissionOption {
  value: string;
  label: string;
  description?: string;
  concept?: string;
  liveSwitch?: boolean;
  marks?: readonly string[];
  source?: "builtin" | "custom" | "composite";
}

export const AGY_FALLBACK_OMNI_AUTO_OPTION: EffectivePermissionOption = {
  value: "omni-auto",
  label: "Omni auto",
  description: "Uses Accept edits with Omnigent severe-risk rules answering prompts",
  concept: "omni-automatic",
  liveSwitch: true,
  marks: [],
  source: "composite",
};

function isAgentControlsSnapshot(data: unknown): data is AgentControlsSnapshot {
  if (!data || typeof data !== "object") return false;
  const obj = data as Record<string, unknown>;
  return (
    typeof obj.version === "number" &&
    typeof obj.unreadable === "boolean" &&
    Array.isArray(obj.warnings) &&
    obj.document !== null &&
    typeof obj.document === "object" &&
    obj.tiers !== null &&
    typeof obj.tiers === "object" &&
    obj.agents !== null &&
    typeof obj.agents === "object"
  );
}

export async function fetchAgentControls(): Promise<AgentControlsSnapshot | null> {
  const response = await authenticatedFetch("/v1/agent-controls", {
    method: "GET",
    cache: "no-store",
  });
  if (response.status === 404 || response.status === 405 || response.status === 501) {
    return null;
  }
  if (!response.ok) {
    throw new Error(`Failed to load agent controls (HTTP ${response.status})`);
  }
  const data: unknown = await response.json();
  if (!isAgentControlsSnapshot(data)) {
    throw new Error("Invalid agent controls response payload");
  }
  return data;
}

export function useAgentControls() {
  return useQuery({
    queryKey: AGENT_CONTROLS_QUERY_KEY,
    queryFn: fetchAgentControls,
    staleTime: 30_000,
    retry: false,
  });
}

async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const payload = (await response.json()) as { detail?: unknown; message?: unknown };
    if (typeof payload.detail === "string" && payload.detail) return payload.detail;
    if (typeof payload.message === "string" && payload.message) return payload.message;
  } catch {
    // Fall back to status text.
  }
  return `Save failed (HTTP ${response.status})`;
}

export async function saveAgentControls(document: AgentControlsDocument): Promise<void> {
  const response = await authenticatedFetch("/v1/me/preferences/agent_controls", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value: document }),
  });
  if (!response.ok) {
    throw new Error(await parseErrorDetail(response));
  }
}

export async function resetAgentControls(): Promise<void> {
  const response = await authenticatedFetch("/v1/me/preferences/agent_controls", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value: null }),
  });
  if (!response.ok) {
    throw new Error(await parseErrorDetail(response));
  }
}

export function useAgentControlsMutations() {
  const queryClient = useQueryClient();
  const invalidate = () => queryClient.invalidateQueries({ queryKey: AGENT_CONTROLS_QUERY_KEY });
  return {
    save: async (document: AgentControlsDocument) => {
      await saveAgentControls(document);
      await invalidate();
    },
    reset: async () => {
      await resetAgentControls();
      await invalidate();
    },
  };
}

export function mappedModelForHarness(
  snapshot: AgentControlsSnapshot | null | undefined,
  harness: string | null | undefined,
  model: string | null | undefined,
): string | null {
  if (!model) return null;
  if (!harness || !snapshot?.agents) return model;
  const canonical = canonicalNativeHarness(harness);
  const map = snapshot.agents[harness]?.model_map ?? snapshot.agents[canonical]?.model_map;
  const mapped = map?.[model];
  return typeof mapped === "string" && mapped.trim() ? mapped : model;
}

function equivalentIdsForModel(
  model: string,
  providerAliases?: Readonly<Record<string, readonly string[]>> | null,
): string[] {
  if (!providerAliases) return [model];
  const { provider, model: name } = splitModelId(model);
  if (!provider || !(provider in providerAliases)) return [model];
  const others = providerAliases[provider].filter((entry) => entry !== provider).sort();
  return [model, ...others.map((other) => `${other}/${name}`)];
}

export function isPiCatalogHarness(harness: string | null | undefined): boolean {
  if (!harness) return false;
  const canonical = canonicalNativeHarness(harness.trim().toLowerCase());
  return canonical === "pi" || canonical === "pi-native";
}

export function isAgAcpCatalogHarness(harness: string | null | undefined): boolean {
  if (!harness) return false;
  const normalized = harness.trim().toLowerCase();
  return normalized === "ag-acp" || normalized === "acp:ag-acp";
}

function matchPiCatalogRow<T extends { id?: string | null; model?: string | null }>(
  rows: readonly T[],
  model: string,
): T | undefined {
  if (!model) return undefined;
  const piRows: NativeModelOption[] = [];
  const originals = new Map<NativeModelOption, T>();
  for (const row of rows) {
    if (typeof row.id !== "string" || !row.id) continue;
    const option: NativeModelOption = {
      id: row.id,
      ...(typeof row.model === "string" ? { model: row.model } : {}),
    };
    piRows.push(option);
    originals.set(option, row);
  }
  const matched = findPiModelRow(piRows, model);
  return matched ? originals.get(matched) : undefined;
}

function findLegacyCatalogRow<T extends { id?: string | null; model?: string | null }>(
  rows: readonly T[],
  candidate: string,
  providerAliases?: Readonly<Record<string, readonly string[]>> | null,
): T | undefined {
  for (const id of equivalentIdsForModel(candidate, providerAliases)) {
    const match = rows.find((row) => row.id === id || row.model === id);
    if (match !== undefined) return match;
  }
  return undefined;
}

function findCatalogRow<T extends { id?: string | null; model?: string | null }>(
  rows: readonly T[],
  candidate: string,
  providerAliases?: Readonly<Record<string, readonly string[]>> | null,
  harness?: string | null,
): T | undefined {
  if (isPiCatalogHarness(harness)) {
    for (const id of equivalentIdsForModel(candidate, providerAliases)) {
      const match = matchPiCatalogRow(rows, id);
      if (match !== undefined) return match;
    }
    return undefined;
  }
  if (isAgAcpCatalogHarness(harness)) {
    return rows.find((row) => row.id === candidate);
  }
  return findLegacyCatalogRow(rows, candidate, providerAliases);
}

export function effectiveCatalogModelRow<T extends { id?: string | null; model?: string | null }>(
  rows: readonly T[],
  snapshot: AgentControlsSnapshot | null | undefined,
  harness: string | null | undefined,
  model: string | null | undefined,
): T | undefined {
  if (!model) return undefined;
  const target = mappedModelForHarness(snapshot, harness, model) ?? model;
  return findCatalogRow(rows, target, snapshot?.provider_aliases, harness);
}

export function effectiveCatalogModelFor(
  rows: readonly { id?: string | null; model?: string | null }[],
  snapshot: AgentControlsSnapshot | null | undefined,
  harness: string | null | undefined,
  model: string | null | undefined,
): string {
  if (!model) return "";
  const target = mappedModelForHarness(snapshot, harness, model) ?? model;
  const matched = findCatalogRow(rows, target, snapshot?.provider_aliases, harness);
  if (matched !== undefined) {
    return matched.id ?? matched.model ?? target;
  }
  return target;
}

export function isCatalogModelAvailable(
  rows: readonly { id?: string | null; model?: string | null }[],
  snapshot: AgentControlsSnapshot | null | undefined,
  harness: string | null | undefined,
  model: string | null | undefined,
): boolean {
  if (!model) return false;
  const target = mappedModelForHarness(snapshot, harness, model) ?? model;
  if (target === model) {
    return rows.some((row) => row.id === model);
  }
  if (isPiCatalogHarness(harness)) {
    return equivalentIdsForModel(target, snapshot?.provider_aliases).some((id) =>
      rows.some((row) => row.id === id),
    );
  }
  if (isAgAcpCatalogHarness(harness)) {
    return rows.some((row) => row.id === target);
  }
  return findLegacyCatalogRow(rows, target, snapshot?.provider_aliases) !== undefined;
}

const PI_SERVER_BUILTIN_LABELS: Record<string, string> = {
  plan: "Plan",
  auto: "Omni auto",
  full: "Full access",
};

export function effectivePermissionOptions(
  harness: string | null | undefined,
  snapshot: AgentControlsSnapshot | null | undefined,
  fallbackOptions: readonly EffectivePermissionOption[],
  context: "create" | "default" = "create",
): EffectivePermissionOption[] {
  if (!harness) return [...fallbackOptions];
  const canonical = canonicalNativeHarness(harness);
  const agent = snapshot?.agents?.[canonical] ?? snapshot?.agents?.[harness];
  if (agent && agent.entries.length > 0) {
    const isPi = canonical === "pi" || canonical === "pi-native";
    const piLocalizedById = isPi
      ? new Map(PI_PERMISSION_TIERS.map((tier) => [tier.value, tier]))
      : null;
    return agent.entries
      .filter((entry) => !entry.hidden && entry.contexts.includes(context))
      .map((entry) => {
        const localizedPi =
          entry.source === "builtin" && PI_SERVER_BUILTIN_LABELS[entry.id] === entry.label
            ? piLocalizedById?.get(entry.id)
            : null;
        return {
          value: entry.id,
          label: localizedPi ? localizedPi.label : entry.label,
          description: localizedPi ? localizedPi.description : entry.description,
          concept: entry.concept,
          liveSwitch: entry.live_switch,
          marks: entry.marks,
          source: entry.source,
        };
      });
  }
  if (canonical === "pi" || canonical === "pi-native") {
    return PI_PERMISSION_TIERS.map((option) => ({
      value: option.value,
      label: option.label,
      description: option.description,
      concept:
        option.value === "auto" ? "omni-automatic" : permissionModeConcept(canonical, option.value),
      liveSwitch: true,
    }));
  }
  if (canonical === "antigravity-native") {
    // Old servers without GET /v1/agent-controls cannot apply omni-auto; keep their exact options.
    if (fallbackOptions.length > 0) {
      return fallbackOptions.map((option) => ({
        ...option,
        concept: option.concept ?? permissionModeConcept(canonical, option.value),
      }));
    }
    return AGY_NATIVE_PERMISSION_TIERS.map((option) => ({
      value: option.value,
      label: option.label,
      description: option.description,
      concept: permissionModeConcept(canonical, option.value),
      liveSwitch: true,
    }));
  }
  return [...fallbackOptions];
}

export function sessionActivePermissionEntry(
  session:
    | {
        permissionEntry?: string | null;
        labels?: Record<string, string | null> | null;
      }
    | null
    | undefined,
): string | null {
  if (!session) return null;
  if (typeof session.permissionEntry === "string" && session.permissionEntry) {
    return session.permissionEntry;
  }
  const raw = session.labels?.["omnigent.permission.entry"];
  if (typeof raw !== "string" || !raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      parsed &&
      typeof parsed === "object" &&
      "tier" in parsed &&
      typeof (parsed as { tier?: unknown }).tier === "string" &&
      (parsed as { tier: string }).tier
    ) {
      return (parsed as { tier: string }).tier;
    }
  } catch {
    return null;
  }
  return null;
}

export function agentAllowTerminals(
  harness: string | null | undefined,
  snapshot: AgentControlsSnapshot | null | undefined,
): boolean {
  if (!harness || !snapshot || snapshot.unreadable) return true;
  const canonical = harness.startsWith("acp:") ? harness : canonicalNativeHarness(harness);
  const agentEntry = snapshot.agents?.[canonical] ?? snapshot.agents?.[harness];
  if (typeof agentEntry?.allow_terminals === "boolean") {
    return agentEntry.allow_terminals;
  }
  const docEntry = snapshot.document?.agents?.[canonical] ?? snapshot.document?.agents?.[harness];
  return docEntry?.allow_terminals !== false;
}

const MODEL_OVERRIDE_MAX_LEN = 256;
// eslint-disable-next-line no-control-regex
const UNSAFE_MODEL_RE = /[\s\x00-\x1f\x7f;|&$`"'<>()\\!*?~#]/;

export function validateModelIdValue(raw: string): { ok: true; value: string } | { ok: false } {
  const trimmed = raw.trim();
  if (
    !trimmed ||
    trimmed.length > MODEL_OVERRIDE_MAX_LEN ||
    trimmed.startsWith("-") ||
    UNSAFE_MODEL_RE.test(trimmed)
  ) {
    return { ok: false };
  }
  return { ok: true, value: trimmed };
}

function cleanOfficialRules(rules: OfficialRules | undefined): OfficialRules | undefined {
  if (!rules) return undefined;
  const next: OfficialRules = {};
  const autoMode: Partial<Record<ClaudeAutoModeList, string[]>> = {};
  for (const name of CLAUDE_AUTO_MODE_LISTS) {
    const entries = (rules.auto_mode?.[name] ?? []).map((entry) => entry.trim()).filter(Boolean);
    if (entries.length > 0) autoMode[name] = [...new Set(entries)];
  }
  if (Object.keys(autoMode).length > 0) next.auto_mode = autoMode;
  const policy = rules.auto_review_policy?.trim();
  if (policy) next.auto_review_policy = policy;
  return Object.keys(next).length > 0 ? next : undefined;
}

export function cleanAgentControlsDocument(doc: AgentControlsDocument): AgentControlsDocument {
  const next: AgentControlsDocument = { version: 1 };
  if (doc.tiers && Object.keys(doc.tiers).length > 0) {
    next.tiers = { ...doc.tiers };
  }
  if (doc.agents) {
    const cleanedAgents: NonNullable<AgentControlsDocument["agents"]> = {};
    for (const [harness, cfg] of Object.entries(doc.agents)) {
      if (!cfg) continue;
      const cleanedAgent: NonNullable<AgentControlsDocument["agents"]>[string] = {};
      if (cfg.allow_terminals === false) {
        cleanedAgent.allow_terminals = false;
      }
      const perm = cfg.permission;
      if (perm) {
        const entries = perm.entries ? { ...perm.entries } : undefined;
        const hidden = perm.hidden?.length ? [...perm.hidden] : undefined;
        if ((entries && Object.keys(entries).length > 0) || hidden) {
          cleanedAgent.permission = {
            ...(entries && Object.keys(entries).length > 0 ? { entries } : {}),
            ...(hidden ? { hidden } : {}),
          };
        }
      }
      const rawMap = cfg.model?.map;
      if (rawMap) {
        const cleanMap: Record<string, string> = {};
        for (const [rawReq, rawTarget] of Object.entries(rawMap)) {
          const req = validateModelIdValue(rawReq);
          const target = validateModelIdValue(rawTarget);
          if (req.ok && target.ok && req.value !== target.value) {
            cleanMap[req.value] = target.value;
          }
        }
        if (Object.keys(cleanMap).length > 0) {
          cleanedAgent.model = { map: cleanMap };
        }
      }
      const official = cleanOfficialRules(cfg.official);
      if (official) {
        cleanedAgent.official = official;
      }
      if (Object.keys(cleanedAgent).length > 0) {
        cleanedAgents[harness] = cleanedAgent;
      }
    }
    if (Object.keys(cleanedAgents).length > 0) {
      next.agents = cleanedAgents;
    }
  }
  if (doc.failures && Object.keys(doc.failures).length > 0) {
    const cleanedFailures: NonNullable<AgentControlsDocument["failures"]> = {};
    for (const [harness, entryMap] of Object.entries(doc.failures)) {
      const modelMap = next.agents?.[harness]?.model?.map ?? {};
      const keptEntries = Object.fromEntries(
        Object.entries(entryMap).filter(([entryId]) =>
          entryId.startsWith("model:") ? entryId.slice("model:".length) in modelMap : true,
        ),
      );
      if (Object.keys(keptEntries).length > 0) {
        cleanedFailures[harness] = keptEntries;
      }
    }
    if (Object.keys(cleanedFailures).length > 0) {
      next.failures = cleanedFailures;
    }
  }
  return next;
}
