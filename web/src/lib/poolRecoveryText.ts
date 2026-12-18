import { uiLanguage, type UiLanguage } from "./uiLanguage";

export const ROUTER_QUOTA_EXHAUSTED_CODE = "router_quota_exhausted";
export const ROUTER_UPSTREAM_BUSY_CODE = "router_upstream_busy";
export const ROUTER_REFUSED_CODE = "router_refused";

const QUOTA_REASONS = new Set(["quota_exhausted", "quota_cooldown", "quota_recheck", "quota_stop"]);

const QUOTA_MARKER_CODES = new Set([
  "exhausted",
  "quota_exhausted",
  "quota_cooldown",
  "quota_recheck",
  "quota_stop",
  "stop",
]);

const QUOTA_LINE_LABELS = [
  "quota used up for routing",
  "quota-triggered cooldown",
  "quota recovery awaiting a fresh reading",
  "quota reached its stop line",
];

export interface PoolRecoveryInput {
  pool?: string | null;
  clearsAt?: number | null;
  localTimeText?: string | null;
  recoveryAccount?: string | null;
  lang?: UiLanguage;
}

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

export function formatLocalRecoveryTime(epochSeconds: number): string {
  const date = new Date(epochSeconds * 1000);
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

function normalizePool(pool: unknown): string | null {
  if (typeof pool !== "string") return null;
  const trimmed = pool.trim();
  if (!trimmed) return null;
  if (!trimmed.includes(":") && trimmed.includes("/")) {
    const slash = trimmed.indexOf("/");
    const tail = trimmed.slice(slash + 1).trim();
    return tail || trimmed;
  }
  return trimmed;
}

const MAX_REPRESENTABLE_EPOCH = 1e11;

function isValidEpochSeconds(value: number): boolean {
  if (!Number.isFinite(value) || value <= 0 || value >= MAX_REPRESENTABLE_EPOCH) {
    return false;
  }
  return !Number.isNaN(new Date(value * 1000).getTime());
}

function parseTimestampValue(value: unknown): number | null {
  if (typeof value === "number") {
    return isValidEpochSeconds(value) ? value : null;
  }
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed === "-") return null;
  const asNum = Number(trimmed);
  if (Number.isFinite(asNum)) {
    return isValidEpochSeconds(asNum) ? asNum : null;
  }
  const normalized = trimmed.endsWith(" UTC") ? `${trimmed.slice(0, -4).trim()}Z` : trimmed;
  const ms = Date.parse(normalized);
  if (!Number.isFinite(ms)) return null;
  const secs = ms / 1000;
  return isValidEpochSeconds(secs) ? secs : null;
}

export function formatPoolQuotaRecoveryText({
  pool,
  clearsAt,
  localTimeText,
  recoveryAccount,
  lang = uiLanguage,
}: PoolRecoveryInput): string {
  const cleanPool = normalizePool(pool);
  const account = recoveryAccount?.trim() || null;
  const when =
    clearsAt != null && isValidEpochSeconds(clearsAt)
      ? formatLocalRecoveryTime(clearsAt)
      : localTimeText?.trim() || null;

  if (lang === "zh-CN") {
    const subject = cleanPool ? `${cleanPool} 池可用额度已用完` : "可用额度已用完";
    if (when) {
      return `${subject}，预计 ${when} 恢复${account ? `（${account}）` : ""}`;
    }
    return `${subject}，恢复时间暂未知`;
  }

  const subject = cleanPool ? `Pool ${cleanPool} quota is used up` : "Pool quota is used up";
  if (when) {
    return `${subject}; recovers ${when}${account ? ` (${account})` : ""}`;
  }
  return `${subject}; recovery time unavailable`;
}

const BACKEND_FORMATTED_RE =
  /^Pool\s+(?:(\S+?)\s+)?quota is used up;\s*(?:recovers\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})(?:\s+\((?:(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)(?:,\s*([^)]+))?|([^)]+))\))?|recovery time unavailable)\.?$/i;

const HTTP_WRAPPER_RE =
  /^(?:(?:ERROR:\s*)?unexpected status \d{3}(?: [A-Za-z][A-Za-z ]*)?:\s*|API Error:\s*\d{3}\s*:?\s*|(?:Error|ACP error|Internal error):\s*)/i;

const AGROUTER_POOL_RE =
  /^(?:ag|cx)router:\s*(?:[a-z0-9_-]+\/)?([a-z0-9._-]+)(?:\s*\(model\s+[^)]+\))?:\s*[^\n]*(?:quota|exhausted)/i;

const ANCHORED_ROUTER_PREFIX_RE = /^(?:ag|cx)router:\s*(?:[a-z0-9_-]+\/)?[a-z0-9._-]+/i;

