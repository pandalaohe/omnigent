import { describe, expect, it } from "vitest";
import { taskIdentity, type BoardTask } from "./taskBoardData";
import { DAY, taskRelations, taskLocalTime, detailLevel } from "./taskBoardRouteData";
import { sessionTree } from "./taskBoardNative";

describe("route viewport", () => {
  it("uses the accepted two-day and fourteen-day detail boundaries", () => {
    expect(detailLevel(2 * DAY)).toBe("station");
    expect(detailLevel(2 * DAY + 1)).toBe("phase");
    expect(detailLevel(14 * DAY + 1)).toBe("segment");
  });
  it("reads JSCalendar wall-clock times in the supplied IANA zone", () => {
    expect(taskLocalTime("2026-11-06T09:30:00", "America/New_York")).toBe(
      Date.parse("2026-11-06T14:30:00Z"),
    );
    expect(taskLocalTime("2026-07-06T09:30:00", "America/New_York")).toBe(
      Date.parse("2026-07-06T13:30:00Z"),
    );
  });
});
describe("generic task relationships", () => {
  it("keeps equal uids in separate sources and resolves only an unambiguous cross-source target", () => {
    const make = (source: string, uid: string, relatedTo?: BoardTask["relatedTo"]): BoardTask => ({
      uid,
      "omnigent.ai:source": source,
      relatedTo,
    });
    const a = make("one", "same", {
      unique: { relation: { "omnigent.ai:depends-on": true } },
      missing: { relation: { next: true } },
    });
    const b = make("two", "same");
    const unique = make("two", "unique", { same: { relation: { parent: true } } });
    expect(taskIdentity(a)).not.toBe(taskIdentity(b));
    const edges = taskRelations([a, b, unique]);
    expect(
      edges.some((edge) => edge.kind === "dependency" && edge.from === unique && edge.to === a),
    ).toBe(true);
    expect(
      edges.some((edge) => edge.kind === "parent" && edge.from === b && edge.to === unique),
    ).toBe(true);
    expect(edges.find((edge) => edge.uid === "missing")?.to).toBeUndefined();
  });
  it("resolves qualified <source>/<uid> keys before literal UID fallback and avoids cross-source mislinks", () => {
    const make = (source: string, uid: string, relatedTo?: BoardTask["relatedTo"]): BoardTask => ({
      uid,
      "omnigent.ai:source": source,
      relatedTo,
    });
    const uriUid = "https://tracker.example.com/issues/7";
    const betaTarget = make("beta", "target");
    const alphaTarget = make("alpha", "target");
    const literalPrefixed = make("gamma", "repo/item-1");
    const literalMask = make("gamma", "beta/target");
    const uriTask = make("beta", uriUid);
    const alpha = make("alpha", "root", {
      "beta/target": { relation: { "omnigent.ai:depends-on": true } },
      "missing/target": { relation: { next: true } },
      "repo/item-1": { relation: { next: true } },
      [uriUid]: { relation: { parent: true } },
    });

    const edges = taskRelations([
      alpha,
      alphaTarget,
      betaTarget,
      literalPrefixed,
      literalMask,
      uriTask,
    ]);
    // Qualified hit targets (beta, target), not alpha's "target" or gamma's literal "beta/target".
    expect(
      edges.some(
        (edge) =>
          edge.kind === "dependency" &&
          edge.uid === "beta/target" &&
          edge.to === alpha &&
          edge.from === betaTarget,
      ),
    ).toBe(true);
    expect(edges.some((edge) => edge.from === literalMask || edge.to === literalMask)).toBe(false);
    // Literal fallback resolves "repo/item-1" when ("repo", "item-1") is not loaded.
    expect(
      edges.some(
        (edge) => edge.kind === "next" && edge.uid === "repo/item-1" && edge.to === literalPrefixed,
      ),
    ).toBe(true);
    // URI-style UID resolves as a literal UID.
    expect(
      edges.some(
        (edge) =>
          edge.kind === "parent" &&
          edge.uid === uriUid &&
          edge.from === uriTask &&
          edge.to === alpha,
      ),
    ).toBe(true);
    // Missing qualified target does not mislink to alpha's same-named "target".
    const missingEdge = edges.find((edge) => edge.uid === "missing/target");
    expect(missingEdge?.to).toBeUndefined();
  });
  it("respects server-selected targets and does not fall back to a visible literal UID when qualified target is in an unloaded shadow source", () => {
    const make = (source: string, uid: string, extra?: Partial<BoardTask>): BoardTask => ({
      uid,
      "omnigent.ai:source": source,
      ...extra,
    });
    const literalMask = make("gamma", "shadow-src/target");
    const alpha = make("alpha", "root", {
      relatedTo: {
        "shadow-src/target": { relation: { "omnigent.ai:depends-on": true } },
      },
      "omnigent.ai:relatedTargets": {
        "shadow-src/target": { source: "shadow-src", uid: "target" },
      },
    });
    const edges = taskRelations([alpha, literalMask]);
    expect(edges).toHaveLength(1);
    expect(edges[0].to).toBeUndefined();
    expect(edges[0].target).toEqual({ source: "shadow-src", uid: "target" });
  });
  it("does not resolve a session reference to a task with the same literal UID", () => {
    const sessionRef = "session:710290ef80a049d99194752e4c4ea7e2";
    const referring: BoardTask = {
      uid: "root",
      "omnigent.ai:source": "alpha",
      relatedTo: { [sessionRef]: { relation: { parent: true } } },
    };
    const literal: BoardTask = { uid: sessionRef, "omnigent.ai:source": "alpha" };
    const [edge] = taskRelations([referring, literal]);
    expect(edge?.from).toBe(referring);
    expect(edge?.to).toBeUndefined();
  });
  it("resolves a non-UUID session prefix as a literal task UID", () => {
    const uid = "session:backlog";
    const target: BoardTask = { uid, "omnigent.ai:source": "alpha" };
    const referring: BoardTask = {
      uid: "root",
      "omnigent.ai:source": "alpha",
      relatedTo: { [uid]: { relation: { parent: true } } },
    };
    expect(taskRelations([referring, target])[0]?.from).toBe(target);
  });
});
it("shows orphaned and cyclic native sessions exactly once", () => {
  const tree = sessionTree([
    { id: "a", status: "idle", parent_session_id: "b" },
    { id: "b", status: "idle", parent_session_id: "a" },
    { id: "orphan", status: "waiting", parent_session_id: "missing" },
  ]);
  expect(new Set(tree.map((row) => row.session.id)).size).toBe(3);
  expect(tree.find((row) => row.session.id === "orphan")?.depth).toBe(0);
});
