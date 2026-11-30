import { describe, expect, it } from "vitest";

import {
  formatProviderUsageLimits,
  providerUsageLimitsFromCodex,
  providerUsageLimitsMatchesSource,
  providerUsageLimitsFromWire,
} from "./providerUsageLimits";

describe("provider usage limits", () => {
  it("parses Claude's provider-neutral wire snapshot", () => {
    expect(
      providerUsageLimitsFromWire({
        provider: "Claude",
        scope: "Claude plan",
        captured_at: 1_900_000_000,
        windows: [
          {
            label: "5h",
            aria_label: "5 hour",
            used_percent: 11.4,
            duration_mins: 300,
          },
        ],
      }),
    ).toEqual({
      provider: "Claude",
      scope: "Claude plan",
      capturedAt: 1_900_000_000,
      windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 11.4, durationMinutes: 300 }],
    });
  });

  it("adapts and formats Codex without inventing a missing monthly window", () => {
    const snapshot = providerUsageLimitsFromCodex(
      {
        captured_at: 1_900_000_000,
        limits: [
          {
            limit_id: "codex",
            limit_name: "Codex",
            windows: [
              { kind: "primary", used_percent: 11.4, window_duration_mins: 300 },
              { kind: "secondary", used_percent: 6, window_duration_mins: 10_080 },
            ],
          },
        ],
      },
      "gpt-5.6",
    );
    expect(formatProviderUsageLimits(snapshot, 1_900_000_010)).toMatchObject({
      text: "5h:11% w:6%",
      ariaLabel: "Codex usage: 5 hour 11% used, weekly 6% used",
    });
  });

  it("prefers the most specific Codex model bucket", () => {
    const snapshot = providerUsageLimitsFromCodex(
      {
        captured_at: 1_900_000_000,
        limits: [
          {
            limit_id: "codex",
            limit_name: "Codex",
            windows: [{ kind: "primary", used_percent: 11, window_duration_mins: 300 }],
          },
          {
            limit_id: "codex-spark",
            limit_name: "Codex Spark",
            windows: [{ kind: "primary", used_percent: 32, window_duration_mins: 300 }],
          },
        ],
      },
      "gpt-5.3-codex-spark",
    );

    expect(formatProviderUsageLimits(snapshot, 1_900_000_010)?.text).toBe("5h:32%");
  });

  it("falls back to a case-insensitive canonical bucket with displayable windows", () => {
    const snapshot = providerUsageLimitsFromCodex(
      {
        captured_at: 1_900_000_000,
        limits: [
          {
            limit_id: "special",
            limit_name: "Model One",
            windows: [{ kind: "primary", used_percent: 32, window_duration_mins: 60 }],
          },
          {
            limit_id: "CoDeX",
            windows: [{ kind: "primary", used_percent: 8, window_duration_mins: 300 }],
          },
        ],
      },
      "model-one",
    );

    expect(formatProviderUsageLimits(snapshot, 1_900_000_010)?.text).toBe("5h:8%");
  });

  it("hides malformed or unmatched Codex buckets instead of throwing or guessing", () => {
    expect(() =>
      providerUsageLimitsFromCodex(
        { captured_at: 1_900_000_000, limits: [null] } as never,
        "model-one",
      ),
    ).not.toThrow();
    expect(
      providerUsageLimitsFromCodex(
        {
          captured_at: 1_900_000_000,
          limits: [
            {
              limit_id: "unrelated",
              windows: [{ kind: "primary", used_percent: 9, window_duration_mins: 300 }],
            },
          ],
        },
        "model-one",
      ),
    ).toBeNull();
  });

  it("stops presenting a cached reading as current after one hour", () => {
    const snapshot = providerUsageLimitsFromWire({
      provider: "Claude",
      captured_at: 1_900_000_000,
      windows: [{ label: "5h", aria_label: "5 hour", used_percent: 7 }],
    });
    expect(formatProviderUsageLimits(snapshot, 1_900_003_601)).toBeNull();
  });

  it("rejects a provider snapshot from another native agent family", () => {
    const claude = providerUsageLimitsFromWire({
      provider: "Claude",
      captured_at: 1_900_000_000,
      windows: [{ label: "5h", aria_label: "5 hour", used_percent: 7 }],
    });
    expect(providerUsageLimitsMatchesSource(claude, { agentName: "codex", harness: "codex" })).toBe(
      false,
    );
    expect(
      providerUsageLimitsMatchesSource(claude, {
        agentName: "claude-native",
        harness: "claude-native",
      }),
    ).toBe(true);
  });

  it("uses pool provider_usage_limits and blocks unscoped official snapshots on routed Codex models", () => {
    const routedLimits = {
      provider: "Codex",
      scope: "Pool B",
      pool: "pool-b",
      capturedAt: 1_900_000_000,
      windows: [
        { label: "5h", ariaLabel: "5 hour", usedPercent: 14, durationMinutes: 300 },
        { label: "w", ariaLabel: "weekly", usedPercent: 27, durationMinutes: 10_080 },
      ],
    };
    expect(
      providerUsageLimitsFromCodex(
        {
          captured_at: 1_900_000_000,
          limits: [],
          pool: "pool-b",
          provider_usage_limits: routedLimits,
        },
        "route-b/model-x",
      ),
    ).toEqual(routedLimits);

    // An unscoped host snapshot (no pool metadata) must not be displayed for a routed Codex model.
    expect(
      providerUsageLimitsFromCodex(
        {
          captured_at: 1_900_000_000,
          limits: [
            {
              limit_id: "codex",
              limit_name: "Codex",
              windows: [{ kind: "primary", used_percent: 98, window_duration_mins: 300 }],
            },
          ],
        },
        "route-b/model-x",
      ),
    ).toBeNull();

    // Explicitly unmapped pool (pool: null) hides even when limits exist.
    expect(
      providerUsageLimitsFromCodex(
        {
          captured_at: 1_900_000_000,
          limits: [],
          pool: null,
          provider_usage_limits: null,
        },
        "other-route/model-x",
      ),
    ).toBeNull();
  });

  it("rejects cached Codex snapshots from another pool, untagged official cache, or before pool resolution", () => {
    const officialCached = {
      provider: "Codex",
      scope: "Codex",
      capturedAt: 1_900_000_000,
      windows: [{ label: "5h", ariaLabel: "5 hour", usedPercent: 98 }],
    };
    const officialPoolCached = { ...officialCached, pool: "pool-a" };
    const routedCached = { ...officialCached, scope: "Pool B", pool: "pool-b" };

    expect(
      providerUsageLimitsMatchesSource(officialCached, {
        agentName: "codex",
        harness: "codex-native",
        pool: "pool-b",
      }),
    ).toBe(false);
    expect(
      providerUsageLimitsMatchesSource(officialPoolCached, {
        agentName: "codex",
        harness: "codex-native",
        model: "route-b/model-x",
      }),
    ).toBe(false);
    expect(
      providerUsageLimitsMatchesSource(officialPoolCached, {
        agentName: "codex",
        harness: "codex-native",
        model: "model-x",
      }),
    ).toBe(false);
    expect(
      providerUsageLimitsMatchesSource(officialPoolCached, {
        agentName: "codex",
        harness: "codex-native",
        pool: "pool-a",
        model: "model-x",
      }),
    ).toBe(true);
    expect(
      providerUsageLimitsMatchesSource(routedCached, {
        agentName: "codex",
        harness: "codex-native",
        pool: "pool-b",
      }),
    ).toBe(true);
    expect(
      providerUsageLimitsMatchesSource(routedCached, {
        agentName: "codex",
        harness: "codex-native",
        pool: null,
      }),
    ).toBe(false);
    expect(
      providerUsageLimitsMatchesSource(officialCached, {
        agentName: "codex",
        harness: "codex-native",
        model: "route-b/model-x",
      }),
    ).toBe(false);
  });
});
