import { describe, expect, it } from "vitest";
import type { BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import {
  CARD_RELATIONS_PER_SIDE,
  cardBadge,
  cardChecklist,
  cardChecklistSuggestions,
  cardRelations,
  cardSessionGroups,
  cardSteps,
  hasCloseChecklistSnapshot,
  overlayGroups,
  relationLookupRefs,
} from "./taskBoardCardData";

const task = (uid: string, extra: Partial<BoardTask> = {}): BoardTask => ({
  uid,
  title: `Task ${uid}`,
  progress: "needs-action",
  "omnigent.ai:source": "feed",
  ...extra,
});
const rel = (...kinds: string[]) => ({
  "@type": "Relation",
  relation: Object.fromEntries(kinds.map((kind) => [kind, true])),
});

/** A coordinating task with 352 children: 22 open, 325 closed, 5 the board no longer has. */
function lead() {
  const relatedTo: NonNullable<BoardTask["relatedTo"]> = {};
  const relatedTargets: NonNullable<BoardTask["omnigent.ai:relatedTargets"]> = {};
  const relationStates: NonNullable<BoardTask["omnigent.ai:relationStates"]> = {};
  const unresolved: string[] = [];
  for (let i = 0; i < 352; i++) {
    const uid = `child-${String(i).padStart(3, "0")}`;
    relatedTo[uid] = rel("child");
    if (i >= 347) {
      unresolved.push(uid);
      continue;
    }
    relatedTargets[uid] = { source: "feed", uid };
    relationStates[uid] =
      i < 22
        ? { progress: i % 2 ? "in-process" : "needs-action" }
        : {
            progress: "completed",
            closed: new Date(Date.UTC(2026, 11, 8) - i * 60_000).toISOString(),
          };
  }
  relatedTo["boss"] = rel("parent");
  relatedTargets["boss"] = { source: "feed", uid: "boss" };
  relationStates["boss"] = { progress: "in-process" };
  return task("lead", {
    progress: "in-process",
    relatedTo,
    "omnigent.ai:relatedTargets": relatedTargets,
    "omnigent.ai:relationStates": relationStates,
    "omnigent.ai:unresolved": unresolved,
  });
}

describe("card relations: at most ten per side, grouped by kind, open first", () => {
  it("shows 10 of 352 children and counts the rest", () => {
    const sides = cardRelations(lead(), []);
    expect(sides.up.total).toBe(1);
    expect(sides.up.shown.map((entry) => entry.key)).toEqual(["boss"]);
    expect(sides.down.total).toBe(352);
    expect(sides.down.shown).toHaveLength(CARD_RELATIONS_PER_SIDE);
    expect(sides.down.more).toBe(342);
    expect(sides.down.shown.every((entry) => entry.group === "open")).toBe(true);
    expect(sides.down.kinds).toEqual([
      { kind: "child", total: 352, open: 22, closed: 325, gone: 5 },
    ]);
  });

  it("orders open work before closed, closed newest first, missing last", () => {
    const item = task("p", {
      relatedTo: { a: rel("child"), b: rel("child"), c: rel("child"), d: rel("child") },
      "omnigent.ai:relatedTargets": {
        a: { source: "feed", uid: "a" },
        b: { source: "feed", uid: "b" },
        c: { source: "feed", uid: "c" },
      },
      "omnigent.ai:relationStates": {
        a: { progress: "completed", closed: "2026-12-01T00:00:00Z" },
        b: { progress: "completed", closed: "2026-12-05T00:00:00Z" },
        c: { progress: "needs-action" },
      },
      "omnigent.ai:unresolved": ["d"],
    });
    const { down } = cardRelations(item, []);
    expect(down.shown.map((entry) => [entry.key, entry.group])).toEqual([
      ["c", "open"],
      ["b", "closed"],
      ["a", "closed"],
      ["d", "gone"],
    ]);
  });

  it("ranks open relations by state once their summaries are known", () => {
    const item = task("p", {
      relatedTo: { q: rel("child"), w: rel("child"), r: rel("child") },
    });
    const sessionsById = new Map<string, BoardSession>([
      [
        "s-stop",
        {
          id: "s-stop",
          status: "idle",
          state: "idle",
          liveness: "stopped",
        } as BoardSession,
      ],
    ]);
    const loaded = [
      task("q"),
      task("w", {
        progress: "in-process",
        "omnigent.ai:workedBy": [
          { session: "s-stop", from: "2026-12-08T00:00:00Z", to: "2026-12-08T01:00:00Z" },
        ],
      }),
      task("r", {
        progress: "in-process",
        "omnigent.ai:workedBy": [{ session: "s1", from: "2026-12-08T00:00:00Z" }],
      }),
    ];
    expect(
      cardRelations(item, loaded, [], sessionsById).down.shown.map((entry) => entry.key),
    ).toEqual(["w", "r", "q"]);
  });

  it("puts a parent up, successors down, and reads reverse edges from loaded tasks", () => {
    const item = task("me", { relatedTo: { up: rel("parent"), after: rel("next") } });
    const loaded = [task("up"), task("after"), task("kid", { relatedTo: { me: rel("parent") } })];
    const sides = cardRelations(item, loaded);
    expect(sides.up.shown.map((entry) => [entry.key, entry.kind])).toEqual([["up", "parent"]]);
    expect(sides.down.shown.map((entry) => [entry.key, entry.kind])).toEqual([
      ["kid", "child"],
      ["after", "next"],
    ]);
  });

  it("joins edges a source describes in its display block", () => {
    const me = { source: "feed", uid: "me" };
    const item = task("me", {
      relatedTo: { kid: rel("child") },
      "omnigent.ai:sourceDisplay": {
        version: 1,
        relations: [
          {
            id: "1",
            from: me,
            to: { source: "feed", uid: "kid" },
            kind: "parent",
            origin: "observed",
            provenance: "source",
          },
          {
            id: "2",
            from: me,
            to: { source: "feed", uid: "dep" },
            kind: "dependency",
            origin: "observed",
            provenance: "source",
          },
        ],
      },
    });
    const { down } = cardRelations(item, []);
    expect(down.all.map((entry) => [entry.key, entry.kind])).toEqual([
      ["kid", "child"],
      ["dep", "blocks"],
    ]);
  });

  it("reads display edges from loaded neighbours and keeps include apart from parent", () => {
    const me = task("me");
    const holder = task("box", {
      "omnigent.ai:sourceDisplay": {
        version: 1,
        relations: [
          {
            id: "inc",
            from: { source: "feed", uid: "box" },
            to: { source: "feed", uid: "me" },
            kind: "include",
            origin: "observed",
            provenance: "source",
          },
        ],
      },
    });
    const sides = cardRelations(me, [me, holder]);
    expect(sides.up.all.map((entry) => [entry.key, entry.kind])).toEqual([["box", "includedBy"]]);
    expect(cardRelations(holder, [me, holder]).down.all.map((entry) => entry.kind)).toEqual([
      "includes",
    ]);
  });

  it("keeps edges that share an id across tasks and ignores the board's stale copy", () => {
    const edge = (id: string, from: string, to: string) => ({
      id,
      from: { source: "feed", uid: from },
      to: { source: "feed", uid: to },
      kind: "parent" as const,
      origin: "observed" as const,
      provenance: "source",
    });
    const fresh = task("me", { "omnigent.ai:sourceDisplay": { version: 1, relations: [] } });
    const stale = task("me", {
      "omnigent.ai:sourceDisplay": { version: 1, relations: [edge("e", "me", "gone")] },
    });
    const a = task("a", {
      "omnigent.ai:sourceDisplay": { version: 1, relations: [edge("e", "a", "me")] },
    });
    const b = task("b", {
      "omnigent.ai:sourceDisplay": { version: 1, relations: [edge("e", "b", "me")] },
    });
    const sides = cardRelations(fresh, [stale, a, b]);
    expect(sides.up.all.map((entry) => entry.key).sort()).toEqual(["a", "b"]);
    expect(sides.down.total).toBe(0);
  });

  it("ignores a neighbour's key the server could not resolve", () => {
    const me = task("me");
    const other = task("other", {
      relatedTo: { me: rel("parent") },
      "omnigent.ai:unresolved": ["me"],
    });
    expect(cardRelations(me, [me, other]).down.total).toBe(0);
  });

  it("asks the lookup only for shown relations the board has not loaded", () => {
    const sides = cardRelations(lead(), [task("boss", { progress: "in-process" })]);
    const refs = relationLookupRefs([...sides.up.shown, ...sides.down.shown]);
    expect(refs).toHaveLength(10);
    expect(refs.some((ref) => ref.uid === "boss")).toBe(false);
  });

  it("groups the overlay into open, closed and missing", () => {
    const groups = overlayGroups(cardRelations(lead(), []).down.all);
    expect(groups.map((group) => [group.kind, group.group, group.entries.length])).toEqual([
      ["child", "open", 22],
      ["child", "closed", 325],
      ["child", "gone", 5],
    ]);
  });
});

describe("card badge, steps, checklist and sessions", () => {
  it("shows a badge only when the task has a key", () => {
    expect(cardBadge(task("x"))).toBeUndefined();
    expect(cardBadge(task("x", { "omnigent.ai:key": "K-7" }))).toBe("K-7");
  });

  it("splits a numbered next step into items", () => {
    expect(cardSteps("Ship it: (1) build (2) test (3) release")).toEqual({
      intro: "Ship it:",
      items: ["build", "test", "release"],
    });
    expect(cardSteps("one; two; three")).toEqual({ intro: "", items: ["one", "two", "three"] });
    expect(cardSteps("just one step")).toEqual({ intro: "", items: ["just one step"] });
  });

  it("treats a checklist that is not a list as none", () => {
    const odd = task("odd", {
      "omnigent.ai:checklist": "x" as unknown as BoardTask["omnigent.ai:checklist"],
    });
    expect(cardChecklist(odd).total).toBe(0);
  });

  it("reads the reported checklist and says when the source sent none", () => {
    const done = task("d", {
      progress: "completed",
      "omnigent.ai:checklist": [
        { state: "done", text: "a" },
        { state: "dropped", text: "b" },
        { state: "open", text: "c" },
      ],
    });
    expect(cardChecklist(done)).toEqual({
      atClose: true,
      items: [
        { state: "done", text: "a" },
        { state: "dropped", text: "b" },
        { state: "open", text: "c" },
      ],
      done: 2,
      total: 3,
    });
    expect(cardChecklist(task("n", { progress: "completed" }))).toEqual({
      atClose: true,
      items: [],
      done: 0,
      total: 0,
    });
    // Previously stored reported items with an invalid state never fall back to `done: true`.
    const badReported = task("bad-rep", {
      progress: "completed",
      "omnigent.ai:checklist": [
        { state: "bogus", done: true, text: "Invalid state" },
        { state: "done", text: "Valid item" },
      ] as unknown as BoardTask["omnigent.ai:checklist"],
    });
    expect(cardChecklist(badReported)).toEqual({
      atClose: true,
      items: [{ state: "done", text: "Valid item" }],
      done: 1,
      total: 1,
    });
  });

  it("reads the latest close-time checklist snapshot from history on closed native tasks", () => {
    const closedNative = task("n-1", {
      "omnigent.ai:source": "native",
      progress: "completed",
      "omnigent.ai:history": [
        {
          id: "h1",
          time: "2026-12-08T01:00:00Z",
          kind: "closed",
          checklist: [{ id: "old", text: "First pass", done: false, state: "open" }],
        },
        { id: "h2", time: "2026-12-08T02:00:00Z", kind: "reopened" },
        {
          id: "h3",
          time: "2026-12-08T03:00:00Z",
          kind: "closed",
          checklist: [
            {
              id: "c1",
              text: "Unit tests pass",
              done: true,
              state: "done",
              evidence: "5 passed",
            },
            { id: "c2", text: "Docs updated", done: false, state: "open", evidence: null },
          ],
        },
      ],
    });
    expect(hasCloseChecklistSnapshot(closedNative)).toBe(true);
    expect(cardChecklist(closedNative)).toEqual({
      atClose: true,
      items: [
        { state: "done", text: "Unit tests pass", evidence: "5 passed" },
        { state: "open", text: "Docs updated" },
      ],
      done: 1,
      total: 2,
    });

    const emptySnapshot = task("n-empty", {
      "omnigent.ai:source": "native",
      progress: "completed",
      "omnigent.ai:history": [
        { id: "h1", time: "2026-12-08T03:00:00Z", kind: "closed", checklist: [] },
      ],
    });
    expect(hasCloseChecklistSnapshot(emptySnapshot)).toBe(true);
    expect(cardChecklist(emptySnapshot).total).toBe(0);

    const legacyClosed = task("n-legacy", {
      "omnigent.ai:source": "native",
      progress: "completed",
      "omnigent.ai:history": [{ id: "h1", time: "2026-12-08T03:00:00Z", kind: "closed" }],
    });
    expect(hasCloseChecklistSnapshot(legacyClosed)).toBe(false);

    const reopened = task("n-open", {
      "omnigent.ai:source": "native",
      progress: "in-process",
      "omnigent.ai:history": closedNative["omnigent.ai:history"],
    });
    expect(cardChecklist(reopened)).toEqual({ atClose: false, items: [], done: 0, total: 0 });

    // Reported cards never fall back to unvalidated history properties.
    const reportedWithHistory = task("rep-hist", {
      "omnigent.ai:source": "feed",
      progress: "completed",
      "omnigent.ai:history": [
        {
          id: "h1",
          time: "2026-12-08T03:00:00Z",
          kind: "closed",
          checklist: [{ text: "x".repeat(501), done: true, state: "bogus" }],
        },
      ],
    });
    expect(hasCloseChecklistSnapshot(reportedWithHistory)).toBe(false);
    expect(cardChecklist(reportedWithHistory)).toEqual({
      atClose: true,
      items: [],
      done: 0,
      total: 0,
    });
  });

  it("extracts one-click checklist suggestions from source items and GFM description safely", () => {
    const emojiOverflow = `${"A".repeat(298)}😀${"B".repeat(10)}`;
    const sourceTask = task("r-1", {
      "omnigent.ai:checklist": [
        { state: "open", text: "Run DB lanes" },
        { state: "done", text: "Update schema" },
        { state: "dropped", text: "Obsolete step" },
      ],
      description: [
        "## Acceptance",
        "- [ ] Run DB lanes",
        "  ```sh",
        "  npm run build",
        "  ```",
        "1. [ ] Check ordered task list",
        "````md",
        "```md",
        "- [ ] Ignore nested fenced example",
        "```",
        "````",
        `* [x] ${emojiOverflow}`,
      ].join("\n"),
    });
    const suggestions = cardChecklistSuggestions(sourceTask, [{ text: "Run DB lanes" }]);
    expect(suggestions).toEqual([
      { text: "Run DB lanes", state: "open", origin: "source", mounted: true },
      { text: "Update schema", state: "done", origin: "source", mounted: false },
      { text: "Check ordered task list", state: "open", origin: "description", mounted: false },
      {
        text: `${"A".repeat(298)}😀…`,
        state: "done",
        origin: "description",
        mounted: false,
      },
    ]);
    // Ensure clipping never produces a lone UTF-16 surrogate.
    const serialized = JSON.stringify(suggestions);
    expect(serialized).not.toMatch(/\\ud[89ab][0-9a-f]{2}(?!\\ud[c-f][0-9a-f]{2})/i);
  });

  it("lists every current session and the five latest past ones", () => {
    const past = Array.from({ length: 8 }, (_, i) => ({
      id: `p${i}`,
      live: false,
      from: `2026-12-0${i + 1}T00:00:00Z`,
    }));
    const groups = cardSessionGroups([
      { id: "now", live: true, from: "2026-11-01T00:00:00Z" },
      ...past,
    ]);
    expect(groups.current.map((entry) => entry.id)).toEqual(["now"]);
    expect(groups.past.map((entry) => entry.id)).toEqual(["p7", "p6", "p5", "p4", "p3"]);
    expect(groups.earlier.map((entry) => entry.id)).toEqual(["p2", "p1", "p0"]);
  });
});
