import { authenticatedFetch } from "@/lib/identity";

export interface WorktreeSetupStep {
  marker: string;
  command: string;
}

const controlCharacters = /[\p{Cc}\u2028\u2029]/u;

/** Store portable paths relative to the root and copy only single-line commands. */
export function normalizeWorktreeSetupStep(value: unknown): WorktreeSetupStep | null {
  if (typeof value !== "object" || value === null) return null;
  const { marker, command } = value as Partial<WorktreeSetupStep>;
  if (typeof marker !== "string" || typeof command !== "string") return null;
  if (controlCharacters.test(marker) || controlCharacters.test(command) || !command.trim()) {
    return null;
  }
  const path = marker.trim().replaceAll("\\", "/");
  if (
    path.includes(":") ||
    path.split("/").some((part) => !part || part === "." || part === "..")
  ) {
    return null;
  }
  return { marker: path, command: command.trim() };
}

export function readWorktreeSetup(value: unknown): WorktreeSetupStep[] {
  if (!Array.isArray(value)) return [];
  return value.map(normalizeWorktreeSetupStep).filter((step) => step !== null);
}

interface WorktreeMarkerStatus {
  missing: string[];
  unconfirmed: boolean;
}

export async function checkWorktreeMarkers(
  hostId: string,
  worktree: string,
  markers: string[],
  signal: AbortSignal,
): Promise<WorktreeMarkerStatus> {
  const query = new URLSearchParams({ worktree });
  for (const marker of markers) query.append("marker", marker);
  const response = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/worktree-markers?${query}`,
    { signal },
  );
  if (!response.ok) throw new Error(`Worktree marker check failed (${response.status})`);
  return (await response.json()) as WorktreeMarkerStatus;
}
