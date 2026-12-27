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
import { buildMergedShortcutGroups } from "@/pages/settings/mergedShortcuts";
import { searchSettings, settingsSearchPath } from "@/pages/settings/search/settingsSearchIndex";
import {
  editableShortcutSettingsEntry,
  shortcutSettingsEntry,
} from "@/pages/settings/search/shortcutEntries";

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

/** Read the editor's rows with the same feature switches that decide what it lists. */
function pageShortcutEntries(info: ServerInfo | "loading") {
  const wrapper = settingsWrapper(info);
  const context = renderHook(() => useShortcutPageContext(), { wrapper }).result.current;
  return buildMergedShortcutGroups(shortcutPageGroups(context), context).flatMap((group) =>
    group.items.map((item) =>
      item.kind === "editable"
        ? editableShortcutSettingsEntry(item.actionId, group.label)
        : shortcutSettingsEntry({ ...item.row, editable: false }, { title: group.label }),
    ),
  );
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
    // Only the offered harnesses' detail pages appear in search.
    const ids = searchTargets().targets.map((target) => target.entry.id);
    expect(ids).not.toContain(`harness-${curated}-detail`);
    for (const harness of kept) expect(ids).toContain(`harness-${harness}-detail`);
  });

  it("leaves out unavailable harness rows and their section", () => {
    curation.curatedOut = new Set(HARNESSES);
    const { targets, sections } = searchTargets();
    expect(sections.has("agents")).toBe(false);
    expect(targets.filter((target) => target.entry.id.startsWith("harness-"))).toEqual([]);
  });

  it("keeps the Agents search for install-only servers without native harnesses", () => {
    curation.curatedOut = new Set(HARNESSES);
    const { targets, sections } = searchTargets({ ...FALLBACK_SERVER_INFO, agent_install: true });
    expect(sections.has("agents")).toBe(true);
    expect(targets.some((target) => target.key === "custom-agents-list:search")).toBe(true);
  });
});

describe("useSettingsSearchTargets and the Keyboard shortcuts page", () => {
  it("offers every row the page lists, the composer's keys included", () => {
    const { targets, shortcutRows, matchers } = searchTargets();
    const entries = pageShortcutEntries("loading");
    const shortcutIds = targets.flatMap(({ entry, part }) =>
      part === undefined ? (entry.shortcutId ?? []) : [],
    );
    expect(shortcutIds.toSorted()).toEqual(
      entries.flatMap((entry) => entry.shortcutId ?? []).toSorted(),
    );
    expect([...shortcutRows.keys()].toSorted()).toEqual(shortcutIds.toSorted());
    // A binding has one page row and a separate target for each editable control.
    const keys = targets
      .filter(
        ({ entry }) => entry.shortcutId !== undefined || entry.id.startsWith("shortcut-action."),
      )
      .map(({ key }) => key);
    expect(new Set(keys).size).toBe(keys.length);
    expect(keys.toSorted()).toEqual(
      entries
        .flatMap(({ id, parts }) => [
          id,
          ...Object.keys(parts ?? {}).map((part) => `${id}:${part}`),
        ])
        .toSorted(),
    );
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
