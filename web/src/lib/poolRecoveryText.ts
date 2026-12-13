import { uiLanguage, type UiLanguage } from "./uiLanguage";

export const ROUTER_QUOTA_EXHAUSTED_CODE = "router_quota_exhausted";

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
  const slash = trimmed.indexOf("/");
  if (slash >= 0) {
    const tail = trimmed.slice(slash + 1).trim();
    return tail || trimmed;
  }
  return trimmed;
}

function parseTimestampValue(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) {
    return value;
  }
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || trimmed === "-") return null;
  const asNum = Number(trimmed);
  if (Number.isFinite(asNum) && asNum > 0) return asNum;
  const normalized = trimmed.endsWith(" UTC") ? `${trimmed.slice(0, -4).trim()}Z` : trimmed;
  const ms = Date.parse(normalized);
  return Number.isFinite(ms) && ms > 0 ? ms / 1000 : null;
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
    clearsAt != null && Number.isFinite(clearsAt) && clearsAt > 0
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
  /^Pool\s+(?:([a-z0-9._-]+)\s+)?quota is used up;\s*(?:recovers\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})(?:\s+\(([^)]+)\))?|recovery time unavailable)\.?$/i;

const AGROUTER_POOL_RE =
  /agrouter:\s*(?:[a-z0-9_-]+\/)?([a-z0-9._-]+)(?:\s*\(model\s+[^)]+\))?:\s*(?:[a-z0-9._+-]+\s+)?quota used up/i;

const EARLIEST_RECOVERY_RE =
  /Earliest expected recovery:\s*(\S+)\s+at\s+(.+?)\s*\(([^)]+?)\s*(?:UTC)?\)/i;

const RELAY_MARKER_RE = /\[codex-relay-refused:([^\s\]]+)(?:\s+clears_at=([^\s\]]+))?[^\]]*\]/i;

const LEGACY_AGROUTER_RE = /agrouter:\s*no\s+ag\s+account\s+ready\b/i;

export function sanitizeRouterRefusalMessage(
  raw: string | null | undefined,
  lang: UiLanguage = uiLanguage,
): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;

  const formattedMatch = BACKEND_FORMATTED_RE.exec(trimmed);
  if (formattedMatch) {
    return formatPoolQuotaRecoveryText({
      pool: formattedMatch[1] ?? null,
      localTimeText: formattedMatch[2] ?? null,
      recoveryAccount: formattedMatch[3] ?? null,
      lang,
    });
  }

  const braceIdx = trimmed.indexOf("{");
  if (braceIdx >= 0) {
    try {
      const parsed = JSON.parse(trimmed.slice(braceIdx)) as Record<string, unknown>;
      const errorObj =
        parsed.error && typeof parsed.error === "object"
          ? (parsed.error as Record<string, unknown>)
          : parsed;
      const refusalObj =
        errorObj.refusal && typeof errorObj.refusal === "object"
          ? (errorObj.refusal as Record<string, unknown>)
          : null;
      const source = refusalObj ?? errorObj;
      if (
        refusalObj ||
        "earliest_candidate" in source ||
        "quota_windows" in source ||
        "blockers" in source ||
        "clears_at_local" in source
      ) {
        let clearsAt =
          parseTimestampValue(source.clears_at) ?? parseTimestampValue(errorObj.clears_at);
        let earliestAccount =
          typeof source.earliest_candidate === "string" && source.earliest_candidate.trim()
            ? source.earliest_candidate.trim()
            : null;
        if (clearsAt == null && Array.isArray(source.blockers)) {
          for (const item of source.blockers) {
            if (!item || typeof item !== "object") continue;
            const b = item as Record<string, unknown>;
            const ts = parseTimestampValue(b.clears_at);
            if (ts != null && (clearsAt == null || ts < clearsAt)) {
              clearsAt = ts;
              if (!earliestAccount && typeof b.candidate === "string" && b.candidate.trim()) {
                earliestAccount = b.candidate.trim();
              }
            }
          }
        }
        return formatPoolQuotaRecoveryText({
          pool: typeof source.pool === "string" ? source.pool : null,
          clearsAt,
          localTimeText: typeof source.clears_at_local === "string" ? source.clears_at_local : null,
          recoveryAccount: earliestAccount,
          lang,
        });
      }
    } catch {
      // Fall through to text matchers for truncated or non-JSON text.
    }
  }

  const lowered = trimmed.toLowerCase();
  const relayMatch = RELAY_MARKER_RE.exec(trimmed);
  const isRouterText =
    LEGACY_AGROUTER_RE.test(trimmed) ||
    lowered.includes("quota used up for routing") ||
    lowered.includes("earliest expected recovery:") ||
    (relayMatch != null &&
      (lowered.includes("quota") || (relayMatch[2] != null && relayMatch[2] !== "-")));
  if (!isRouterText) return null;

  const poolMatch = AGROUTER_POOL_RE.exec(trimmed);
  const recoveryMatch = EARLIEST_RECOVERY_RE.exec(trimmed);
  const clearsAt =
    (recoveryMatch ? parseTimestampValue(recoveryMatch[3]) : null) ??
    (relayMatch ? parseTimestampValue(relayMatch[2]) : null);

  return formatPoolQuotaRecoveryText({
    pool: poolMatch?.[1] ?? null,
    clearsAt,
    localTimeText: recoveryMatch?.[2] ?? null,
    recoveryAccount: recoveryMatch?.[1] ?? null,
    lang,
  });
}
