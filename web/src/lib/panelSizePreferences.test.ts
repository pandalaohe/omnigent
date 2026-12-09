import { afterEach, describe, expect, it } from "vitest";
import {
  readChatPreferredWidth,
  readInlinePanelChatReserveWidth,
  readPanelKindWidth,
  readPanelKindWidths,
  readPanelSharePreference,
  readPanelSizePreference,
  readPanelSizePreferences,
  readStoredChatPreferredWidth,
  resetInlinePanelWidths,
  writePanelKindWidth,
  writePanelSharePreference,
  writePanelSizePreference,
} from "./panelSizePreferences";

const STORAGE_KEY = "omnigent:panel-size-preferences";

afterEach(() => {
  localStorage.clear();
});

describe("panelSizePreferences", () => {
  it("validates chat minimum (480–1600) without changing remembered widths", () => {
    expect(readInlinePanelChatReserveWidth()).toBe(875);
    writePanelSizePreference("inlinePanelWideWidthPx", 840);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 1400);
    expect(readInlinePanelChatReserveWidth()).toBe(1400);
    for (const invalid of [0, 479, 1601, 600.5, NaN]) {
      writePanelSizePreference("inlinePanelChatReserveWidthPx", invalid);
      expect(readInlinePanelChatReserveWidth()).toBe(1400);
    }
    expect(readPanelSizePreference("inlinePanelWideWidthPx")).toBe(840);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", null);
    expect(readInlinePanelChatReserveWidth()).toBe(875);
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ inlinePanelChatReserveWidthPx: 2000 }));
    expect(readInlinePanelChatReserveWidth()).toBe(875);
  });

  it("validates chat preferred (480–2400) and reads it as max(preferred, minimum)", () => {
    expect(readStoredChatPreferredWidth()).toBe(900);
    expect(readChatPreferredWidth()).toBe(900);

    writePanelSizePreference("chatPreferredWidthPx", 1200);
    expect(readStoredChatPreferredWidth()).toBe(1200);
    expect(readChatPreferredWidth()).toBe(1200);

    for (const invalid of [0, 479, 2401, 900.5, NaN]) {
      writePanelSizePreference("chatPreferredWidthPx", invalid);
      expect(readStoredChatPreferredWidth()).toBe(1200);
    }

    // When chat minimum exceeds chat preferred, effective preferred floors at minimum.
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 1400);
    expect(readStoredChatPreferredWidth()).toBe(1200);
    expect(readChatPreferredWidth()).toBe(1400);

    writePanelSizePreference("chatPreferredWidthPx", null);
    expect(readStoredChatPreferredWidth()).toBe(900);
    expect(readChatPreferredWidth()).toBe(1400);
  });

  it("persists per-kind widths and preserves them across unrelated width writes", () => {
    writePanelKindWidth("subagents", 700);
    writePanelKindWidth("files", 800);
    writePanelSizePreference("sidebarWidthPx", 300);
    writePanelSharePreference("filesTreeShare", 0.35);

    expect(readPanelKindWidths()).toEqual({ subagents: 700, files: 800 });
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(readPanelKindWidth("browser")).toBeNull();
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(300);
    expect(readPanelSharePreference("filesTreeShare")).toBe(0.35);

    writePanelKindWidth("subagents", null);
    expect(readPanelKindWidths()).toEqual({ files: 800 });
    writePanelKindWidth("files", null);
    expect(readPanelSizePreferences().inlinePanelKindWidthsPx).toBeUndefined();
  });

  it("drops invalid kind keys and widths independently on read", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        sidebarWidthPx: 300,
        inlinePanelKindWidthsPx: {
          subagents: 700,
          files: -50,
          unknownKind: 900,
          browser: "wide",
        },
      }),
    );
    expect(readPanelSizePreferences()).toEqual({
      sidebarWidthPx: 300,
      inlinePanelKindWidthsPx: { subagents: 700 },
    });
  });

  it("resets only inline panel widths without touching sidebar, tree shares, or chat widths", () => {
    writePanelKindWidth("subagents", 700);
    writePanelSizePreference("inlinePanelWidthPx", 460);
    writePanelSizePreference("inlinePanelWideWidthPx", 840);
    writePanelSizePreference("inlinePanelBrowserWidthPx", 1024);
    writePanelSizePreference("sidebarWidthPx", 300);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 900);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    writePanelSizePreference("dockedFileTreeWidthPx", 380);
    writePanelSharePreference("filesTreeShare", 0.3);

    resetInlinePanelWidths();

    expect(readPanelSizePreferences()).toEqual({
      sidebarWidthPx: 300,
      inlinePanelChatReserveWidthPx: 900,
      chatPreferredWidthPx: 1200,
      dockedFileTreeWidthPx: 380,
      filesTreeShare: 0.3,
    });
  });

  it("returns an empty object when nothing is stored", () => {
    expect(readPanelSizePreferences()).toEqual({});
  });

  it("round-trips valid widths and preserves unrelated fields", () => {
    writePanelSizePreference("pushPanelWidthPx", 840);
    writePanelSizePreference("inlinePanelWidthPx", 420);

    expect(readPanelSizePreferences()).toEqual({
      pushPanelWidthPx: 840,
      inlinePanelWidthPx: 420,
    });
  });

  it("round-trips the wide inline panel width alongside the others", () => {
    writePanelSizePreference("inlinePanelWidthPx", 420);
    writePanelSizePreference("inlinePanelWideWidthPx", 840);

    expect(readPanelSizePreferences()).toEqual({
      inlinePanelWidthPx: 420,
      inlinePanelWideWidthPx: 840,
    });
  });

  it("drops an invalid wide width while valid siblings survive", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ pushPanelWidthPx: 700, inlinePanelWideWidthPx: -5 }),
    );
    expect(readPanelSizePreferences()).toEqual({ pushPanelWidthPx: 700 });
    expect(readPanelSizePreference("inlinePanelWideWidthPx")).toBeNull();

    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ inlinePanelWidthPx: 500, inlinePanelWideWidthPx: "x" }),
    );
    expect(readPanelSizePreferences()).toEqual({ inlinePanelWidthPx: 500 });
  });

  it("keeps the browser target independent of file and normal widths", () => {
    writePanelSizePreference("inlinePanelWidthPx", 420);
    writePanelSizePreference("inlinePanelWideWidthPx", 840);
    writePanelSizePreference("inlinePanelBrowserWidthPx", 1024);
    expect(readPanelSizePreferences()).toEqual({
      inlinePanelWidthPx: 420,
      inlinePanelWideWidthPx: 840,
      inlinePanelBrowserWidthPx: 1024,
    });
    writePanelSizePreference("inlinePanelBrowserWidthPx", null);
    expect(readPanelSizePreference("inlinePanelBrowserWidthPx")).toBeNull();
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ inlinePanelBrowserWidthPx: "wide", inlinePanelWidthPx: 420 }),
    );
    expect(readPanelSizePreferences()).toEqual({ inlinePanelWidthPx: 420 });
  });

  it("ignores malformed JSON", () => {
    localStorage.setItem(STORAGE_KEY, "}{not json");
    expect(readPanelSizePreferences()).toEqual({});
  });

  it("validates each field independently", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        pushPanelWidthPx: 700,
        inlinePanelWidthPx: -1,
        commentsPanelWidthPx: "wide",
        filesTreeWidthPx: 300,
        dockedFileTreeWidthPx: 420,
        unknownWidthPx: 9,
      }),
    );

    expect(readPanelSizePreferences()).toEqual({
      pushPanelWidthPx: 700,
      filesTreeWidthPx: 300,
      dockedFileTreeWidthPx: 420,
    });
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBeNull();
    expect(readPanelSizePreference("filesTreeWidthPx")).toBe(300);
    expect(readPanelSizePreference("dockedFileTreeWidthPx")).toBe(420);
  });

  it("keeps a tree's share of its page apart from pixel widths, each kept by the other's writes", () => {
    writePanelSharePreference("filesTreeShare", 0.3);
    writePanelSizePreference("pushPanelWidthPx", 840);
    writePanelSharePreference("pullRequestReviewTreeShare", 0.25);

    expect(readPanelSizePreferences()).toEqual({
      filesTreeShare: 0.3,
      pushPanelWidthPx: 840,
      pullRequestReviewTreeShare: 0.25,
    });
    expect(readPanelSharePreference("changesReviewTreeShare")).toBeNull();
    writePanelSharePreference("filesTreeShare", null);
    expect(readPanelSharePreference("filesTreeShare")).toBeNull();
    expect(readPanelSharePreference("pullRequestReviewTreeShare")).toBe(0.25);
  });

  it("drops a share outside 0 to 1, on read and on write", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        filesTreeShare: 1,
        changesReviewTreeShare: 0,
        pullRequestReviewTreeShare: 0.4,
      }),
    );
    expect(readPanelSizePreferences()).toEqual({ pullRequestReviewTreeShare: 0.4 });
    writePanelSharePreference("filesTreeShare", 1.5);
    writePanelSharePreference("changesReviewTreeShare", Number.NaN);
    expect(readPanelSharePreference("filesTreeShare")).toBeNull();
    expect(readPanelSharePreference("changesReviewTreeShare")).toBeNull();
  });
});
