export interface PeerReachPreferences {
  childPeerReach: "none" | "tree" | "project" | "owner";
  crossTreeInitiator: "none" | "parent" | "child" | "both";
}

export const PEER_REACH_DEFAULTS: PeerReachPreferences = {
  childPeerReach: "owner",
  crossTreeInitiator: "both",
};

/** Missing legacy fields use the old reach; malformed supplied fields are invalid. */
export function normalizePeerReach(value: unknown): PeerReachPreferences | null {
  if (value == null) return { ...PEER_REACH_DEFAULTS };
  if (typeof value !== "object" || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const child =
    raw.childPeerReach === undefined ? PEER_REACH_DEFAULTS.childPeerReach : raw.childPeerReach;
  const initiator =
    raw.crossTreeInitiator === undefined
      ? PEER_REACH_DEFAULTS.crossTreeInitiator
      : raw.crossTreeInitiator;
  if (child !== "none" && child !== "tree" && child !== "project" && child !== "owner") return null;
  if (
    initiator !== "none" &&
    initiator !== "parent" &&
    initiator !== "child" &&
    initiator !== "both"
  )
    return null;
  return { childPeerReach: child, crossTreeInitiator: initiator };
}
