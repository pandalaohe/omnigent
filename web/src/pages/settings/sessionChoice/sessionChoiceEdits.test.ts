import { describe, expect, it } from "vitest";
import type { Host } from "@/hooks/useHosts";
import { usageBoardData } from "@/pages/usageBoard/usageBoardFixtures";
import { EMPTY_CHOICE, type SessionChoiceDocument } from "./sessionChoiceData";
import {
  addToOtherTypes,
  applyPreset,
  copyStrategy,
  choiceDocumentLinks,
  guessMeter,
  referencedChoicePools,
  removePreset,
  removeWorkType,
  renameWorkType,
  starter,
  weightOf,
  type ChoiceAgent,
} from "./sessionChoiceEdits";

const agents: ChoiceAgent[] = [
  {
    id: "native",
    name: "native",
    display_name: "Native",
    harness: "codex-native",
    product: "codex",
  },
  { id: "sdk", name: "sdk", display_name: "SDK", harness: "codex", product: "codex" },
  { id: "other", name: "other", display_name: "Other", harness: "pi-native", product: "pi" },
];
const target = {
  host_id: "b",
  name: "Laptop",
  configured_harnesses: { "codex-native": false, codex: true, "pi-native": false },
} as unknown as Host;
function document(): SessionChoiceDocument {
  return {
    ...structuredClone(EMPTY_CHOICE),
    enabled: true,
    defaultWorkType: "work",
    workTypes: [
      { id: "work", label: "Work" },
      { id: "review", label: "Review" },
    ],
    presets: [{ id: "code", name: "Code", links: [{ agent: "native", model: "new-model" }] }],
    hosts: {
      a: {
        work: [
          [
            { preset: "code", links: [{ agent: "native", model: "old-model" }] },
            { links: [{ agent: "other" }] },
          ],
        ],
      },
    },
    limits: { pool: { reserveExempt: ["work"] } },
    abilityOrder: [["code"]],
  };
}

