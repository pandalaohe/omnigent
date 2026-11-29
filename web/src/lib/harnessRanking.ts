import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { isSdkAgent, sortAgentsForDisplay } from "@/lib/agentGrouping";
import { agentPresentOnHost } from "@/lib/agentSettings";
import { harnessReadinessOnHost, type HarnessReadinessReason } from "@/lib/harnessSetup";
import {
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForHarness,
} from "@/lib/nativeCodingAgents";

export const MAX_TOP_HOST_AGENTS = 6;

export interface RankHostPickerInput {
  /** Single-agent entries: native harnesses, ACP harnesses, and standalone SDK products. */
  primaryEntries: readonly AvailableAgent[];
  /** Built-in multi-agent / composed entries (e.g. Debby, Polly, and upstream additions). */
  multiAgentEntries: readonly AvailableAgent[];
  /** Selected host whose installed readiness drives filtering and ordering. */
  host: Host | null | undefined;
  /** All known hosts, used to resolve member/lead host readiness for saved agents. */
  hosts?: readonly Host[];
  /** Lead host overrides for saved (`ca_`) agents. */
  leadHostByAgentId?: ReadonlyMap<string, string | null>;
  /** Whether the execution target is a managed sandbox rather than a connected host. */
  sandboxSelected?: boolean;
  /** Per-agent blocked reasons (e.g. sandbox-unsupported agents). */
  blockedReasons?: ReadonlyMap<string, string>;
  /** Host's default agent id (project-host default or Settings per-host default). */
  defaultAgentId?: string | null;
  /** Unified per-user most-recent-first launched entry ids / harnesses. */
  recentPickerEntries?: readonly string[];
  /** Legacy native / ACP recent harness ids. */
  recentHarnesses?: readonly string[];
  /** Legacy standalone SDK recent harness ids. */
  recentSdkHarnesses?: readonly string[];
  /** Legacy composed / saved agent recent ids. */
  recentAgentIds?: readonly string[];
  /** Optional unix-second last-used timestamps from calling_last for the selected host. */
  callingLastAtByAgentId?: ReadonlyMap<string, number>;
  /** When true, omit not-installed / unconfigured entries unless currently selected. */
  hideUnconfigured?: boolean;
  /** Per-entry hides from Settings › Appearance (the selected entry stays visible). */
  hiddenAgentNames?: ReadonlySet<string>;
  /** Currently selected agent id in the composer. */
  selectedId?: string | null;
}

export interface RankedHostPicker {
  /** Up to 6 installed agents for this host: default first, then most recent use. */
  top: AvailableAgent[];
  /** Installed agents outside top 6 plus installed secondary AG variants (collapsed by default). */
  foldedInstalled: AvailableAgent[];
  /** Installed agents needing auth/repair or unconfirmed readiness (collapsed, before not-installed). */
  foldedNeedsSetup: AvailableAgent[];
  /** Agents not installed on this host (collapsed by default, ordered strictly last). */
  foldedNotInstalled: AvailableAgent[];
  /** Installed multi-agent entries shown in their own short section last. */
  multiAgent: AvailableAgent[];
  /** Visible status badge per folded unavailable/unconfirmed agent id. */
  statusLabels: ReadonlyMap<string, string>;
  /** Explicit distinguishing label per agent id when secondary AG variants fold beside ag-acp. */
  displayLabels: ReadonlyMap<string, string>;
  /** Whether per-entry hides removed at least one offered row from this host's list. */
  hidOffered: boolean;
}

function isStockAgent(agent: Pick<AvailableAgent, "id" | "mine">): boolean {
  return !agent.mine && !agent.id.startsWith("ca_");
}

function isNativeAgEntry(agent: Pick<AvailableAgent, "id" | "name" | "harness" | "mine">): boolean {
  return (
    isStockAgent(agent) &&
    (agent.harness === "antigravity-native" || agent.name === "antigravity-native-ui")
  );
}

function isGenericAcpAgEntry(
  agent: Pick<AvailableAgent, "id" | "name" | "harness" | "mine">,
): boolean {
  return isStockAgent(agent) && (agent.harness === "acp:ag" || agent.name === "acp:ag");
}

function isSdkAgEntry(
  agent: Pick<
    AvailableAgent,
    "id" | "name" | "harness" | "mine" | "builtin" | "product_of" | "integration_mode"
  >,
): boolean {
  return isStockAgent(agent) && isSdkAgent(agent) && agent.harness === "antigravity";
}

function isSecondaryAgEntry(agent: AvailableAgent): boolean {
  return isNativeAgEntry(agent) || isGenericAcpAgEntry(agent) || isSdkAgEntry(agent);
}

