import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Host } from "@/hooks/useHosts";
import { patchHostColor, readHostColorPreferences } from "./hostColorPreferences";
import { hostDisplayName, resolveHostBadge } from "./hostColors";
import {
  HOST_BADGES_STORAGE_KEY,
  isHostBadgeCustomized,
  patchHostBadge,
  readHostBadgePreferences,
  resetHostBadgeAndColor,
  validateHostBadgeLabel,
} from "./hostBadgePreferences";
import * as userPreferencesSync from "./userPreferencesSync";

vi.mock("./userPreferencesSync", async (importOriginal) => {
  const actual = await importOriginal<typeof userPreferencesSync>();
  return {
    ...actual,
    queueUserPreferencePatch: vi.fn(),
  };
});

function makeHost(host_id: string, name: string, sandbox_provider: string | null = null): Host {
  return {
    host_id,
    name,
    owner: "alice",
    status: "online",
    sandbox_provider,
  };
}

describe("hostBadgePreferences", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(userPreferencesSync.queueUserPreferencePatch).mockClear();
  });

  it("validates short labels (empty allowed, non-empty matches agent badge rules)", () => {
    expect(validateHostBadgeLabel("")).toBeNull();
    expect(validateHostBadgeLabel("   ")).toBeNull();
    expect(validateHostBadgeLabel("T")).toBeNull();
    expect(validateHostBadgeLabel("HD")).toBeNull();
    expect(validateHostBadgeLabel("ABC")).toBeTruthy();
    expect(validateHostBadgeLabel("a b")).toBeTruthy();
  });

  it("queues only the edited host key on patch and clears both stores on reset", () => {
    patchHostBadge("host-1", { pattern: "dashed", label: "T1" });
    patchHostBadge("host-2", { pattern: "dotted" });

    expect(readHostBadgePreferences()).toEqual({
      "host-1": { pattern: "dashed", label: "T1" },
      "host-2": { pattern: "dotted" },
    });
    expect(userPreferencesSync.queueUserPreferencePatch).toHaveBeenNthCalledWith(1, "host_badges", {
      "host-1": { pattern: "dashed", label: "T1" },
    });
    expect(userPreferencesSync.queueUserPreferencePatch).toHaveBeenNthCalledWith(2, "host_badges", {
      "host-2": { pattern: "dotted" },
    });
    expect(localStorage.getItem(HOST_BADGES_STORAGE_KEY)).toBeTruthy();

    patchHostColor("host-1", "blue");
    expect(
      isHostBadgeCustomized("host-1", readHostColorPreferences(), readHostBadgePreferences()),
    ).toBe(true);

    resetHostBadgeAndColor("host-1");
    expect(readHostColorPreferences()["host-1"]).toBe("auto");
    expect(readHostBadgePreferences()["host-1"]).toEqual({ pattern: "auto", label: "" });
    expect(
      isHostBadgeCustomized("host-1", readHostColorPreferences(), readHostBadgePreferences()),
    ).toBe(false);
  });

  it("deterministically assigns distinct border patterns when unset hosts share a colour", () => {
    const hosts = [
      makeHost("host-a", "alpha"),
      makeHost("host-b", "beta"),
      makeHost("host-c", "gamma"),
    ];
    // Force all three hosts to the same colour so collision rotation triggers.
    const colors = { "host-a": "purple", "host-b": "purple", "host-c": "purple" } as const;

    const badgeA = resolveHostBadge("host-a", "alpha", hosts, colors, {});
    const badgeB = resolveHostBadge("host-b", "beta", hosts, colors, {});
    const badgeC = resolveHostBadge("host-c", "gamma", hosts, colors, {});

    expect(badgeA.pattern).toBe("solid");
    expect(badgeB.pattern).toBe("dashed");
    expect(badgeC.pattern).toBe("dotted");

    // When host-a explicitly picks "dashed", host-b rotates past claimed "dashed" -> "solid".
    const updatedB = resolveHostBadge("host-b", "beta", hosts, colors, {
      "host-a": { pattern: "dashed" },
    });
    expect(updatedB.pattern).toBe("solid");
    expect(updatedB.isAutoPattern).toBe(true);
  });

  it("rotates automatic patterns when sandbox hosts share a provider display label", () => {
    const hosts = [
      makeHost("sandbox-a", "worker-alpha", "modal"),
      makeHost("sandbox-b", "worker-beta", "modal"),
    ];

    const badgeA = resolveHostBadge(
      "sandbox-a",
      hostDisplayName("sandbox-a", hosts[0]),
      hosts,
      {},
      {},
    );
    const badgeB = resolveHostBadge(
      "sandbox-b",
      hostDisplayName("sandbox-b", hosts[1]),
      hosts,
      {},
      {},
    );

    expect(badgeA.color.key).toBe(badgeB.color.key);
    expect(badgeA.pattern).toBe("solid");
    expect(badgeB.pattern).toBe("dashed");
  });
});