const EARLIEST_RECOVERY_RE =
  /Earliest expected recovery:\s*(?:(\S+)\s+at\s+)?(.+?)\s*\(([^)]+?)\s*(?:UTC)?\)/i;

const ANCHORED_RELAY_MARKER_RE =
  /^\[codex-relay-refused:([^\s\]]+)(?:\s+clears_at=([^\s\]]+))?[^\]]*\]/i;

const LEGACY_AGROUTER_RE = /^agrouter:\s*no\s+ag\s+account\s+ready\b/i;

const ACP_STDERR_ENVELOPE_RE =
  /^(?:[^\n]*?;\s*)?[A-Za-z][A-Za-z0-9._-]*(?:\s+[A-Za-z0-9._-]+){0,2}\s+stderr:\s*([^\n]+)$/i;

const HARNESS_LOG_SUFFIX_RE = /\s*\(harness log:\s*[^)\n]+\)\s*$/i;

const DISQUALIFYING_NON_QUOTA_KIT_LABELS = [
  "authentication failed",
  "cli capability check failed",
  "temporarily on cooldown",
  "upstream unhealthy or busy",
  "admission lease lost before launch",
  "login required",
  "this route cannot serve the requested model",
  "no candidate serves this model",
  "no candidates configured",
  "profile preflight failed",
  "route is no longer configured",
  "preflight overall deadline exceeded",
  "requested candidate is not in this pool",
  "cli version incompatible",
];

function unwrapFailureBody(text: string): string {
  let body = text.trim();
  for (let i = 0; i < 4; i += 1) {
    if (body.startsWith("stream error: ")) {
      body = body.slice("stream error: ".length).trimStart();
      continue;
    }
    if (body.startsWith("[antigravity: ") && body.endsWith("]")) {
      body = body.slice("[antigravity: ".length, -1).trim();
      continue;
    }
    const wrapped = HTTP_WRAPPER_RE.exec(body);
    if (wrapped) {
      body = body.slice(wrapped[0].length).trimStart();
      continue;
    }
    break;
  }
  return body;
}

interface AnchoredQuotaMatch extends PoolRecoveryInput {
  hasNonQuotaReason: boolean;
}

function extractAnchoredCandidates(raw: string): string[] {
  const unwrapped = unwrapFailureBody(raw);
  if (!unwrapped) return [];
  const candidates = [unwrapped];
  const stderrMatch = ACP_STDERR_ENVELOPE_RE.exec(unwrapped);
  if (stderrMatch) {
    const stderrTail = stderrMatch[1].replace(HARNESS_LOG_SUFFIX_RE, "").trim();
    const parts = stderrTail
      .split(" | ")
      .map((part) => unwrapFailureBody(part))
      .filter((part) => part.length > 0);
    for (let i = 0; i < parts.length; i += 1) {
      const joined = parts.slice(i).join("\n");
      if (!candidates.includes(joined)) {
        candidates.push(joined);
      }
      if (parts[i] !== joined && !candidates.includes(parts[i])) {
        candidates.push(parts[i]);
      }
    }
  }
  return candidates;
}

function matchAnchoredQuotaCandidate(candidate: string): AnchoredQuotaMatch | null {
  const lowered = candidate.toLowerCase();
  const relayMatch = ANCHORED_RELAY_MARKER_RE.exec(candidate);
  const relayKind = relayMatch?.[1]?.trim().toLowerCase() ?? null;
  const hasDisqualifyingNonQuota = DISQUALIFYING_NON_QUOTA_KIT_LABELS.some((label) =>
    lowered.includes(label),
  );
  const afterMarker = relayMatch ? candidate.slice(relayMatch[0].length).trimStart() : candidate;
  const firstLineLower = afterMarker.split("\n", 1)[0].toLowerCase();
  const hasQuotaLabel = QUOTA_LINE_LABELS.some((label) => firstLineLower.includes(label));
  const hasAnchoredRouterPrefix = relayMatch != null || ANCHORED_ROUTER_PREFIX_RE.test(afterMarker);
  const isLegacyAg = LEGACY_AGROUTER_RE.test(candidate);
  const hasNonQuotaReason =
    hasDisqualifyingNonQuota ||
    (relayKind !== null && !QUOTA_MARKER_CODES.has(relayKind) && !hasQuotaLabel);
  const isRouterText =
    isLegacyAg ||
    (hasAnchoredRouterPrefix && hasQuotaLabel) ||
    (relayMatch != null &&
      (firstLineLower.includes("quota") || firstLineLower.includes("exhausted")));
  if (!isRouterText && !hasNonQuotaReason) {
    return null;
  }
  if (hasNonQuotaReason || !isRouterText) {
    return { hasNonQuotaReason: true };
  }

  const poolMatch = AGROUTER_POOL_RE.exec(afterMarker) ?? AGROUTER_POOL_RE.exec(candidate);
  const recoveryMatch = EARLIEST_RECOVERY_RE.exec(candidate);
  const clearsAt =
    (recoveryMatch ? parseTimestampValue(recoveryMatch[3]) : null) ??
    (relayMatch ? parseTimestampValue(relayMatch[2]) : null);

  return {
    pool: poolMatch?.[1] ?? null,
    clearsAt,
    localTimeText: recoveryMatch?.[2] ?? null,
    recoveryAccount: recoveryMatch?.[1] ?? null,
    hasNonQuotaReason: false,
  };
}