function agDistinguishingLabel(agent: AvailableAgent): string | null {
  if (isNativeAgEntry(agent)) return "AG (Native)";
  if (isGenericAcpAgEntry(agent)) return "AG (acp:ag)";
  if (isSdkAgEntry(agent)) return "AG (SDK)";
  return null;
}

function needsSetupStatusLabel(reason: HarnessReadinessReason): string {
  if (reason === "needs-auth") return "Needs auth";
  if (reason === "version-too-low") return "Outdated";
  if (reason === "tmux-unavailable") return "Needs tmux";
  return "Needs setup";
}

interface EntryHostStatus {
  kind: "installed" | "needs-setup" | "unconfirmed" | "not-installed";
  statusLabel: string | null;
}

function resolveEntryHostStatus(
  entry: AvailableAgent,
  host: Host | null | undefined,
  options: {
    hosts?: readonly Host[];
    leadHostByAgentId?: ReadonlyMap<string, string | null>;
    sandboxSelected: boolean;
    blockedReasons?: ReadonlyMap<string, string>;
  },
): EntryHostStatus {
  const { hosts, leadHostByAgentId, sandboxSelected, blockedReasons } = options;
  if (blockedReasons?.has(entry.id)) {
    return { kind: "not-installed", statusLabel: "Unavailable" };
  }
  if (sandboxSelected) {
    if (entry.id.startsWith("ca_")) {
      return { kind: "not-installed", statusLabel: "Unavailable" };
    }
    return { kind: "installed", statusLabel: null };
  }
  const leadHostId = entry.id.startsWith("ca_") ? leadHostByAgentId?.get(entry.id) : null;
  const leadHost =
    leadHostId != null && leadHostId !== host?.host_id
      ? hosts?.find((candidate) => candidate.host_id === leadHostId)
      : undefined;
  const readinessHost = leadHost ?? host ?? undefined;
  if (!readinessHost) {
    return { kind: "installed", statusLabel: null };
  }
  if (entry.id.startsWith("ca_") && !entry.harness) {
    return { kind: "installed", statusLabel: null };
  }
  const classifyHarnessOnHost = (harness: string, targetHost: Host): EntryHostStatus => {
    const readiness = harnessReadinessOnHost(harness, targetHost);
    if (readiness.reason === "platform-unsupported") {
      return { kind: "not-installed", statusLabel: "Not on Windows" };
    }
    // Offline hosts only establish presence/absence for harnesses present in
    // their last reported map; omitted keys stay unconfirmed rather than Not installed.
    if (
      readiness.reason === "host-unavailable" &&
      !Object.hasOwn(targetHost.configured_harnesses ?? {}, harness)
    ) {
      return { kind: "unconfirmed", statusLabel: "Status unknown" };
    }
    if (!agentPresentOnHost(harness, targetHost)) {
      return { kind: "not-installed", statusLabel: "Not installed" };
    }
    if (!readiness.selectable && readiness.fallbackRelevant) {
      return { kind: "needs-setup", statusLabel: needsSetupStatusLabel(readiness.reason) };
    }
    if (readiness.reason === "readiness-unknown") {
      return { kind: "unconfirmed", statusLabel: "Status unknown" };
    }
    return { kind: "installed", statusLabel: null };
  };
  if (entry.members && entry.members.length > 0) {
    let anyPlatformUnsupported = false;
    let anyNotInstalled = false;
    let anyUnconfirmed = false;
    let firstNeedsSetupLabel: string | null = null;
    for (const member of entry.members) {
      const memberHost = member.host_id
        ? (hosts?.find((candidate) => candidate.host_id === member.host_id) ?? readinessHost)
        : readinessHost;
      if (!member.harness) {
        anyNotInstalled = true;
        continue;
      }
      const memberStatus = classifyHarnessOnHost(member.harness, memberHost);
      if (memberStatus.kind === "not-installed") {
        anyNotInstalled = true;
        if (memberStatus.statusLabel === "Not on Windows") anyPlatformUnsupported = true;
      } else if (memberStatus.kind === "needs-setup" && firstNeedsSetupLabel === null) {
        firstNeedsSetupLabel = memberStatus.statusLabel;
      } else if (memberStatus.kind === "unconfirmed") {
        anyUnconfirmed = true;
      }
    }
    if (anyNotInstalled) {
      return {
        kind: "not-installed",
        statusLabel: anyPlatformUnsupported ? "Not on Windows" : "Not installed",
      };
    }
    if (firstNeedsSetupLabel !== null) {
      return { kind: "needs-setup", statusLabel: firstNeedsSetupLabel };
    }
    if (anyUnconfirmed) {
      return { kind: "unconfirmed", statusLabel: "Status unknown" };
    }
    return { kind: "installed", statusLabel: null };
  }
  if (!entry.harness) {
    return { kind: "not-installed", statusLabel: "Not installed" };
  }
  return classifyHarnessOnHost(entry.harness, readinessHost);
}

