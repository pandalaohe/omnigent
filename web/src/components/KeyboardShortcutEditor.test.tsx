import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { KeyboardShortcutEditor } from "./KeyboardShortcutEditor";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { createPromptSnippet } from "@/lib/promptSnippetPreferences";
import {
  isShortcutRecordingActive,
  readKeyboardShortcutPreferences,
  readMacWindowsKeyPositions,
  resolveShortcutBindings,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import {
  readMobileAssistantPreferences,
  writeMobileAssistantPreferences,
} from "@/lib/mobileAssistantPreferences";
import { useLocation, useNavigate } from "@/lib/routing";
import { readTerminalKeyboardPreferences } from "@/lib/terminalKeyboardPreferences";
import { resolveTerminalKeys } from "@/lib/terminalKeys";
import { SHORTCUT_CATEGORIES_ENTRY } from "@/pages/settings/search/catalog/shortcuts";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";

let navigate: ReturnType<typeof useNavigate> = () => {};
let location: ReturnType<typeof useLocation>;
function Navigator() {
  navigate = useNavigate();
  location = useLocation();
  return null;
}

function actionRow(label: string): HTMLElement {
  const row = screen.getByText(label).closest('[data-testid^="shortcut-editor-row-"]');
  expect(row).toBeTruthy();
  return row as HTMLElement;
}

function renderEditor(initialEntry = "/settings/shortcuts") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Navigator />
      <KeyboardShortcutEditor />
    </MemoryRouter>,
  );
}

function renderExpandedEditor(category = "general") {
  const view = renderEditor(`/settings/shortcuts?tab=${category}`);
  view.container
    .querySelectorAll<HTMLElement>('[role="tabpanel"]:not([hidden]) details:not([open]) > summary')
    .forEach((summary) => fireEvent.click(summary));
  return view;
}

const tabsInfo = { ...FALLBACK_SERVER_INFO, features: { workspace_sidebar_v2: true } };

function renderFileShortcut(label: string) {
  render(
    <CapabilitiesContext.Provider value={tabsInfo}>
      <MemoryRouter initialEntries={["/settings/shortcuts"]}>
        <KeyboardShortcutEditor />
      </MemoryRouter>
    </CapabilitiesContext.Provider>,
  );
  fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
    target: { value: label },
  });
  return within(actionRow(label));
}

