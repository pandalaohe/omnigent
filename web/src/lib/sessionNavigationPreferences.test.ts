import { beforeEach, describe, expect, it } from "vitest";

import {
  MAX_SESSION_POLLING_WINDOW_HOURS,
  readSessionNavigationPreferences,
  SESSION_NAVIGATION_STORAGE_KEY,
  shouldAdvanceAfterSend,
  shouldHideNativeServerSwitcher,
  isSessionInsidePollingWindow,
  writeSessionNavigationPreferences,
} from "./sessionNavigationPreferences";

describe("sessionNavigationPreferences", () => {
  beforeEach(() => localStorage.clear());

  it("keeps official navigation behavior when unset or corrupt", () => {
    expect(readSessionNavigationPreferences()).toEqual({
      pollingActiveWindowHours: null,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
      showTaskBoard: true,
      advanceAfterSend: "off",
    });
    localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, "{broken");
    expect(readSessionNavigationPreferences()).toEqual({
      pollingActiveWindowHours: null,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
      showTaskBoard: true,
      advanceAfterSend: "off",
    });
  });

  it("normalizes stored hours and preserves title mode", () => {
    localStorage.setItem(
      SESSION_NAVIGATION_STORAGE_KEY,
      JSON.stringify({
        pollingActiveWindowHours: MAX_SESSION_POLLING_WINDOW_HOURS + 10,
        deprioritizeBackgroundSessions: false,
        scrollToBottomOnSessionOpen: false,
        nativeMobileHeaderMode: "conversation-title",
        showGoalSessionMarkers: false,
        advanceAfterSend: "phone",
      }),
    );
    expect(readSessionNavigationPreferences()).toEqual({
      pollingActiveWindowHours: MAX_SESSION_POLLING_WINDOW_HOURS,
      deprioritizeBackgroundSessions: false,
      scrollToBottomOnSessionOpen: false,
      nativeMobileHeaderMode: "conversation-title",
      showGoalSessionMarkers: false,
      showTaskBoard: true,
      advanceAfterSend: "phone",
    });
  });

  it("normalizes unknown advanceAfterSend values to off and removes storage when back to default", () => {
    localStorage.setItem(
      SESSION_NAVIGATION_STORAGE_KEY,
      JSON.stringify({ advanceAfterSend: "desktop-only" }),
    );
    expect(readSessionNavigationPreferences().advanceAfterSend).toBe("off");

    writeSessionNavigationPreferences({
      ...readSessionNavigationPreferences(),
      advanceAfterSend: "everywhere",
    });
    expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).not.toBeNull();
    expect(readSessionNavigationPreferences().advanceAfterSend).toBe("everywhere");

    writeSessionNavigationPreferences({
      ...readSessionNavigationPreferences(),
      advanceAfterSend: "off",
    });
    expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).toBeNull();
  });

  it("removes storage when preferences return to official defaults", () => {
    writeSessionNavigationPreferences({
      pollingActiveWindowHours: 24,
      deprioritizeBackgroundSessions: false,
      scrollToBottomOnSessionOpen: false,
      nativeMobileHeaderMode: "conversation-title",
      showGoalSessionMarkers: false,
    });
    expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).not.toBeNull();

    writeSessionNavigationPreferences({
      pollingActiveWindowHours: null,
      deprioritizeBackgroundSessions: true,
      scrollToBottomOnSessionOpen: true,
      nativeMobileHeaderMode: "server",
      showGoalSessionMarkers: true,
    });
    expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).toBeNull();
  });

  it("preserves an explicit task board opt-out across writes and reloads", () => {
    localStorage.setItem(SESSION_NAVIGATION_STORAGE_KEY, JSON.stringify({ showTaskBoard: false }));
    const preferences = readSessionNavigationPreferences();
    expect(preferences.showTaskBoard).toBe(false);
    writeSessionNavigationPreferences(preferences);
    expect(localStorage.getItem(SESSION_NAVIGATION_STORAGE_KEY)).not.toBeNull();
    expect(readSessionNavigationPreferences().showTaskBoard).toBe(false);
  });
});

describe("shouldAdvanceAfterSend", () => {
  it("matches off, phone-only, and everywhere levels against device type", () => {
    expect(shouldAdvanceAfterSend(undefined, false)).toBe(false);
    expect(shouldAdvanceAfterSend(undefined, true)).toBe(false);
    expect(shouldAdvanceAfterSend("off", false)).toBe(false);
    expect(shouldAdvanceAfterSend("off", true)).toBe(false);
    expect(shouldAdvanceAfterSend("phone", false)).toBe(false);
    expect(shouldAdvanceAfterSend("phone", true)).toBe(true);
    expect(shouldAdvanceAfterSend("everywhere", false)).toBe(true);
    expect(shouldAdvanceAfterSend("everywhere", true)).toBe(true);
  });
});

describe("isSessionInsidePollingWindow", () => {
  const nowMs = 1_800_000_000_000;
  const nowSeconds = nowMs / 1000;

  it("accepts every timestamp when the window is unset", () => {
    expect(isSessionInsidePollingWindow(0, null, nowMs)).toBe(true);
  });

  it("uses updated_at seconds and includes the exact boundary", () => {
    expect(isSessionInsidePollingWindow(nowSeconds - 2 * 60 * 60, 2, nowMs)).toBe(true);
    expect(isSessionInsidePollingWindow(nowSeconds - 2 * 60 * 60 - 1, 2, nowMs)).toBe(false);
  });
});

describe("shouldHideNativeServerSwitcher", () => {
  it("uses the computed shell gate in default mode", () => {
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: true,
        sidebarOpen: false,
        headerMode: "server",
        serverSwitcherHidden: true,
      }),
    ).toBe(true);
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: false,
        sidebarOpen: true,
        headerMode: "server",
        serverSwitcherHidden: true,
      }),
    ).toBe(true);
  });

  it("shows the default-mode switcher when the computed gate allows it", () => {
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: true,
        sidebarOpen: false,
        headerMode: "server",
        serverSwitcherHidden: false,
      }),
    ).toBe(false);
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: false,
        sidebarOpen: true,
        headerMode: "server",
        serverSwitcherHidden: false,
      }),
    ).toBe(false);
  });

  it("moves the switcher off the chat and onto the open sidebar in title mode", () => {
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: true,
        sidebarOpen: false,
        headerMode: "conversation-title",
        serverSwitcherHidden: false,
      }),
    ).toBe(true);
    expect(
      shouldHideNativeServerSwitcher({
        frontmost: false,
        sidebarOpen: true,
        headerMode: "conversation-title",
        serverSwitcherHidden: true,
      }),
    ).toBe(false);
  });
});