function recencyRank(
  entry: AvailableAgent,
  recentPickerEntries: readonly string[],
  recentHarnesses: readonly string[],
  recentSdkHarnesses: readonly string[],
  recentAgentIds: readonly string[],
  callingLastAtByAgentId?: ReadonlyMap<string, number>,
): [tier: number, value: number] {
  const sdk = isSdkAgent(entry);
  const native = !sdk ? nativeCodingAgentForAvailableAgent(entry) : undefined;

  const unifiedIndex = recentPickerEntries.findIndex((stored) => {
    if (stored === entry.id) return true;
    if (entry.harness && stored === entry.harness) return true;
    if (native && nativeCodingAgentForHarness(stored)?.key === native.key) return true;
    return false;
  });
  if (unifiedIndex >= 0) return [0, unifiedIndex];

  // Server-recorded launch timestamps are comparable across native, ACP, and SDK entries,
  // so prefer them ahead of separate legacy list positions during upgrades.
  const lastAt = callingLastAtByAgentId?.get(entry.id);
  if (lastAt !== undefined && lastAt > 0) return [1, -lastAt];

  if (sdk) {
    const sdkIndex = recentSdkHarnesses.findIndex(
      (stored) => stored === entry.id || (entry.harness != null && stored === entry.harness),
    );
    if (sdkIndex >= 0) return [2, sdkIndex];
  } else {
    const harnessIndex = recentHarnesses.findIndex((stored) =>
      native
        ? nativeCodingAgentForHarness(stored)?.key === native.key || stored === native.key
        : entry.harness != null && stored === entry.harness,
    );
    if (harnessIndex >= 0) return [2, harnessIndex];
    const agentIndex = recentAgentIds.indexOf(entry.id);
    if (agentIndex >= 0) return [2, recentHarnesses.length + agentIndex];
  }

  return [3, 0];
}

function compareRecency(
  first: AvailableAgent,
  second: AvailableAgent,
  defaultAgentId: string | null | undefined,
  canonicalRank: ReadonlyMap<string, number>,
  recentPickerEntries: readonly string[],
  recentHarnesses: readonly string[],
  recentSdkHarnesses: readonly string[],
  recentAgentIds: readonly string[],
  callingLastAtByAgentId?: ReadonlyMap<string, number>,
): number {
  const firstDefault = defaultAgentId != null && first.id === defaultAgentId ? 0 : 1;
  const secondDefault = defaultAgentId != null && second.id === defaultAgentId ? 0 : 1;
  if (firstDefault !== secondDefault) return firstDefault - secondDefault;

  const [firstTier, firstValue] = recencyRank(
    first,
    recentPickerEntries,
    recentHarnesses,
    recentSdkHarnesses,
    recentAgentIds,
    callingLastAtByAgentId,
  );
  const [secondTier, secondValue] = recencyRank(
    second,
    recentPickerEntries,
    recentHarnesses,
    recentSdkHarnesses,
    recentAgentIds,
    callingLastAtByAgentId,
  );
  if (firstTier !== secondTier) return firstTier - secondTier;
  if (firstValue !== secondValue) return firstValue - secondValue;

  return (canonicalRank.get(first.id) ?? 0) - (canonicalRank.get(second.id) ?? 0);
}

/**
 * Rank and fold the New Chat agent picker for one selected host:
 *
 * 1. Top list: agents installed on *host* (native, ACP, and standalone SDK
 *    together, with no Harnesses/SDK split), host default first, then most
 *    recently used, capped at {@link MAX_TOP_HOST_AGENTS} (fewer when fewer are
 *    installed). AG appears at most once (`ag-acp` preferred; `antigravity-native-ui`
 *    and generic `acp:ag` fold with distinct labels).
 * 2. Folded section: installed overflow beyond 6 + secondary AG variants first,
 *    then installed agents needing setup, then agents not installed on *host*
 *    ordered last and visibly labelled ("Not installed" / "Not on Windows").
 * 3. Multi-agent section: installed composed built-ins (Debby, Polly, and any
 *    upstream additions) shown last in their own short section; uninstalled
 *    multi-agents fold into the not-installed group.
 */
