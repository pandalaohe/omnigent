import { describe, expect, it } from "vitest";

import { normalizePeerReach, PEER_REACH_DEFAULTS } from "./peerReach";

describe("normalizePeerReach", () => {
  it("preserves valid values and supplies defaults only for missing legacy fields", () => {
    expect(normalizePeerReach(null)).toEqual(PEER_REACH_DEFAULTS);
    expect(normalizePeerReach({ enabled: false, childPeerReach: "tree" })).toEqual({
      childPeerReach: "tree",
      crossTreeInitiator: "both",
    });
    expect(normalizePeerReach({ childPeerReach: "none", crossTreeInitiator: "child" })).toEqual({
      childPeerReach: "none",
      crossTreeInitiator: "child",
    });
  });

  it.each([
    { childPeerReach: null },
    { childPeerReach: "invalid" },
    { crossTreeInitiator: null },
    { crossTreeInitiator: "invalid" },
    [],
    "invalid",
  ])("rejects malformed supplied values: %j", (value) => {
    expect(normalizePeerReach(value)).toBeNull();
  });
});
