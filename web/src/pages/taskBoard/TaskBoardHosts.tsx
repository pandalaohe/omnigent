import type { SystemHostLoadBasis, SystemStatusHost } from "@/hooks/useSystemStatus";

export type HostDisplayLevel =
  "spare" | "normal" | "heavy_hold" | "new_session_hold" | "unknown" | "offline";

export interface HostReading {
  basis: SystemHostLoadBasis;
  load: number | null;
  cpu: number | null;
  heavy: number | null;
  newSession: number | null;
  ratio: number | null;
  memory: number | null;
  gpu: number | null;
  level: HostDisplayLevel;
}

export function hostReading(host: SystemStatusHost): HostReading {
  const cpu60s = host.cpu_pct?.["60s"] ?? host.last_snapshot?.machine.cpu_pct_60s ?? null;
  const basis: SystemHostLoadBasis =
    host.level_basis === "cpu" || (host.load_per_core == null && cpu60s != null) ? "cpu" : "load";
  const online = host.state === "online";
  const readable = online && host.level !== "unknown";
  const load = readable && basis === "load" ? (host.load_per_core ?? null) : null;
  const cpu = online ? cpu60s : null;
  const lines = basis === "cpu" ? host.cpu_lines : host.lines;
  const heavy = lines?.heavy ?? null;
  const newSession = lines?.new_session ?? null;
  const primaryValue = basis === "cpu" ? (readable ? cpu : null) : load;
  const ratio = primaryValue != null && heavy != null && heavy > 0 ? primaryValue / heavy : null;
  const level: HostDisplayLevel = !online
    ? "offline"
    : (host.level ?? (ratio != null ? (ratio >= 1 ? "heavy_hold" : "spare") : "unknown"));
  return {
    basis,
    load,
    cpu,
    heavy,
    newSession,
    ratio,
    memory: host.mem_pct ?? null,
    gpu: host.gpu?.util_pct ?? null,
    level,
  };
}

export function rankedHosts(hosts: SystemStatusHost[]) {
  return [...hosts].sort((a, b) => (hostReading(b).ratio ?? -1) - (hostReading(a).ratio ?? -1));
}