export function rankHostPickerEntries({
  primaryEntries,
  multiAgentEntries,
  host,
  hosts,
  leadHostByAgentId,
  sandboxSelected = false,
  blockedReasons,
  defaultAgentId = null,
  recentPickerEntries = [],
  recentHarnesses = [],
  recentSdkHarnesses = [],
  recentAgentIds = [],
  callingLastAtByAgentId,
  hideUnconfigured = false,
  hiddenAgentNames,
  selectedId = null,
}: RankHostPickerInput): RankedHostPicker {
  const canonicalPrimary = sortAgentsForDisplay(primaryEntries);
  const canonicalMulti = sortAgentsForDisplay(multiAgentEntries);
  const canonicalRank = new Map<string, number>();
  [...canonicalPrimary, ...canonicalMulti].forEach((entry, index) => {
    canonicalRank.set(entry.id, index);
  });

  const statusLabels = new Map<string, string>();
  const displayLabels = new Map<string, string>();
  const statusOptions = { hosts, leadHostByAgentId, sandboxSelected, blockedReasons };
  let hidOffered = false;
  const isHidden = (entry: AvailableAgent): boolean =>
    entry.id !== selectedId && Boolean(hiddenAgentNames?.has(entry.name));

  const installedPrimary: AvailableAgent[] = [];
  let selectedUnconfirmedPrimary: AvailableAgent | null = null;
  const foldedSecondaryAgInstalled: AvailableAgent[] = [];
  const foldedNeedsSetup: AvailableAgent[] = [];
  const foldedNotInstalled: AvailableAgent[] = [];

  for (const entry of canonicalPrimary) {
    const status = resolveEntryHostStatus(entry, host, statusOptions);
    const offered =
      status.kind === "installed" ||
      status.kind === "unconfirmed" ||
      !hideUnconfigured ||
      entry.id === selectedId;
    if (isHidden(entry)) {
      if (offered) hidOffered = true;
      continue;
    }

    const label = agDistinguishingLabel(entry);
    if (label !== null) displayLabels.set(entry.id, label);

    if (status.kind === "not-installed") {
      if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
      if (!hideUnconfigured || entry.id === selectedId) foldedNotInstalled.push(entry);
      continue;
    }
    if (status.kind === "needs-setup") {
      if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
      if (!hideUnconfigured || entry.id === selectedId) foldedNeedsSetup.push(entry);
      continue;
    }
    if (isSecondaryAgEntry(entry)) {
      if (status.kind === "unconfirmed") {
        if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
        foldedNeedsSetup.push(entry);
      } else {
        foldedSecondaryAgInstalled.push(entry);
      }
      continue;
    }
    if (status.kind === "unconfirmed") {
      // Keep only the currently selected non-secondary entry visible while host
      // readiness is unknown without consuming one of the confirmed top-6 slots.
      if (entry.id === selectedId) {
        selectedUnconfirmedPrimary = entry;
      } else {
        if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
        foldedNeedsSetup.push(entry);
      }
      continue;
    }
    installedPrimary.push(entry);
  }

  const sortCandidates = (entries: readonly AvailableAgent[]): AvailableAgent[] =>
    [...entries].sort((first, second) =>
      compareRecency(
        first,
        second,
        defaultAgentId,
        canonicalRank,
        recentPickerEntries,
        recentHarnesses,
        recentSdkHarnesses,
        recentAgentIds,
        callingLastAtByAgentId,
      ),
    );

  const rankedPrimary = sortCandidates(installedPrimary);
  const top = [
    ...rankedPrimary.slice(0, MAX_TOP_HOST_AGENTS),
    ...(selectedUnconfirmedPrimary ? [selectedUnconfirmedPrimary] : []),
  ];
  const foldedInstalled = [
    ...rankedPrimary.slice(MAX_TOP_HOST_AGENTS),
    ...foldedSecondaryAgInstalled,
  ];

  const multiAgentInstalled: AvailableAgent[] = [];
  for (const entry of canonicalMulti) {
    const status = resolveEntryHostStatus(entry, host, statusOptions);
    const offered =
      status.kind === "installed" ||
      status.kind === "unconfirmed" ||
      !hideUnconfigured ||
      entry.id === selectedId;
    if (isHidden(entry)) {
      if (offered) hidOffered = true;
      continue;
    }

    if (status.kind === "not-installed") {
      if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
      if (!hideUnconfigured || entry.id === selectedId) foldedNotInstalled.push(entry);
    } else if (status.kind === "needs-setup") {
      if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
      if (!hideUnconfigured || entry.id === selectedId) foldedNeedsSetup.push(entry);
    } else if (status.kind === "unconfirmed") {
      if (entry.id === selectedId) {
        multiAgentInstalled.push(entry);
      } else {
        if (status.statusLabel !== null) statusLabels.set(entry.id, status.statusLabel);
        foldedNeedsSetup.push(entry);
      }
    } else {
      multiAgentInstalled.push(entry);
    }
  }

  const multiAgent = sortCandidates(multiAgentInstalled);

  return {
    top,
    foldedInstalled,
    foldedNeedsSetup,
    foldedNotInstalled,
    multiAgent,
    statusLabels,
    displayLabels,
    hidOffered,
  };
}
