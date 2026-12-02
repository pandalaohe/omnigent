import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useShortcutPageContext } from "@/components/KeyboardShortcutsDialog";
import type * as CuratedOutHarnessesModule from "@/hooks/useCuratedOutHarnesses";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { writeSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import {
  resetShortcutPreference,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
import { NATIVE_CODING_AGENTS } from "@/lib/nativeCodingAgents";
import { shortcutPageGroups } from "@/lib/shortcuts/shortcutPage";
import { effectiveShortcutPageGroups } from "@/pages/settings/mergedShortcuts";
import { searchSettings, settingsSearchPath } from "@/pages/settings/search/settingsSearchIndex";

import { useSettingsSearchTargets } from "./useSettingsSearchTargets";

const curation = vi.hoisted(() => ({ curatedOut: new Set<string>() }));
vi.mock("@/hooks/useCuratedOutHarnesses", async (importOriginal) => ({
  ...(await importOriginal<typeof CuratedOutHarnessesModule>()),
  useCuratedOutHarnesses: () => curation.curatedOut,
}));

const HARNESSES = NATIVE_CODING_AGENTS.map((spec) => spec.harness);

function settingsWrapper(info: ServerInfo | "loading") {
  return ({ children }: { children: ReactNode }) => (
    <CapabilitiesContext.Provider value={info}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/settings/general"]}>{children}</MemoryRouter>
      </QueryClientProvider>
    </CapabilitiesContext.Provider>
  );
}

function searchTargets(info: ServerInfo | "loading" = "loading") {
  const wrapper = settingsWrapper(info);
  return renderHook(() => useSettingsSearchTargets(), { wrapper }).result.current;
}

/** The shortcut of every row the merged Keyboard shortcuts page lists. */
function pageShortcutIds(info: ServerInfo | "loading") {
  const wrapper = settingsWrapper(info);
  const context = renderHook(() => useShortcutPageContext(), { wrapper }).result.current;
  const groups = effectiveShortcutPageGroups(shortcutPageGroups(context), {
    environment: { mac: false },
    defaultContext: { submitWithModEnter: context.submitWithModEnter, nativeShell: context.native },
  });
  return groups.flatMap((group) => group.items.map((row) => row.shortcutId));
}

/** The harnesses search offers a row of, by their entries' harness. */
function offeredHarnesses() {
  return new Set(searchTargets().targets.flatMap((target) => target.entry.harness ?? []));
}

beforeEach(() => {
  curation.curatedOut = new Set();
});

describe("useSettingsSearchTargets and harness curation", () => {
  it("offers every harness's rows when the deployment curates none out", () => {
    expect([...offeredHarnesses()].sort()).toEqual([...HARNESSES].sort());
    expect(searchTargets().sections.has("agents")).toBe(true);
  });

  it("leaves out the rows of a harness the deployment curates out, and keeps the rest", () => {
    const [curated, ...kept] = HARNESSES;
    curation.curatedOut = new Set([curated]);
    const offered = offeredHarnesses();
    expect(offered.has(curated)).toBe(false);
    expect([...offered].sort()).toEqual([...kept].sort());
    // Its card on the grid goes too, with the card's actions; the kept harnesses' cards stay.
    const ids = searchTargets().targets.map((target) => target.entry.id);
    expect(ids).not.toContain(`harness-${curated}`);
    for (const harness of kept) expect(ids).toContain(`harness-${harness}`);
  });

  it("leaves out unavailable harness rows and their section", () => {
    curation.curatedOut = new Set(HARNESSES);
    const { targets, sections } = searchTargets();
    expect(sections.has("agents")).toBe(false);
    expect(targets.filter((target) => target.entry.id.startsWith("harness-"))).toEqual([]);
  });
});

describe("useSettingsSearchTargets and the Keyboard shortcuts page", () => {
  it("offers every row the page lists, the composer's keys included", () => {
    const { targets, shortcutRows, matchers } = searchTargets();
    const shortcutIds = targets.flatMap((target) => target.entry.shortcutId ?? []);
    expect(shortcutIds.toSorted()).toEqual(pageShortcutIds("loading").toSorted());
    expect([...shortcutRows.keys()].toSorted()).toEqual(shortcutIds.toSorted());
    expect(shortcutIds).toEqual(
      expect.arrayContaining([
        "composer.send",
        "slash.previous",
        "slash.next",
        "slash.apply",
        "response.stop",
      ]),
    );
    const downResults = searchSettings("down", targets, matchers);
    const nextSuggestion = downResults.find(
      (result) => result.target.entry.shortcutId === "slash.next",
    );
    expect(nextSuggestion).toBeDefined();
    expect(settingsSearchPath(nextSuggestion!.target)).toBe(
      "/settings/shortcuts#shortcut.slash.next",
    );
  });

  describe("when the send preference changes while Settings is open", () => {
    afterEach(() => writeSubmitWithModEnter(false));

    it("finds Send message by the new send key on the next render", () => {
      Object.defineProperty(navigator, "platform", { value: "MacIntel", configurable: true });
      const hook = renderHook(() => useSettingsSearchTargets(), {
        wrapper: settingsWrapper("loading"),
      });
      const firstForModEnter = () => {
        const { targets, matchers } = hook.result.current;
        return searchSettings("cmd enter", targets, matchers)[0]?.target.entry.shortcutId;
      };
      expect(firstForModEnter()).toBe("composer.sendWithQueue");

      writeSubmitWithModEnter(true);
      hook.rerender();
      expect(firstForModEnter()).toBe("composer.send");
    });
  });

  describe("when a shortcut is rebound while Settings is open", () => {
    afterEach(() => {
      act(() => resetShortcutPreference("commandPalette"));
    });

    it("updates shortcut key caps and chord ranking to the new binding", () => {
      Object.defineProperty(navigator, "platform", { value: "MacIntel", configurable: true });
      const hook = renderHook(() => useSettingsSearchTargets(), {
        wrapper: settingsWrapper("loading"),
      });

      act(() => {
        writeShortcutPreference("commandPalette", {
          common: [{ code: "KeyJ", modifiers: ["primary"] }],
        });
      });

      const { targets, shortcutRows, matchers } = hook.result.current;
      expect(shortcutRows.get("palette.commands")?.keys).toEqual(["⌘", "J"]);
      expect(searchSettings("cmd+j", targets, matchers)[0]?.target.entry.shortcutId).toBe(
        "palette.commands",
      );
      expect(
        searchSettings("cmd+k", targets, matchers).some(
          (result) => result.target.entry.shortcutId === "palette.commands",
        ),
      ).toBe(false);
    });
  });
});

describe("useSettingsSearchTargets and S3 moved sections", () => {
  it("finds every moved S3 setting at its new section and gates feature-flagged rows", () => {
    const enabledInfo: ServerInfo = {
      ...FALLBACK_SERVER_INFO,
      usage_board_enabled: true,
      task_board_enabled: true,
      features: { session_peer_messaging: true },
    };
    const { targets, matchers } = searchTargets(enabledInfo);
    const firstPath = (query: string) => {
      const hit = searchSettings(query, targets, matchers)[0];
      return hit ? settingsSearchPath(hit.target) : null;
    };

    expect(firstPath("Session choice")).toBe("/settings/multi-session#session-choice");
    expect(firstPath("Session collaboration")).toBe("/settings/multi-session#session-collab");
    expect(firstPath("Parent sessions")).toBe("/settings/multi-session#parent-sessions");
    expect(firstPath("Child sessions")).toBe("/settings/multi-session#child-sessions");
    expect(firstPath("Keep-warm")).toBe("/settings/multi-session#keep-warm");
    expect(firstPath("Approvals & Questions")).toBe("/settings/alerts#approvals-timeout");
    expect(firstPath("Sound alerts")).toBe("/settings/alerts#sound-alerts");
    expect(firstPath("Context limits")).toBe("/settings/usage#context-usage");
    expect(firstPath("Compact progress")).toBe("/settings/usage#compact-progress");
    expect(firstPath("Usage board")).toBe("/settings/usage#usage-settings");
    expect(firstPath("Task board")).toBe("/settings/usage#task-board-settings");
    expect(firstPath("Mobile controls")).toBe("/settings/mobile-controls#mobile-controls");
    expect(firstPath("Voice input")).toBe("/settings/general#voice-input");
    expect(firstPath("Polling window")).toBe("/settings/general#session-polling");
    expect(firstPath("Deprioritize background and Goal sessions while polling")).toBe(
      "/settings/general#session-polling:background",
    );
    expect(firstPath("Open sub-agents in the Workspace panel")).toBe(
      "/settings/general#open-subagents-in-panel",
    );

    const disabledInfo: ServerInfo = {
      ...FALLBACK_SERVER_INFO,
      usage_board_enabled: false,
      task_board_enabled: false,
      features: { session_peer_messaging: false },
    };
    const gated = searchTargets(disabledInfo).targets.map((target) => target.entry.id);
    expect(gated).not.toContain("session-collab");
    expect(gated).not.toContain("usage-settings");
    expect(gated).not.toContain("task-board-settings");
  });
});