describe("policy edits preserve working copies", () => {
  it("derives unique pools from every preset and host link without using legacy limits", () => {
    const before = document();
    before.presets[0].links.push({ agent: "other", meter: "shared" });
    before.hosts.b = {
      review: [[{ links: [{ agent: "sdk", model: "old-model" }, { agent: "missing" }] }]],
    };
    expect([
      ...referencedChoicePools(before, agents, {
        codex: "codex",
        "codex-native": "codex",
        "pi-native": "pi",
      }).pools,
    ]).toEqual(["codex:new-model", "shared", "codex:old-model", "pi:"]);
    expect(choiceDocumentLinks(before).map((link) => link.agent)).toEqual([
      "native",
      "other",
      "native",
      "other",
      "sdk",
      "missing",
    ]);
    expect(before.limits).toEqual({ pool: { reserveExempt: ["work"] } });
  });

  it.each(["missing agent", "missing harness", "missing product map"])(
    "keeps explicit meters but offers no guessed pool with %s",
    (unknown) => {
      const policy = {
        ...structuredClone(EMPTY_CHOICE),
        presets: [
          {
            id: "code",
            name: "Code",
            links: [
              { agent: "native", model: "model-x" },
              { agent: "missing", meter: "shared" },
            ],
          },
        ],
      };
      const references = referencedChoicePools(
        policy,
        unknown === "missing agent"
          ? []
          : unknown === "missing harness"
            ? [{ ...agents[0], harness: null }]
            : agents,
        unknown === "missing product map" ? {} : { "codex-native": "codex" },
      );
      expect([...references.pools]).toEqual(["shared"]);
      expect(references.complete).toBe(false);
    },
  );

  it("uses an agent pool only when its loaded harness explicitly has no product", () => {
    const policy = {
      ...structuredClone(EMPTY_CHOICE),
      presets: [{ id: "code", name: "Code", links: [{ agent: "native", model: "model-x" }] }],
    };
    const references = referencedChoicePools(policy, agents, { "codex-native": null });
    expect([...references.pools]).toEqual(["native:model-x"]);
    expect(references.complete).toBe(true);
  });

  it("renames ids, aliases, defaults, every host and reserve exemptions", () => {
    const before = document();
    const next = renameWorkType(before, "work", "Big Design");
    expect(next.workTypes[0]).toMatchObject({ id: "big-design", aliases: ["work"] });
    expect(next.defaultWorkType).toBe("big-design");
    expect(next.hosts.a["big-design"]).toEqual(before.hosts.a.work);
    expect(next.hosts.a.work).toBeUndefined();
    expect(next.limits.pool.reserveExempt).toEqual(["big-design"]);
    expect(before.workTypes[0].id).toBe("work");
    expect(() => renameWorkType(next, "review", "work")).toThrow("already in use");
  });
  it("protects the default, and deleting the last type turns choice off", () => {
    expect(() => removeWorkType(document(), "work")).toThrow("default");
    const one = removeWorkType(document(), "review");
    expect(removeWorkType(one, "work")).toMatchObject({
      enabled: false,
      workTypes: [],
      hosts: {},
      defaultWorkType: null,
    });
  });
  it("applies to unadjusted rows, retaining weights and hand-edited links", () => {
    const before = document();
    before.hosts.a.work[0].push({ preset: "code", adjusted: true, links: [{ agent: "sdk" }] });
    before.hosts.a.work[0][0].weight = 4;
    const result = applyPreset(before, "code");
    expect(result).toMatchObject({ updated: 1, adjusted: 1 });
    expect(result.document.hosts.a.work[0][0]).toMatchObject({
      weight: 4,
      links: before.presets[0].links,
      name: "Code",
    });
    expect(result.document.hosts.a.work[0][2].links).toEqual([{ agent: "sdk" }]);
    const removed = removePreset(result.document, "code");
    expect(removed.abilityOrder).toEqual([]);
    expect(removed.hosts.a.work[0][0].adjusted).toBe(true);
    expect(removed.hosts.a.work[0][0].links).toEqual(before.presets[0].links);
  });
  it("swaps native to SDK, drops unavailable links, and keeps uncached models", () => {
    const before = document();
    const copied = copyStrategy(before, "a", "*", target, "work", agents, {
      sdk: ["cached-model"],
    });
    expect(copied.document.hosts.b.work[0]).toEqual([
      { preset: "code", adjusted: true, links: [{ agent: "sdk", model: "old-model" }] },
    ]);
    expect(copied.changes).toEqual(
      expect.arrayContaining([
        "Native → SDK",
        "Dropped Other",
        "old-model: not in Laptop's cached list; kept",
      ]),
    );
    expect(applyPreset(copied.document, "code").document.hosts.b.work[0][0].links[0].agent).toBe(
      "sdk",
    );
    expect(before.hosts.b).toBeUndefined();
    expect(
      copyStrategy(before, "a", "work", { ...target, host_id: "a" }, "review", agents).document
        .hosts.a.review,
    ).toEqual(before.hosts.a.work);
  });
  it("also adds only missing presets and leaves weights implicit", () => {
    const next = addToOtherTypes(document(), "a", "code", 1);
    expect(next.hosts.a.work).toHaveLength(1);
    expect(next.hosts.a.review[1][0]).toMatchObject({ preset: "code" });
    expect(next.hosts.a.review[1][0].weight).toBeUndefined();
    expect([0, 1, 2, 3].map((i) => weightOf({ links: [] }, i, 4))).toEqual([4, 3, 2, 1]);
    expect(weightOf({ links: [], weight: 7 }, 0, 4)).toBe(7);
  });
  it("builds starters from the selected host's ready agents, with two definitions", () => {
    const next = starter(target, agents, usageBoardData().accounts, false);
    expect(next.presets.map((p) => p.links[0])).toEqual([{ agent: "sdk", meter: "codex" }]);
    expect(next.workTypes.filter((w) => w.definition)).toHaveLength(2);
    expect(next.enabled).toBe(false);
    expect(starter(target, agents, [], true).workTypes).toEqual([{ id: "work", label: "Work" }]);
  });

  it("maps routed Codex links through codexRoutePools and scopes host AG meter guesses", () => {
    const policy: SessionChoiceDocument = {
      ...structuredClone(EMPTY_CHOICE),
      codexRoutePools: { official: "pool-a", "route-b": "pool-b" },
      presets: [
        {
          id: "code",
          name: "Code",
          links: [
            // Route mapping wins over a stale saved meter, matching server pool_of.
            { agent: "native", model: "route-b/model-x", meter: "pool-a" },
            { agent: "sdk", model: "model-x" },
          ],
        },
      ],
    };
    const refs = referencedChoicePools(policy, agents, {
      "codex-native": "codex",
      codex: "codex",
    });
    expect([...refs.pools]).toEqual(["pool-b", "codex:model-x"]);
    expect(refs.complete).toBe(true);

    // Pending product metadata does not mark a routed link with a stale meter complete.
    const pending = referencedChoicePools(policy, agents, {});
    expect(pending.complete).toBe(false);
    expect([...pending.pools]).not.toContain("pool-a");

    const agAgents: ChoiceAgent[] = [
      ...agents,
      {
        id: "ag-acp-id",
        name: "ag-acp",
        display_name: "AG ACP",
        harness: "ag-acp",
        product: "antigravity",
      },
    ];
    const meters = [
      { id: "pool-a", product: "codex", hosts: [] },
      { id: "pool-b", product: null, hosts: [] },
      { id: "ag-host-a", product: "antigravity", hosts: [{ host_id: "host-a" }] },
      { id: "ag-host-b", product: "antigravity", hosts: [{ host_id: "host-b" }] },
    ] as unknown as ReturnType<typeof usageBoardData>["accounts"];
    // Routed Codex models do not auto-fill meter (preserving link maxRunning caps).
    expect(
      guessMeter({ agent: "native", model: "route-b/model-x" }, agAgents, meters, "host-a"),
    ).toBeNull();
    // Host-scoped AG meters pick only the selected host's meter, never another host's.
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, meters, "host-a")).toBe("ag-host-a");
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, meters, "host-b")).toBe("ag-host-b");
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, meters, "host-c")).toBeNull();
    // Even a sole native AG meter tied to host-a is not guessed for host-b or an unknown host.
    const soleNativeAg = [
      { id: "antigravity", kind: "native", product: "antigravity", hosts: [{ host_id: "host-a" }] },
    ] as unknown as ReturnType<typeof usageBoardData>["accounts"];
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, soleNativeAg, "host-a")).toBe(
      "antigravity",
    );
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, soleNativeAg, "host-b")).toBeNull();
    expect(guessMeter({ agent: "ag-acp-id" }, agAgents, soleNativeAg)).toBeNull();
  });
});