function extractJsonObject(text: string): Record<string, unknown> | null {
  const unwrapped = unwrapFailureBody(text);
  if (!unwrapped.startsWith("{")) return null;
  let depth = 0;
  let inString = false;
  let escaped = false;
  for (let i = 0; i < unwrapped.length; i += 1) {
    const ch = unwrapped[i];
    if (inString) {
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === '"') {
        inString = false;
      }
      continue;
    }
    if (ch === '"') {
      inString = true;
    } else if (ch === "{") {
      depth += 1;
    } else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        const tail = unwrapped.slice(i + 1).trim();
        if (tail && !tail.startsWith(", url: ")) {
          return null;
        }
        try {
          const parsed = JSON.parse(unwrapped.slice(0, i + 1));
          return parsed && typeof parsed === "object" && !Array.isArray(parsed)
            ? (parsed as Record<string, unknown>)
            : null;
        } catch {
          return null;
        }
      }
    }
  }
  return null;
}

export function sanitizeRouterRefusalMessage(
  raw: string | null | undefined,
  lang: UiLanguage = uiLanguage,
): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;

  const formattedMatch = BACKEND_FORMATTED_RE.exec(trimmed);
  if (formattedMatch) {
    const utcTime = formattedMatch[3] ? parseTimestampValue(formattedMatch[3]) : null;
    const account = formattedMatch[4] ?? formattedMatch[5] ?? null;
    return formatPoolQuotaRecoveryText({
      pool: formattedMatch[1] ?? null,
      clearsAt: utcTime,
      localTimeText: utcTime ? null : (formattedMatch[2] ?? null),
      recoveryAccount: account,
      lang,
    });
  }

  const parsed = extractJsonObject(trimmed);
  if (parsed) {
    const errorObj =
      parsed.error && typeof parsed.error === "object"
        ? (parsed.error as Record<string, unknown>)
        : parsed;
    const refusalObj =
      errorObj.refusal && typeof errorObj.refusal === "object"
        ? (errorObj.refusal as Record<string, unknown>)
        : null;
    const source = refusalObj ?? errorObj;
    const blockers = Array.isArray(source.blockers) ? source.blockers : [];
    const rawReason =
      typeof (refusalObj?.reason ?? source.reason) === "string"
        ? String(refusalObj?.reason ?? source.reason)
            .trim()
            .toLowerCase()
        : null;
    const rawCode = typeof errorObj.code === "string" ? errorObj.code.trim().toLowerCase() : null;
    const rawRelayCode =
      typeof errorObj.relay_code === "string" ? errorObj.relay_code.trim().toLowerCase() : null;
    const rawMsg = String(source.message ?? errorObj.message ?? "");
    const markerMatch = ANCHORED_RELAY_MARKER_RE.exec(unwrapFailureBody(rawMsg));
    const effectiveRelayCode = rawRelayCode ?? markerMatch?.[1]?.trim().toLowerCase() ?? null;

    if (
      effectiveRelayCode === "busy" ||
      (rawReason !== null && rawReason !== "mixed" && !QUOTA_REASONS.has(rawReason))
    ) {
      return null;
    }

    const msgLower = rawMsg.toLowerCase();
    if (DISQUALIFYING_NON_QUOTA_KIT_LABELS.some((label) => msgLower.includes(label))) {
      return null;
    }

    let msgMatch: AnchoredQuotaMatch | null = null;
    for (const candidate of extractAnchoredCandidates(rawMsg)) {
      const matched = matchAnchoredQuotaCandidate(candidate);
      if (matched !== null) {
        msgMatch = matched;
        break;
      }
    }
    if (msgMatch?.hasNonQuotaReason) {
      return null;
    }

    const blockerReasons = blockers
      .map((item) =>
        item && typeof item === "object"
          ? String((item as Record<string, unknown>).reason ?? "")
              .trim()
              .toLowerCase()
          : "",
      )
      .filter((reason) => reason !== "");
    const blockerHasNonQuota = blockerReasons.some((reason) => !QUOTA_REASONS.has(reason));
    if (blockerReasons.length > 0 && blockerHasNonQuota) {
      const onlyQuotaOrInactive = blockerReasons.every(
        (reason) =>
          QUOTA_REASONS.has(reason) ||
          reason === "disabled" ||
          reason === "excluded" ||
          reason === "unavailable" ||
          reason === "profile_unavailable",
      );
      if (!onlyQuotaOrInactive || !blockerReasons.some((reason) => QUOTA_REASONS.has(reason))) {
        return null;
      }
    }

    const blockerHasQuota = blockers.some((item) => {
      if (!item || typeof item !== "object") return false;
      const b = item as Record<string, unknown>;
      const br = String(b.reason ?? "")
        .trim()
        .toLowerCase();
      return (
        (Array.isArray(b.quota_windows) && b.quota_windows.length > 0) || QUOTA_REASONS.has(br)
      );
    });
    const hasRouterStructure =
      refusalObj !== null ||
      rawRelayCode !== null ||
      rawReason !== null ||
      (rawCode !== null && QUOTA_REASONS.has(rawCode)) ||
      blockers.length > 0 ||
      (Array.isArray(source.quota_windows) && source.quota_windows.length > 0) ||
      typeof source.earliest_candidate === "string" ||
      typeof source.clears_at_local === "string";
    const hasQuotaSignal =
      (rawReason !== null && QUOTA_REASONS.has(rawReason)) ||
      (rawCode !== null && QUOTA_REASONS.has(rawCode)) ||
      (effectiveRelayCode !== null && QUOTA_MARKER_CODES.has(effectiveRelayCode)) ||
      (Array.isArray(source.quota_windows) && source.quota_windows.length > 0) ||
      blockerHasQuota ||
      (msgMatch !== null && !msgMatch.hasNonQuotaReason) ||
      (hasRouterStructure &&
        effectiveRelayCode === null &&
        rawReason === null &&
        (msgLower.includes("quota") ||
          msgLower.includes("exhausted") ||
          msgLower.includes("no ag account ready")));

    if (hasQuotaSignal) {
      const topClearsAt =
        parseTimestampValue(source.clears_at) ?? parseTimestampValue(errorObj.clears_at);
      let earliestBlockerTs: number | null = null;
      let earliestBlockerCand: string | null = null;
      for (const item of blockers) {
        if (!item || typeof item !== "object") continue;
        const b = item as Record<string, unknown>;
        const ts = parseTimestampValue(b.clears_at);
        if (ts != null && (earliestBlockerTs == null || ts < earliestBlockerTs)) {
          earliestBlockerTs = ts;
          earliestBlockerCand =
            typeof b.candidate === "string" && b.candidate.trim() ? b.candidate.trim() : null;
        }
      }
      const clearsAt =
        topClearsAt ??
        earliestBlockerTs ??
        (markerMatch?.[2] ? parseTimestampValue(markerMatch[2]) : null) ??
        msgMatch?.clearsAt ??
        null;
      const earliestAccount =
        typeof source.earliest_candidate === "string" && source.earliest_candidate.trim()
          ? source.earliest_candidate.trim()
          : topClearsAt == null || topClearsAt === earliestBlockerTs
            ? (earliestBlockerCand ?? msgMatch?.recoveryAccount ?? null)
            : (msgMatch?.recoveryAccount ?? null);
      return formatPoolQuotaRecoveryText({
        pool: typeof source.pool === "string" ? source.pool : (msgMatch?.pool ?? null),
        clearsAt,
        localTimeText:
          typeof source.clears_at_local === "string"
            ? source.clears_at_local
            : (msgMatch?.localTimeText ?? null),
        recoveryAccount: earliestAccount,
        lang,
      });
    }
    return null;
  }

  for (const candidate of extractAnchoredCandidates(trimmed)) {
    const matched = matchAnchoredQuotaCandidate(candidate);
    if (matched === null) continue;
    if (matched.hasNonQuotaReason) return null;
    return formatPoolQuotaRecoveryText({
      pool: matched.pool,
      clearsAt: matched.clearsAt,
      localTimeText: matched.localTimeText,
      recoveryAccount: matched.recoveryAccount,
      lang,
    });
  }
  return null;
}

export interface BlockedPoolDisplayInput {
  reason?: string | null;
  pool?: string | null;
  clearsAt?: number | null;
  recoveryAccount?: string | null;
  message?: string | null;
  lang?: UiLanguage;
}

export function formatBlockedPoolMessage({
  reason,
  pool,
  clearsAt,
  recoveryAccount,
  message,
  lang = uiLanguage,
}: BlockedPoolDisplayInput): string | null {
  const trimmed = message?.trim() || null;
  if (trimmed) {
    const sanitizedQuota = sanitizeRouterRefusalMessage(trimmed, lang);
    if (sanitizedQuota !== null) {
      return sanitizedQuota;
    }
    return trimmed;
  }
  if (reason === "exhausted" || reason === "pool_unavailable") {
    return formatPoolQuotaRecoveryText({
      pool,
      clearsAt,
      recoveryAccount,
      lang,
    });
  }
  return null;
}