describe("KeyboardShortcutEditor", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    resetUserPreferencesSyncForTests();
    localStorage.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("opens common groups by default, keeps specialized groups folded, and opens search matches", () => {
    const { container } = renderEditor();
    const groups = [...container.querySelectorAll("details")];
    const tabList = screen.getByRole("tablist", { name: "Shortcut categories" });
    const categoryItem = tabList.closest("[data-settings-item]");
    expect(categoryItem).toHaveTextContent(SHORTCUT_CATEGORIES_ENTRY.label);
    const tabs = within(tabList);
    expect(tabs.getAllByRole("tab")).toHaveLength(6);
    for (const tab of tabs.getAllByRole("tab")) {
      const panelId = tab.getAttribute("aria-controls");
      expect(document.getElementById(panelId ?? "")?.closest("[data-settings-item]")).toBe(
        categoryItem,
      );
    }
    expect(tabs.getByRole("tab", { name: /^General \d+$/, selected: true })).toBeVisible();
    expect(screen.getByRole("tabpanel")).toHaveTextContent("Start a new session");
    expect(screen.getByTestId("shortcut-editor-row-pollSessions")).not.toBeVisible();
    expect(groups).toHaveLength(8);
    const openSummaries = groups
      .filter((group) => group.open)
      .map((group) => group.querySelector("summary")?.textContent);
    expect(openSummaries).toEqual(["General", "In chats", "Navigation", "View"]);
    const closedSummaries = groups
      .filter((group) => !group.open)
      .map((group) => group.querySelector("summary")?.textContent);
    expect(closedSummaries).toEqual([
      "Slash commands· while the suggestions menu is open",
      "Question cards· while a question card has focus",
      "Workspace sidebar",
      "Terminal",
    ]);
    groups.forEach((group) => {
      expect(group.className).toContain("px-3");
      expect(group.className).toContain("py-2");
      expect(group.className).toContain("mb-2");
      const summary = group.querySelector("summary");
      expect(summary).not.toBeNull();
      expect(summary?.className).not.toContain("min-h-8");
    });
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    expect(search).toHaveAttribute("placeholder", "Name or keys");
    fireEvent.change(search, {
      target: { value: "poll sessions" },
    });
    const pollRow = screen.getByTestId("shortcut-editor-row-pollSessions");
    expect(screen.getByRole("heading", { name: "All results" })).toBeVisible();
    expect(screen.queryByRole("tablist", { name: "Shortcut categories" })).toBeNull();
    expect(pollRow.className).toContain("py-1.5");
    expect(pollRow.className).toContain("last:pb-0");
    expect(pollRow.firstElementChild?.className).not.toContain("min-h-9");
    expect(pollRow.firstElementChild?.className).toContain("phone:gap-5");
    expect(
      screen.getByRole("button", { name: "Record common shortcut for Poll sessions" }),
    ).toBeVisible();
    expect(
      screen
        .getByLabelText("Polling window")
        .closest('[data-testid="shortcut-editor-row-pollSessions"]'),
    ).not.toBeNull();
    expect(screen.queryByTestId("shortcut-editor-row-newSession")).toBeNull();
    expect(
      screen.queryByRole("switch", { name: "Scroll to the bottom when opening a session" }),
    ).toBeNull();
  });

  it("searches across categories, then returns to the selected tab when both filters are off", () => {
    renderEditor("/settings/shortcuts?tab=chats");
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    fireEvent.change(search, { target: { value: "session" } });
    expect(screen.getByTestId("shortcut-editor-row-newSession")).toBeVisible();
    expect(screen.getByTestId("shortcut-editor-row-pollSessions")).toBeVisible();
    fireEvent.click(screen.getByRole("switch", { name: "Changed only" }));
    fireEvent.change(search, { target: { value: "" } });
    expect(screen.getByRole("heading", { name: "All results" })).toBeVisible();
    fireEvent.click(screen.getByRole("switch", { name: "Changed only" }));
    expect(screen.getByRole("tab", { name: /^In chats \d+$/, selected: true })).toBeVisible();
  });

  it("records, disables, and resets a registry action and names conflicts", () => {
    const label = "Mark current session unread or read";
    renderEditor();
    const row = actionRow(label);
    const record = () =>
      fireEvent.click(
        within(row).getByRole("button", { name: `Record common shortcut for ${label}` }),
      );
    record();
    fireEvent.keyDown(window, { key: "k", code: "KeyK", ctrlKey: true });
    expect(screen.getByRole("alert")).toHaveTextContent("Open command palette");
    record();
    fireEvent.keyDown(window, { key: "F8", code: "F8" });
    expect(readKeyboardShortcutPreferences().actions["session.toggleUnread"]?.common).toEqual([
      { code: "F8", modifiers: [] },
    ]);
    fireEvent.click(within(row).getByRole("switch", { name: `Disable ${label} shortcut` }));
    expect(readKeyboardShortcutPreferences().actions["session.toggleUnread"]?.enabled).toBe(false);
    fireEvent.click(
      within(row).getByRole("button", { name: `Restore default shortcut for ${label}` }),
    );
    expect(readKeyboardShortcutPreferences().actions["session.toggleUnread"]).toBeUndefined();
  });

  it.each([
    ["Save", { key: "s", code: "KeyS", ctrlKey: true }],
    ["Save", { key: "s", code: "Semicolon", ctrlKey: true }],
    ["Indent", { key: "Tab", code: "Tab" }],
  ] as const)("protects the file editor %s key from Delete lines (%o)", (label, key) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    const row = renderFileShortcut("Delete lines");
    fireEvent.click(row.getByRole("button", { name: "Record common shortcut for Delete lines" }));
    fireEvent.keyDown(window, key);
    expect(screen.getByRole("alert")).toHaveTextContent(label);
    expect(readKeyboardShortcutPreferences().actions["file.deleteLines"]).toBeUndefined();
  });

  it("refuses a restore that would take another file command's shortcut", () => {
    writeShortcutPreference("file.goToLine", {
      common: [{ code: "F9", modifiers: [] }],
      platformOverrides: { linux: [{ code: "F10", modifiers: [] }] },
    });
    writeShortcutPreference("file.foldAll", { common: [{ code: "KeyG", modifiers: ["control"] }] });
    const row = renderFileShortcut("Go to line");
    for (const target of ["Linux", "default"]) {
      fireEvent.click(
        row.getByRole("button", { name: `Restore ${target} shortcut for Go to line` }),
      );
      expect(screen.getByRole("alert")).toHaveTextContent("Fold all");
      expect(resolveShortcutBindings("file.goToLine", "linux")[0]?.code).toBe("F10");
      expect(resolveShortcutBindings("file.goToLine", "windows")[0]?.code).toBe("F9");
    }
  });

  it("refuses unsupported desktop keys and preserves the previous menu binding", () => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      editableMenuShortcuts: true,
      onDesktopCommand: vi.fn(),
      setDesktopCommandState: vi.fn(),
    });
    try {
      writeShortcutPreference("window.close", { common: [{ code: "F9", modifiers: [] }] });
      renderEditor();
      fireEvent.click(
        screen.getByRole("button", { name: "Record common shortcut for Close window" }),
      );
      fireEvent.keyDown(window, { code: "Numpad1", key: "1", ctrlKey: true });
      expect(screen.getByRole("alert")).toHaveTextContent(/desktop menu/i);
      expect(resolveShortcutBindings("window.close")[0]?.code).toBe("F9");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("prevents recording a key that cannot sync to the native Find menu", () => {
    const row = renderFileShortcut("Find in file");
    fireEvent.click(row.getByRole("button", { name: "Record common shortcut for Find in file" }));
    fireEvent.keyDown(window, { key: "1", code: "Numpad1", ctrlKey: true });
    expect(screen.getByRole("alert")).toHaveTextContent(/desktop menu/i);
    expect(readKeyboardShortcutPreferences().actions["find.open"]).toBeUndefined();
  });

  it("checks the distinct native accelerator when restoring New session", () => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      editableMenuShortcuts: true,
      onDesktopCommand: vi.fn(),
      setDesktopCommandState: vi.fn(),
    });
    try {
      writeShortcutPreference("newSession", { common: [{ code: "F9", modifiers: [] }] });
      writeShortcutPreference("newWindow", {
        platformOverrides: { macos: [{ code: "KeyN", modifiers: ["primary"] }] },
      });
      renderEditor();
      fireEvent.click(
        screen.getByRole("button", { name: "Restore default shortcut for Start a new session" }),
      );
      expect(screen.getByRole("alert")).toHaveTextContent("New window");
      expect(resolveShortcutBindings("newSession", "macos")[0]?.code).toBe("F9");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("keeps native Find read-only in an older desktop shell", () => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      onDesktopCommand: vi.fn(),
      setDesktopCommandState: vi.fn(),
    });
    try {
      renderEditor();
      fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
        target: { value: "Find in file" },
      });
      expect(screen.getByText("Find in file")).toBeVisible();
      expect(screen.queryByTestId("shortcut-editor-row-find.open")).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("clears both filters, opens and focuses a View shortcut, and restores filters on Back", async () => {
    renderEditor("/settings/shortcuts?host=example-host&tab=chats");
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    const changed = screen.getByRole("switch", { name: "Changed only" });
    fireEvent.change(search, { target: { value: "model" } });
    fireEvent.click(changed);
    const hash = "#shortcut.view.mode";
    const path = `/settings/shortcuts?host=example-host&tab=chats${hash}`;
    act(() => navigate(path));
    expect(search).toHaveValue("");
    expect(changed).not.toBeChecked();
    expect(screen.getByRole("tab", { name: /^View \d+$/, selected: true })).toBeVisible();
    const row = screen.getByTestId("shortcut-editor-row-toggleViewMode");
    expect(row.closest("details")).toHaveAttribute("open");
    expect(row).toContainElement(document.activeElement as HTMLElement);

    act(() => navigate(-1));
    expect(search).toHaveValue("model");
    expect(changed).toBeChecked();
    act(() => navigate(1));
    expect(screen.getByRole("tab", { name: /^View \d+$/, selected: true })).toBeVisible();
    expect(screen.getByTestId("shortcut-editor-row-toggleViewMode")).toContainElement(
      document.activeElement as HTMLElement,
    );

    await userEvent.click(screen.getByRole("tab", { name: /^General \d+$/ }));
    expect(location.search).toBe("?host=example-host&tab=general");
    expect(location.hash).toBe("");
    act(() => navigate(path));
    expect(screen.getByRole("tab", { name: /^View \d+$/, selected: true })).toBeVisible();
    expect(screen.getByTestId("shortcut-editor-row-toggleViewMode")).toContainElement(
      document.activeElement as HTMLElement,
    );
  });

  it("restores both saved filters on a history entry that has its own reveal hash", () => {
    const first = "/settings/shortcuts#shortcut.session.new";
    const second = "/settings/shortcuts#shortcut.view.mode";
    renderEditor(first);
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    const changed = screen.getByRole("switch", { name: "Changed only" });
    fireEvent.change(search, { target: { value: "model" } });
    fireEvent.click(changed);

    act(() => navigate(second));
    expect(search).toHaveValue("");
    expect(changed).not.toBeChecked();
    act(() => navigate(-1));
    expect(location.hash).toBe("#shortcut.session.new");
    expect(search).toHaveValue("model");
    expect(changed).toBeChecked();
    act(() => navigate(1));
    expect(search).toHaveValue("");
    expect(changed).not.toBeChecked();
  });

  it("closes a hidden mobile key sheet and stops recording when Back restores a shortcut", async () => {
    renderEditor("/settings/shortcuts#shortcut.view.mode");
    act(() => navigate("/settings/shortcuts?tab=mobile"));
    await userEvent.click(screen.getByRole("tab", { name: "Native terminal" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Add key" }).at(-1)!);
    const dialog = screen.getByRole("dialog", { name: "Add terminal key" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Record" }));
    expect(isShortcutRecordingActive()).toBe(true);

    act(() => navigate(-1));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(isShortcutRecordingActive()).toBe(false);
    expect(screen.getByTestId("shortcut-editor-row-toggleViewMode")).toHaveFocus();
    act(() => navigate(1));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("tab", { name: "Native terminal", selected: true })).toBeVisible();
  });

  it("closes a recording sheet on Back even when restored filters keep Mobile controls visible", async () => {
    renderEditor("/settings/shortcuts#shortcut.view.mode");
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    fireEvent.change(search, { target: { value: "terminal" } });
    expect(screen.getByRole("heading", { name: "Mobile controls" })).toBeVisible();
    act(() => navigate("/settings/shortcuts#shortcut.session.new"));
    await userEvent.click(screen.getByRole("tab", { name: /^Mobile controls \d+$/ }));
    fireEvent.click(screen.getAllByRole("button", { name: "Add key" }).at(-1)!);
    const dialog = screen.getByRole("dialog", { name: "Add terminal key" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Record" }));
    expect(isShortcutRecordingActive()).toBe(true);

    act(() => navigate(-1));
    expect(search).toHaveValue("terminal");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(isShortcutRecordingActive()).toBe(false);
    expect(screen.getByRole("heading", { name: "Mobile controls" })).toBeVisible();
    expect(screen.getByTestId("shortcut-editor-row-toggleViewMode")).toHaveFocus();
  });

  it("finds a saved mobile key by its label, decoded chord, or displayed sequence", () => {
    const preferences = readMobileAssistantPreferences();
    const { keys } = resolveTerminalKeys({ ...preferences });
    keys.shell.bottom.keys.push({
      id: "build",
      label: "Build",
      width: 2,
      display: "text",
      action: { type: "send", send: "^B" },
    });
    keys.native.bottom.keys.push({
      id: "native-check",
      label: "Native Check",
      width: 2,
      display: "text",
      action: { type: "send", send: "^G" },
    });
    writeMobileAssistantPreferences({ ...preferences, terminalKeys: keys });
    renderEditor();
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    for (const query of ["Build", "Ctrl+B", "^B"]) {
      fireEvent.change(search, { target: { value: query } });
      expect(screen.getByRole("heading", { name: "All results" })).toBeVisible();
      expect(screen.getByRole("button", { name: /^Edit Build, / })).toBeVisible();
    }
    fireEvent.change(search, { target: { value: "Ctrl+G" } });
    expect(screen.getByRole("tab", { name: "Native terminal", selected: true })).toBeVisible();
    expect(screen.getByRole("button", { name: /^Edit Native Check, / })).toBeVisible();
    fireEvent.change(search, { target: { value: "nonexistent mobile key" } });
    expect(screen.queryByRole("button", { name: /^Edit Build, / })).toBeNull();
  });

  it("ignores object field order for Changed only but detects a reordered mobile key row", () => {
    const preferences = readMobileAssistantPreferences();
    const { keys } = resolveTerminalKeys({ ...preferences });
    const { top, bottom, enabled } = keys.shell;
    keys.shell = { bottom, top, enabled };
    writeMobileAssistantPreferences({ ...preferences, terminalKeys: keys });
    renderEditor();
    fireEvent.click(screen.getByRole("switch", { name: "Changed only" }));
    expect(screen.queryByRole("heading", { name: "Mobile controls" })).toBeNull();

    act(() => {
      keys.shell.top = { ...top, keys: [...top.keys].reverse() };
      writeMobileAssistantPreferences({ ...preferences, terminalKeys: keys });
    });
    expect(screen.getByRole("heading", { name: "Mobile controls" })).toBeVisible();
  });

  it.each([
    ["\\eb", "Alt+B"],
    ["\\x02", "^B"],
  ])("finds mobile sequence %s using %s even after its key is renamed", (send, query) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Linux x86_64");
    const preferences = readMobileAssistantPreferences();
    const { keys } = resolveTerminalKeys({ ...preferences });
    keys.shell.bottom.keys.push({
      id: "custom-check",
      label: "Custom Check",
      width: 2,
      display: "text",
      action: { type: "send", send },
    });
    writeMobileAssistantPreferences({ ...preferences, terminalKeys: keys });
    renderEditor();
    fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
      target: { value: query },
    });
    expect(screen.getByRole("button", { name: /^Edit Custom Check, / })).toBeVisible();
  });

  it.each(["click", "Enter", "Space"])(
    "normalizes the URL when reactivating a revealed tab with %s",
    async (activation) => {
      renderEditor("/settings/shortcuts?host=example-host&tab=chats#shortcut.view.mode");
      const tab = screen.getByRole("tab", { name: /^View \d+$/, selected: true });
      if (activation === "click") await userEvent.click(tab);
      else {
        tab.focus();
        await userEvent.keyboard(activation === "Enter" ? "{Enter}" : " ");
      }
      expect(location.search).toBe("?host=example-host&tab=view");
      expect(location.hash).toBe("");
    },
  );

  it("matches by name, group or typed chord, keeps IME Escape safe, and reveals Settings search targets", async () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const { container } = renderEditor();
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });

    // Registry and fork actions share the same list.
    expect(screen.getAllByText("Open command palette")).toHaveLength(1);
    expect(
      document.querySelector('[data-settings-item="shortcut.session.toggleUnread"]'),
    ).toHaveTextContent("Mark current session unread or read");

    // Chord matching (macOS glyph).
    fireEvent.change(search, { target: { value: "⌘K" } });
    expect(screen.getByTestId("shortcut-editor-row-commandPalette")).toBeVisible();
    expect(screen.queryByTestId("shortcut-editor-row-newSession")).toBeNull();

    // IME Escape leaves the query alone; plain Escape clears it and restores default folds.
    fireEvent.keyDown(search, { key: "Escape", isComposing: true });
    fireEvent.keyDown(search, { key: "Escape", keyCode: 229 });
    expect(search).toHaveValue("⌘K");
    fireEvent.keyDown(search, { key: "Escape" });
    expect(search).toHaveValue("");
    expect(container.querySelectorAll("details[open]")).toHaveLength(4);

    // Group matching opens matching groups.
    fireEvent.change(search, { target: { value: "slash commands" } });
    expect(screen.getByTestId("shortcut-editor-row-applySuggestion")).toBeVisible();
    expect(screen.queryByTestId("shortcut-editor-row-commandPalette")).toBeNull();

    // Empty search state matches upstream copy.
    fireEvent.change(search, { target: { value: "no such shortcut" } });
    expect(screen.getByRole("status")).toHaveTextContent("No shortcuts match “no such shortcut”");

    // A Settings search link clears filters and opens even a folded group so the row can reveal.
    act(() => navigate("/settings/shortcuts#shortcut.slash.apply"));
    expect(search).toHaveValue("");
    const slashRow = document.querySelector('[data-settings-item="shortcut.slash.apply"]');
    expect(slashRow).not.toBeNull();
    expect(slashRow?.closest("details")).toHaveAttribute("open");
  });

  it("shows the physical line-start keys for the active terminal modifier map", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    renderEditor("/settings/shortcuts?tab=menus");
    const summary = screen.getByText("Terminal", { selector: "summary" });
    fireEvent.click(summary);
    const terminal = within(summary.parentElement!);
    const preset = terminal.getByRole("combobox", { name: "Hardware modifier mapping" });
    const lineStart = within(terminal.getByText("Move to start of line").closest("li")!);
    expect(preset).toHaveValue("byName");
    expect(lineStart.queryByText(/press option\+←/i)).toBeNull();

    fireEvent.change(preset, { target: { value: "swapAltCmd" } });
    expect(lineStart.getByText(/press option\+←/i)).toBeVisible();
    expect(terminal.getByText("Option acts as Command. Cmd acts as Option.")).toBeVisible();

    fireEvent.change(preset, { target: { value: "altAsCmd" } });
    const fallbackHint = /unassigned alt shortcuts keep their original terminal input/i;
    expect(terminal.queryByText(fallbackHint)).toBeNull();

    fireEvent.change(terminal.getByRole("combobox", { name: "Client platform" }), {
      target: { value: "windows" },
    });
    expect(preset).toHaveValue("altAsCmd");
    expect(lineStart.getByText(/press alt\+←/i)).toBeVisible();
    expect(terminal.getByText(fallbackHint)).toBeVisible();
  });

  it("finds the paste box setting and saves each client platform separately", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    const { unmount } = renderEditor();
    fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
      target: { value: "paste box" },
    });

    const platform = screen.getByRole("combobox", { name: "Client platform" });
    const pasteBox = screen.getByRole("combobox", { name: "Paste box" });
    expect(pasteBox).toBeVisible();
    expect(platform).toHaveValue("windows");
    expect(pasteBox).toHaveValue("whenBlocked");
    fireEvent.change(pasteBox, { target: { value: "always" } });
    fireEvent.change(platform, { target: { value: "macos" } });
    expect(pasteBox).toHaveValue("whenBlocked");
    fireEvent.change(pasteBox, { target: { value: "never" } });
    fireEvent.change(platform, { target: { value: "linux" } });
    expect(pasteBox).toHaveValue("whenBlocked");
    unmount();

    renderExpandedEditor("menus");
    const reopened = screen.getByRole("combobox", { name: "Paste box" });
    expect(reopened).toHaveValue("always");
    fireEvent.change(screen.getByRole("combobox", { name: "Client platform" }), {
      target: { value: "macos" },
    });
    expect(reopened).toHaveValue("never");
    expect(readTerminalKeyboardPreferences().pasteBoxMode).toEqual({
      windows: "always",
      macos: "never",
    });
  });

  it("sets a custom modifier map and records and restores a Windows-only terminal binding", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    renderEditor("/settings/shortcuts?tab=menus");
    const summary = screen.getByText("Terminal", { selector: "summary" });
    fireEvent.click(summary);
    const terminal = within(summary.parentElement!);
    const preset = terminal.getByRole("combobox", { name: "Hardware modifier mapping" });
    expect(preset).toHaveValue("altAsCmd");
    fireEvent.change(preset, { target: { value: "custom" } });
    fireEvent.change(terminal.getByRole("combobox", { name: "Physical Alt / Option" }), {
      target: { value: "ctrl" },
    });
    fireEvent.click(
      terminal.getByRole("button", { name: "Record Windows shortcut for Move to start of line" }),
    );
    fireEvent.keyDown(window, { key: "@", code: "KeyQ", ctrlKey: true, altKey: true });
    expect(screen.getByRole("alert")).toHaveTextContent("AltGr");
    expect(isShortcutRecordingActive()).toBe(true);
    fireEvent.keyDown(window, { key: "A", code: "KeyA", altKey: true, shiftKey: true });
    expect(readTerminalKeyboardPreferences()).toMatchObject({
      modifierMap: { windows: { ctrl: "ctrl", alt: "ctrl", meta: "cmd" } },
      bindings: {
        lineStart: {
          platformOverrides: { windows: [{ code: "KeyA", modifiers: ["control", "shift"] }] },
        },
      },
    });
    expect(terminal.getByText("Press Alt+Shift+A")).toBeVisible();
    expect(readKeyboardShortcutPreferences().actions).toEqual({});
    fireEvent.change(terminal.getByRole("combobox", { name: "Client platform" }), {
      target: { value: "linux" },
    });
    expect(preset).toHaveValue("byName");
    const restoreLinux = terminal.getByRole("button", {
      name: "Restore Linux shortcut for Move to start of line",
    });
    expect(restoreLinux).toBeDisabled();
    fireEvent.change(terminal.getByRole("combobox", { name: "Client platform" }), {
      target: { value: "windows" },
    });
    fireEvent.click(
      terminal.getByRole("button", { name: "Restore Windows shortcut for Move to start of line" }),
    );
    expect(readTerminalKeyboardPreferences().bindings?.lineStart?.platformOverrides).toEqual({});
  });

  it("shows the server conflict and loads the winning binding from another device", async () => {
    vi.useFakeTimers();
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const mobile = { version: 2, enabled: true, buttons: [] };
    const reason = "That shortcut is already used by Delete to start of line.";
    const winner = { platformOverrides: { macos: [{ code: "F8", modifiers: [] }] } };
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json(
          {
            detail: { code: "terminal_keyboard_conflict", change_index: 0, message: reason },
          },
          { status: 422 },
        ),
      )
      .mockResolvedValueOnce(
        Response.json({
          user_id: "alice",
          preferences: {
            version: 1,
            settings: {
              mobile_assistant: {
                ...mobile,
                terminalKeyboard: { v: 1, bindings: { killLine: winner } },
              },
            },
          },
        }),
      );
    await initializeUserPreferencesSync(
      { version: 1, settings: { mobile_assistant: mobile } },
      fetcher,
      "alice",
    );
    renderEditor("/settings/shortcuts?tab=menus");
    fireEvent.click(screen.getByText("Terminal", { selector: "summary" }));
    fireEvent.click(
      screen.getByRole("button", { name: /Record .* shortcut for Move to start of line/ }),
    );
    fireEvent.keyDown(window, { key: "F8", code: "F8" });
    expect(readTerminalKeyboardPreferences().bindings?.lineStart).toBeDefined();
    await act(async () => vi.advanceTimersByTimeAsync(251));
    expect(screen.getByRole("alert")).toHaveTextContent(reason);
    expect(readTerminalKeyboardPreferences().bindings).toEqual({ killLine: winner });
  });

  it("explains restore defaults when the shortcut is already unchanged", async () => {
    const user = userEvent.setup();
    renderExpandedEditor();
    const restore = screen.getByRole("button", {
      name: "Restore default shortcut for Start a new session",
    });
    expect(restore).toBeDisabled();
    await user.hover(restore.parentElement!);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Restore default shortcut for Start a new session",
    );
  });

  it("finds a platform key, filters changed rows and resets the entire row", () => {
    writeShortcutPreference("newSession", {
      common: [{ code: "F9", modifiers: [] }],
      enabled: false,
      platformOverrides: { macos: [{ code: "F10", modifiers: [] }] },
    });
    writeShortcutPreference("commandPalette", { common: [{ code: "F11", modifiers: [] }] });
    renderEditor();
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    fireEvent.change(search, { target: { value: "F10" } });
    expect(screen.getByTestId("shortcut-editor-row-newSession")).toBeVisible();
    expect(screen.queryByTestId("shortcut-editor-row-commandPalette")).toBeNull();
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByRole("switch", { name: "Changed only" }));
    expect(screen.getByTestId("shortcut-editor-row-commandPalette")).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Restore default shortcut for Start a new session" }),
    );
    expect(readKeyboardShortcutPreferences().actions.newSession).toBeUndefined();
    expect(screen.queryByTestId("shortcut-editor-row-newSession")).toBeNull();
    expect(readKeyboardShortcutPreferences().actions.commandPalette?.common).toEqual([
      { code: "F11", modifiers: [] },
    ]);
  });

  it("cancels recording when its action is filtered away", () => {
    renderExpandedEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Start a new session" }),
    );
    expect(isShortcutRecordingActive()).toBe(true);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search shortcuts" }), {
      target: { value: "poll" },
    });
    fireEvent.keyDown(window, { key: "F9", code: "F9" });
    expect(isShortcutRecordingActive()).toBe(false);
    expect(readKeyboardShortcutPreferences().actions.newSession).toBeUndefined();
  });

  it("lists the question-card group and records its actions", () => {
    renderExpandedEditor("menus");

    expect(actionRow("Focus question card")).toBeTruthy();
    expect(within(actionRow("Previous option")).getByText("↑")).toBeTruthy();
    expect(within(actionRow("Cancel question")).getByText("Not set")).toBeTruthy();

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Select option" }),
    );
    fireEvent.keyDown(window, { key: "x", code: "KeyX" });

    expect(resolveShortcutBindings("questionCardSelectOption", "windows")).toEqual([
      { code: "KeyX", modifiers: [] },
    ]);
  });

  it("rejects a card chord already used by another card action", () => {
    renderExpandedEditor("menus");

    fireEvent.click(screen.getByRole("button", { name: "Record common shortcut for Next option" }));
    fireEvent.keyDown(window, { key: "ArrowUp", code: "ArrowUp" });

    expect(screen.getByText(/already used by Previous option/i)).toBeTruthy();
  });

  it("shows the effective default in the common row", () => {
    renderExpandedEditor();

    const row = actionRow("Start a new session");
    expect(within(row).getByText("Ctrl")).toBeTruthy();
    expect(within(row).getByText("O")).toBeTruthy();
    expect(within(row).getByText("⇧")).toBeTruthy();
  });

  it("records and persists a common shortcut inline", () => {
    renderExpandedEditor();

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Start a new session" }),
    );
    fireEvent.keyDown(window, { key: "p", code: "KeyP", altKey: true });

    expect(resolveShortcutBindings("newSession", "windows")).toEqual([
      { code: "KeyP", modifiers: ["alt"] },
    ]);
    expect(within(actionRow("Start a new session")).getByText("P")).toBeTruthy();
  });

  it("records the annotation Stack comment action without a chat composer conflict", () => {
    renderEditor();
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Stack comment" } });
    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Stack comment" }),
    );
    fireEvent.keyDown(window, { key: "Enter", code: "Enter", altKey: true });
    expect(readKeyboardShortcutPreferences().actions.stackComment?.common).toEqual([
      { code: "Enter", modifiers: ["alt"] },
    ]);
  });

  it("keeps shortcut recording active when changing the recording target", () => {
    renderExpandedEditor("chats");
    const stack = screen.getByRole("button", { name: "Record common shortcut for Stack comment" });
    fireEvent.click(stack);
    expect(isShortcutRecordingActive()).toBe(true);
    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Send message" }),
    );
    expect(isShortcutRecordingActive()).toBe(true);
    fireEvent.keyDown(window, { key: "j", code: "KeyJ", altKey: true });
    expect(isShortcutRecordingActive()).toBe(false);
    expect(readKeyboardShortcutPreferences().actions.sendMessage?.common).toEqual([
      { code: "KeyJ", modifiers: ["alt"] },
    ]);
    expect(readKeyboardShortcutPreferences().actions.stackComment).toBeUndefined();
  });

  it("adds, records, and deletes a platform-specific override", () => {
    renderExpandedEditor();

    fireEvent.pointerDown(
      screen.getByRole("button", { name: "Add system override for Start a new session" }),
      { button: 0, ctrlKey: false },
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "macOS" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Windows" }));
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    const platformRow = screen.getByTestId("shortcut-platform-newSession-macos");
    expect(screen.getByTestId("shortcut-platform-newSession-windows")).toBeTruthy();
    fireEvent.click(
      within(platformRow).getByRole("button", {
        name: "Record macOS shortcut for Start a new session",
      }),
    );
    fireEvent.keyDown(window, { key: "n", code: "KeyN", metaKey: true });

    expect(resolveShortcutBindings("newSession", "macos")).toEqual([
      { code: "KeyN", modifiers: ["meta"] },
    ]);

    fireEvent.click(
      within(platformRow).getByRole("button", {
        name: "Delete macOS override for Start a new session",
      }),
    );
    expect(screen.queryByTestId("shortcut-platform-newSession-macos")).toBeNull();
    expect(
      readKeyboardShortcutPreferences().actions.newSession?.platformOverrides?.macos,
    ).toBeUndefined();
  });

  it("rejects a shortcut already used by another action on the target platform", () => {
    renderExpandedEditor();

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Open command palette" }),
    );
    fireEvent.keyDown(window, { key: "O", code: "KeyO", ctrlKey: true, shiftKey: true });

    expect(screen.getByText(/already used by Start a new session/i)).toBeTruthy();
    expect(resolveShortcutBindings("commandPalette", "windows")).toEqual([
      { code: "KeyK", modifiers: ["primary"] },
    ]);
  });

  it("shows the legacy composer preference as the effective reset target", () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    renderExpandedEditor("chats");

    const row = actionRow("Send message");
    expect(within(row).getByText("Ctrl")).toBeTruthy();
    expect(within(row).getByText("↵")).toBeTruthy();
  });

  it("rejects global chords that would collide with composer actions", () => {
    renderExpandedEditor("navigation");

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Archive current session" }),
    );
    fireEvent.keyDown(window, { key: "Enter", code: "Enter" });

    expect(screen.getByText(/already used by Send message/i)).toBeTruthy();
  });

  it("rejects a non-number pinned-session recording and clears recording mode", () => {
    renderExpandedEditor("navigation");

    fireEvent.click(
      screen.getByRole("button", {
        name: "Record common shortcut for Jump to pinned session (1–10)",
      }),
    );
    expect(isShortcutRecordingActive()).toBe(true);
    fireEvent.keyDown(window, { key: "F9", code: "F9" });

    expect(screen.getByText(/must use a number key/i)).toBeTruthy();
    expect(isShortcutRecordingActive()).toBe(false);
  });

  it("renders Not set and the note for an action with no default binding", () => {
    renderExpandedEditor("view");

    const row = actionRow("Select workspace tab 1");
    expect(within(row).getByText("Not set")).toBeTruthy();
    expect(within(row).getByText(/Focusing the workspace tabs/)).toBeTruthy();
  });

  it("renders the secondary description on the Poll sessions row", () => {
    renderExpandedEditor("navigation");

    const row = actionRow("Poll sessions");
    expect(
      within(row).getByText("Jumps to the next session waiting for your answer."),
    ).toBeTruthy();
  });

  it("refuses a Shift chord for the recent-sessions switcher", () => {
    renderExpandedEditor("navigation");

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Switch recent sessions" }),
    );
    fireEvent.keyDown(window, { key: "Tab", code: "Tab", ctrlKey: true, shiftKey: true });

    expect(screen.getByText(/uses Shift to go back/)).toBeTruthy();
    expect(isShortcutRecordingActive()).toBe(false);
    expect(resolveShortcutBindings("recentSessions", "windows")).toEqual([
      { code: "Tab", modifiers: ["control"] },
    ]);
  });

  it("refuses a modifier-less chord for the recent-sessions switcher", () => {
    renderExpandedEditor("navigation");

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Switch recent sessions" }),
    );
    fireEvent.keyDown(window, { key: "Tab", code: "Tab" });

    expect(screen.getByText(/needs a modifier to hold/)).toBeTruthy();
    expect(isShortcutRecordingActive()).toBe(false);
    expect(readKeyboardShortcutPreferences().actions.recentSessions).toBeUndefined();
  });

  it("offers Windows key positions on macOS and previews the mapped defaults", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    renderExpandedEditor();

    const toggle = screen.getByRole("switch", { name: "Use Windows key positions" });
    fireEvent.click(toggle);

    expect(readMacWindowsKeyPositions()).toBe(true);
    const pollRow = actionRow("Poll sessions");
    expect(within(pollRow).getByText("⌘")).toBeTruthy();
    expect(within(pollRow).getByText("~")).toBeTruthy();
    expect(screen.getByText(/macOS uses ⌘` to move focus/)).toBeTruthy();
    expect(screen.getByText("Keeps ⌥W: ⌘W closes the window or tab.")).toBeTruthy();
  });

  it("does not offer Windows key positions off macOS", () => {
    renderExpandedEditor();

    expect(screen.queryByRole("switch", { name: "Use Windows key positions" })).toBeNull();
  });

  it("re-opens a group folded during search when the query is refined, and keeps Terminal open after a filter round-trip", () => {
    renderEditor("/settings/shortcuts?tab=menus");
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    const summaryFor = (text: string) =>
      screen.getByText(text, { selector: "summary" }).closest("details") as HTMLDetailsElement;

    // Open Terminal manually, filter it out, then clear search: Terminal stays open.
    fireEvent.click(screen.getByText("Terminal", { selector: "summary" }));
    expect(summaryFor("Terminal").open).toBe(true);
    fireEvent.change(search, { target: { value: "command palette" } });
    expect(screen.queryByText("Terminal", { selector: "summary" })).toBeNull();
    fireEvent.change(search, { target: { value: "" } });
    expect(summaryFor("Terminal").open).toBe(true);

    // Search opens Slash commands; folding it then refining or returning to the query re-opens it.
    fireEvent.change(search, { target: { value: "tab" } });
    expect(summaryFor("Slash commands").open).toBe(true);
    fireEvent.click(screen.getByText("Slash commands", { selector: "summary" }));
    expect(summaryFor("Slash commands").open).toBe(false);
    fireEvent.change(search, { target: { value: "apply" } });
    expect(summaryFor("Slash commands").open).toBe(true);
    fireEvent.change(search, { target: { value: "tab" } });
    expect(summaryFor("Slash commands").open).toBe(true);
  });

  it("keeps a query entered after a deep-link reveal when capabilities update", () => {
    let updateCapabilities: (info: ServerInfo | "loading") => void = () => {};
    function Harness() {
      const [info, setInfo] = useState<ServerInfo | "loading">("loading");
      updateCapabilities = setInfo;
      return (
        <CapabilitiesContext.Provider value={info}>
          <MemoryRouter initialEntries={["/settings/shortcuts#shortcut.slash.apply"]}>
            <KeyboardShortcutEditor />
          </MemoryRouter>
        </CapabilitiesContext.Provider>
      );
    }

    render(<Harness />);
    const slashDetails = screen
      .getByText("Slash commands", { selector: "summary" })
      .closest("details") as HTMLDetailsElement;
    expect(slashDetails.open).toBe(true);

    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });
    fireEvent.change(search, { target: { value: "palette" } });
    expect(search).toHaveValue("palette");

    act(() => {
      updateCapabilities({
        ...FALLBACK_SERVER_INFO,
        sibling_sessions: true,
        features: {
          workspace_content_search: true,
          grid_sessions_display_ui: true,
          splittable_terminal_view_ui: true,
        },
      });
    });
    expect(search).toHaveValue("palette");
  });

  it("finds Windows terminal bindings by their displayed physical chord", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    renderEditor();
    const search = screen.getByRole("searchbox", { name: "Search shortcuts" });

    fireEvent.change(search, { target: { value: "Alt+←" } });
    expect(screen.getByText("Press Alt+←")).toBeVisible();

    fireEvent.change(search, { target: { value: "alt+left" } });
    expect(screen.getByText("Press Alt+←")).toBeVisible();
  });

  it("rejects recording an app shortcut that collides with a saved prompt shortcut", () => {
    createPromptSnippet({
      title: "Deploy check",
      content: "Check logs before deploy",
      shortcut: { code: "KeyJ", modifiers: ["control", "shift"] },
    });
    renderExpandedEditor();

    fireEvent.click(
      screen.getByRole("button", { name: "Record common shortcut for Open command palette" }),
    );
    fireEvent.keyDown(window, { key: "J", code: "KeyJ", ctrlKey: true, shiftKey: true });

    expect(screen.getByText(/Saved prompt: Deploy check/i)).toBeTruthy();
  });

  it("blocks enabling a disabled app shortcut or restoring default when a saved prompt owns its chord", () => {
    // First disable openModelPicker while clean, then bind its default chord (Ctrl+Shift+M) to a snippet.
    writeShortcutPreference("openModelPicker", {
      enabled: false,
      common: [{ code: "KeyM", modifiers: ["control", "shift"] }],
    });
    createPromptSnippet({
      title: "Model summary",
      content: "Summarize model choice",
      shortcut: { code: "KeyM", modifiers: ["control", "shift"] },
    });
    renderExpandedEditor("chats");

    fireEvent.click(screen.getByRole("switch", { name: "Enable Open model picker shortcut" }));
    expect(screen.getByRole("alert")).toHaveTextContent(/Saved prompt: Model summary/i);
    expect(
      screen.getByRole("switch", { name: "Enable Open model picker shortcut" }),
    ).not.toBeChecked();

    fireEvent.click(
      screen.getByRole("button", { name: "Restore default shortcut for Open model picker" }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Saved prompt: Model summary/i);

    // Also test platform-level reset blocking when rebound elsewhere and overridden on macOS.
    cleanup();
    writeShortcutPreference("openModelPicker", {
      enabled: true,
      common: [{ code: "KeyY", modifiers: ["alt", "shift"] }],
      platformOverrides: { macos: [{ code: "KeyY", modifiers: ["alt", "shift"] }] },
    });
    renderExpandedEditor("chats");
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Restore macOS shortcut for Open model picker" }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Saved prompt: Model summary/i);
  });
});
