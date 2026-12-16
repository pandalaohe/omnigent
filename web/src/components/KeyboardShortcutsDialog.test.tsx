import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  KeyboardShortcutsDialog,
  KeyboardShortcutsList,
  openKeyboardShortcuts,
} from "./KeyboardShortcutsDialog";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import { writeShortcutPreference } from "@/lib/keyboardShortcutPreferences";

// The pinned-session row shows in both shells; only its chord differs (Alt in
// the browser). Default the mock to browser (false); flip per-test for native.
const isNativeShell = vi.fn(() => false);
const isElectronShell = vi.fn(() => false);
const supportsBrowser = vi.fn(() => false);
const supportsDesktopCommands = vi.fn(() => false);
const contentSearchEnabled = vi.fn(() => false);
const gridsEnabled = vi.fn(() => false);
const splitTerminalEnabled = vi.fn(() => false);
const siblingSessionsEnabled = vi.fn(() => false);
const quickPickEnabled = vi.fn(() => false);
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    sibling_sessions: siblingSessionsEnabled(),
    features: {
      workspace_content_search: contentSearchEnabled(),
      grid_sessions_display_ui: gridsEnabled(),
      splittable_terminal_view_ui: splitTerminalEnabled(),
      quick_pick_palette: quickPickEnabled(),
    },
  }),
}));
vi.mock("@/lib/nativeBridge", () => ({
  isNativeShell: () => isNativeShell(),
  isElectronShell: () => isElectronShell(),
  supportsBrowser: () => supportsBrowser(),
  supportsDesktopCommands: () => supportsDesktopCommands(),
  supportsEditableMenuShortcuts: () => false,
  isAndroidShell: () => false,
  shellRoutesDesktopCommands: () => false,
  // DialogContent (rendered here) reads isIOSShell to size modals for the iOS
  // keyboard; this suite exercises the browser path, so it's always false.
  isIOSShell: () => false,
}));

beforeEach(() => {
  isNativeShell.mockReturnValue(false);
  isElectronShell.mockReturnValue(false);
  supportsBrowser.mockReturnValue(false);
  supportsDesktopCommands.mockReturnValue(false);
  contentSearchEnabled.mockReturnValue(false);
  gridsEnabled.mockReturnValue(false);
  splitTerminalEnabled.mockReturnValue(false);
  siblingSessionsEnabled.mockReturnValue(false);
  quickPickEnabled.mockReturnValue(false);
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});

// jsdom's navigator is non-mac, so the modifier glyph renders as "Ctrl".
function toggleViaHotkey() {
  fireEvent.keyDown(window, { key: "/", ctrlKey: true });
}

function keysFor(label: string): string[] {
  const row = screen.getByText(label).closest("li");
  expect(row).toBeTruthy();
  return Array.from(row!.querySelectorAll('[data-slot="kbd"]')).map((key) => key.textContent ?? "");
}

describe("KeyboardShortcutsList composer rows", () => {
  it("shows Enter to send and Shift+Enter or Alt+Enter for a new line by default", () => {
    render(<KeyboardShortcutsList />);

    expect(keysFor("Send message")).toEqual(["↵"]);
    expect(keysFor("New line in message")).toEqual(["⇧", "↵", "Alt", "↵"]);
    expect(screen.getByText("New line in message").closest("li")).toHaveTextContent("⇧↵orAlt↵");
  });

  it("shows Ctrl+Enter to send and Enter for a new line in alternate mode", () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    render(<KeyboardShortcutsList />);

    expect(keysFor("Send message")).toEqual(["Ctrl", "↵"]);
    expect(keysFor("New line in message")).toEqual(["↵"]);
  });

  it("follows a rebound newline chord and its alternate", () => {
    render(<KeyboardShortcutsList />);
    act(() => {
      writeShortcutPreference("newLine", {
        common: [
          { code: "KeyJ", modifiers: ["control"] },
          { code: "Enter", modifiers: ["alt", "shift"] },
        ],
      });
    });

    expect(keysFor("New line in message")).toEqual(["Ctrl", "J", "Alt", "⇧", "↵"]);
    expect(screen.getByText("New line in message").closest("li")).toHaveTextContent("CtrlJorAlt⇧↵");
  });

  it("drops the alternate when the newline has a single binding", () => {
    render(<KeyboardShortcutsList />);
    act(() => {
      writeShortcutPreference("newLine", { common: [{ code: "KeyJ", modifiers: ["control"] }] });
    });

    expect(keysFor("New line in message")).toEqual(["Ctrl", "J"]);
    expect(
      within(screen.getByText("New line in message").closest("li")!).queryByText("or"),
    ).toBeNull();
  });

  it("hides the newline row when the action is disabled", () => {
    render(<KeyboardShortcutsList />);
    act(() => {
      writeShortcutPreference("newLine", { enabled: false });
    });

    expect(screen.queryByText("New line in message")).toBeNull();
  });

  it("does not advertise inactive composer chords in the mobile layout", () => {
    const matchMedia = window.matchMedia;
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query.includes("max-width"),
    }));
    render(<KeyboardShortcutsList />);

    expect(screen.queryByText("Send message")).toBeNull();
    expect(screen.queryByText("New line in message")).toBeNull();
  });
});

describe("KeyboardShortcutsList settings layout", () => {
  it("groups shortcut rows into settings cards", () => {
    render(
      <MemoryRouter>
        <KeyboardShortcutsList variant="settings" />
      </MemoryRouter>,
    );

    const heading = screen.getByRole("heading", { name: "General" });
    const list = heading.closest("section")?.querySelector("ul");
    expect(heading.closest("section")?.parentElement).toHaveClass("gap-10");
    expect(heading).toHaveClass("text-ui", "text-foreground");
    expect(list).toHaveClass("rounded-xl", "border-border", "bg-card");
  });
});

describe("KeyboardShortcutsList shortcut layer rows", () => {
  it("shows the rebound keys for the Open Settings row", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Open Settings")).toEqual(["Ctrl", "Alt", ","]);

    act(() => {
      writeShortcutPreference("openSettings", {
        common: [{ code: "KeyP", modifiers: ["primary", "shift"] }],
      });
    });

    expect(keysFor("Open Settings")).toEqual(["Ctrl", "⇧", "P"]);
  });

  it("hides the Open Settings row when the action is disabled", () => {
    render(<KeyboardShortcutsList />);
    act(() => {
      writeShortcutPreference("openSettings", { enabled: false });
    });

    expect(screen.queryByText("Open Settings")).toBeNull();
  });

  it("follows rebound rows, including previous session and the workspace-tab toggle", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Previous session")).toEqual(["Ctrl", "["]);

    act(() => {
      writeShortcutPreference("previousSession", {
        common: [{ code: "KeyP", modifiers: ["primary", "shift"] }],
      });
      writeShortcutPreference("newShell", {
        common: [{ code: "KeyJ", modifiers: ["primary", "shift"] }],
      });
      writeShortcutPreference("toggleWorkspaceSidebar", {
        common: [{ code: "KeyG", modifiers: ["primary", "shift"] }],
      });
    });

    expect(keysFor("Previous session")).toEqual(["Ctrl", "⇧", "P"]);
    expect(keysFor("Open a new shell")).toEqual(["Ctrl", "⇧", "J"]);
    expect(keysFor("Select a workspace tab")).toEqual(["Ctrl", "⇧", "G", "1…4"]);
  });

  it("follows rebound recall and stop rows", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Recall previous prompt")).toEqual(["↑"]);
    expect(keysFor("Recall next prompt")).toEqual(["↓"]);
    expect(keysFor("Stop response")).toEqual(["Esc"]);

    act(() => {
      writeShortcutPreference("recallPreviousPrompt", {
        common: [{ code: "KeyP", modifiers: ["primary"] }],
      });
      writeShortcutPreference("recallNextPrompt", {
        common: [{ code: "KeyN", modifiers: ["primary"] }],
      });
      writeShortcutPreference("stopResponse", {
        common: [{ code: "KeyX", modifiers: ["primary"] }],
      });
    });

    expect(keysFor("Recall previous prompt")).toEqual(["Ctrl", "P"]);
    expect(keysFor("Recall next prompt")).toEqual(["Ctrl", "N"]);
    expect(keysFor("Stop response")).toEqual(["Ctrl", "X"]);
  });

  it("follows rebound slash-command rows", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Navigate suggestions")).toEqual(["↑", "↓"]);
    expect(keysFor("Apply highlighted command")).toEqual(["Tab"]);
    expect(keysFor("Dismiss menu")).toEqual(["Esc"]);

    act(() => {
      writeShortcutPreference("previousSuggestion", {
        common: [{ code: "KeyP", modifiers: ["primary", "shift"] }],
      });
      writeShortcutPreference("dismissSuggestions", {
        common: [{ code: "KeyX", modifiers: ["primary"] }],
      });
    });

    expect(keysFor("Navigate suggestions")).toEqual(["Ctrl", "⇧", "P", "↓"]);
    expect(keysFor("Dismiss menu")).toEqual(["Ctrl", "X"]);
  });

  it.each([
    ["focusComposer", "Focus chat input", "KeyY", ["Ctrl", "⇧", "Y"], ["Ctrl", "⇧", "L"]],
    ["openModelPicker", "Open model picker", "KeyU", ["Ctrl", "⇧", "U"], ["Ctrl", "⇧", "M"]],
    ["findSession", "Find a session by name", "KeyO", ["Ctrl", "⇧", "O"], ["Ctrl", "Alt", "S"]],
  ] as const)(
    "shows the rebound keys for the %s row",
    (actionId, label, code, expected, defaultExpected) => {
      render(<KeyboardShortcutsList />);
      expect(keysFor(label)).toEqual(defaultExpected);

      act(() => {
        writeShortcutPreference(actionId, {
          common: [{ code, modifiers: ["primary", "shift"] }],
        });
      });

      expect(keysFor(label)).toEqual(expected);
    },
  );
});

describe("KeyboardShortcutsList question-card rows", () => {
  it("lists the card actions with their default keys", () => {
    render(<KeyboardShortcutsList />);

    expect(keysFor("Focus question card")).toEqual(["Alt", "⇧", "G"]);
    expect(keysFor("Move between options")).toEqual(["↑", "↓"]);
    expect(keysFor("Select option")).toEqual(["Space"]);
    expect(keysFor("Next question / submit")).toEqual(["Ctrl", "↵"]);
    expect(keysFor("Previous / next question")).toEqual(["←", "→"]);
    expect(keysFor("Leave card")).toEqual(["Esc"]);
    // Unbound card actions have no keys, so their rows hide.
    expect(screen.queryByText("Cancel question")).toBeNull();
    expect(screen.queryByText("Cancel & interrupt")).toBeNull();
  });

  it("follows a rebound card action and hides a disabled one", () => {
    render(<KeyboardShortcutsList />);

    act(() => {
      writeShortcutPreference("questionCardSelectOption", {
        common: [{ code: "KeyX", modifiers: [] }],
      });
      writeShortcutPreference("questionCardLeave", { enabled: false });
    });

    expect(keysFor("Select option")).toEqual(["X"]);
    expect(screen.queryByText("Leave card")).toBeNull();
  });

  it("shows the rebound focus chord and drops the old labels", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Focus question card")).toEqual(["Alt", "⇧", "G"]);

    act(() => {
      writeShortcutPreference("focusQuestionCard", {
        common: [{ code: "KeyP", modifiers: ["primary", "shift"] }],
      });
    });

    expect(keysFor("Focus question card")).toEqual(["Ctrl", "⇧", "P"]);
  });
});

describe("KeyboardShortcutsDialog", () => {
  it("shows the workspace search shortcut only when the feature is enabled", () => {
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Search workspace contents")).toBeNull();
    expect(keysFor("Select a workspace tab")).toContain("1…4");
    contentSearchEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Search workspace contents")).toEqual(["Ctrl", "⇧", "F"]);
    expect(keysFor("Select a workspace tab")).toContain("1…5");
  });

  it("shows pane shortcuts only for the enabled grid and split-terminal features", () => {
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Panes")).toBeNull();
    gridsEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Focus next pane")).toEqual(["Ctrl", "Alt", "⇧", "]"]);
    expect(screen.queryByText("Split terminal right")).toBeNull();
    gridsEnabled.mockReturnValue(false);
    splitTerminalEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Focus previous pane")).toEqual(["Ctrl", "Alt", "⇧", "["]);
    expect(keysFor("Split terminal right")).toEqual(["Ctrl", "Alt", "⇧", "\\"]);
    expect(keysFor("Split terminal down")).toEqual(["Ctrl", "Alt", "-"]);
  });

  it("advertises the session-search chord without taking the Print shortcut", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Find a session by name")).toEqual(["Ctrl", "Alt", "S"]);
  });

  it("shows Add nested agent only when sibling sessions are available", () => {
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Add nested agent")).toBeNull();
    siblingSessionsEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Add nested agent")).toEqual(["Ctrl", "Alt", "A"]);
  });

  it("keeps native new-session keys and updates the Settings reference", () => {
    const settingsList = () => (
      <MemoryRouter>
        <KeyboardShortcutsList variant="settings" />
      </MemoryRouter>
    );
    const { rerender } = render(settingsList());
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "Shift", "O"]);
    isNativeShell.mockReturnValue(true);
    rerender(settingsList());
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "Alt", "N"]);
    expect(keysFor("Toggle conversations sidebar")).toEqual(["Ctrl", "B"]);
    expect(keysFor("Focus or close workspace sidebar")).toEqual(["Ctrl", "⇧", "B"]);
  });

  it("renders nothing until opened", () => {
    render(<KeyboardShortcutsDialog />);
    expect(screen.queryByText("Send message")).toBeNull();
  });

  it("opens on the modifier+/ hotkey and lists one shortcut from each group", () => {
    render(<KeyboardShortcutsDialog />);
    toggleViaHotkey();

    expect(screen.getByText("Keyboard shortcuts")).toBeTruthy();
    // General / In chats / Navigation / View / Slash commands / Question cards
    // — one each.
    expect(screen.getByText("Start a new session")).toBeTruthy();
    expect(keysFor("Start a new session")).toEqual(["Ctrl", "Shift", "O"]);
    expect(screen.getByText("Open command palette")).toBeTruthy();
    expect(keysFor("Open Settings")).toEqual(["Ctrl", "Alt", ","]);
    expect(keysFor("Rename current session")).toEqual(["Ctrl", "Alt", "R"]);
    expect(keysFor("Mark current session unread or read")).toEqual(["Ctrl", "Alt", "U"]);
    expect(screen.getByText("Show keyboard shortcuts")).toBeTruthy();
    expect(screen.getByText("Send message")).toBeTruthy();
    expect(keysFor("Open model picker")).toEqual(["Ctrl", "⇧", "M"]);
    expect(keysFor("Cycle permission mode (in session)")).toEqual(["⇧", "Tab"]);
    expect(screen.getByText("Recall previous prompt")).toBeTruthy();
    // A browser tab keeps its own Back and Forward.
    expect(keysFor("Previous session")).toEqual(["Ctrl", "["]);
    expect(keysFor("Next session")).toEqual(["Ctrl", "]"]);
    expect(keysFor("Toggle Chat / Terminal view")).toEqual(["Ctrl", "Alt", "\\"]);
    expect(screen.getByText("Toggle conversations sidebar")).toBeTruthy();
    expect(screen.getByText("Focus or close workspace sidebar")).toBeTruthy();
    expect(keysFor("Toggle annotation mode")).toEqual(["Alt", "⇧", "V"]);
    expect(screen.queryByText("Open a new browser tab")).toBeNull();
    expect(screen.getByText("Open a new shell")).toBeTruthy();
    expect(keysFor("Toggle conversations sidebar")).toEqual(["Ctrl", "Alt", "["]);
    expect(keysFor("Focus or close workspace sidebar")).toEqual(["Ctrl", "Alt", "]"]);
    // Ctrl+digit opens sidebar sessions off macOS, so the tab chord takes Alt.
    expect(keysFor("Select a workspace tab")).toEqual(["Ctrl", "Alt", "]", "1…4"]);
    expect(screen.getByText("Navigate suggestions")).toBeTruthy();
  });

  it("shows the Browser shortcut only when the desktop menu owns ⌘T", () => {
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Open a new browser tab")).toBeNull();

    supportsBrowser.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(screen.queryByText("Open a new browser tab")).toBeNull();

    supportsDesktopCommands.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Open a new browser tab")).toEqual(["Ctrl", "Alt", "B"]);
  });

  it("toggles closed on a second hotkey press", async () => {
    render(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    expect(screen.getByText("Send message")).toBeTruthy();

    toggleViaHotkey();
    await waitFor(() => expect(screen.queryByText("Send message")).toBeNull());
  });

  it("opens on the rebound showShortcuts chord and no longer on the old one", async () => {
    writeShortcutPreference("showShortcuts", {
      common: [{ code: "KeyK", modifiers: ["primary", "shift"] }],
    });
    render(<KeyboardShortcutsDialog />);

    // The old ⌘/Ctrl+/ no longer toggles the dialog once rebound.
    toggleViaHotkey();
    expect(screen.queryByText("Send message")).toBeNull();

    const rebound = { key: "k", code: "KeyK", ctrlKey: true, shiftKey: true };
    fireEvent.keyDown(window, rebound);
    expect(screen.getByText("Send message")).toBeTruthy();

    fireEvent.keyDown(window, rebound);
    await waitFor(() => expect(screen.queryByText("Send message")).toBeNull());
  });

  it("opens when openKeyboardShortcuts() is dispatched (menu entry path)", async () => {
    render(<KeyboardShortcutsDialog />);
    openKeyboardShortcuts();
    // The event dispatch isn't wrapped in act(), so wait for the re-render.
    expect(await screen.findByText("Send message")).toBeTruthy();
  });

  it("shows the pinned-session shortcut with the Alt chord in a plain browser", () => {
    render(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    const row = screen.getByText("Jump to pinned session (1–10)").closest("li");
    expect(row).toBeTruthy();
    // Browser chord adds Alt (jsdom navigator is non-mac → "Alt") + the 1…9 chip.
    expect(within(row!).getByText("Alt")).toBeTruthy();
    expect(within(row!).getByText("1…9")).toBeTruthy();
  });

  it("shows the pinned-session shortcut without Alt in the Electron shell", () => {
    isNativeShell.mockReturnValue(true);
    render(<KeyboardShortcutsDialog />);
    toggleViaHotkey();
    const row = screen.getByText("Jump to pinned session (1–10)").closest("li");
    expect(row).toBeTruthy();
    expect(within(row!).queryByText("Alt")).toBeNull();
    expect(within(row!).getByText("1…9")).toBeTruthy();
  });

  it("keeps Next and Previous session separate from Switch recent sessions in Electron with quick_pick_palette on", () => {
    isNativeShell.mockReturnValue(true);
    isElectronShell.mockReturnValue(true);
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(keysFor("Switch recent sessions")).toEqual(["Ctrl", "Tab"]);
    expect(keysFor("Next session")).toEqual(["Ctrl", "]"]);
    expect(keysFor("Previous session")).toEqual(["Ctrl", "["]);

    quickPickEnabled.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(screen.queryByText("Switch recent sessions")).toBeNull();
    expect(keysFor("Next session")).toEqual(["Ctrl", "Tab"]);
    expect(keysFor("Previous session")).toEqual(["Ctrl", "⇧", "Tab"]);
  });

  it("shows the recent-session switcher and Back/Forward only in Electron", () => {
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Switch recent sessions")).toBeNull();

    isNativeShell.mockReturnValue(true);
    isElectronShell.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Switch recent sessions")).toEqual(["Ctrl", "Tab"]);
    expect(keysFor("Previous session")).toEqual(["Ctrl", "["]);
    expect(keysFor("Next session")).toEqual(["Ctrl", "]"]);
    expect(
      screen.getByRole("heading", { name: "Navigation" }).closest("section")?.querySelector("li"),
    ).toHaveTextContent("Switch recent sessions");
  });

  it("lists ⌃` for a new shell", () => {
    render(<KeyboardShortcutsList />);
    expect(keysFor("Open a new shell")).toEqual(["Ctrl", "~"]);
  });

  it("lists the desktop menu commands only when the shell hands them to the page", () => {
    supportsBrowser.mockReturnValue(true);
    const { rerender } = render(<KeyboardShortcutsList />);
    expect(screen.queryByText("Close tab, or leave the session")).toBeNull();
    expect(screen.queryByText("Quit Omnigent")).toBeNull();
    expect(screen.queryByText("Reload the browser tab")).toBeNull();
    expect(screen.queryByText("Open a new browser tab")).toBeNull();
    expect(keysFor("Open Settings")).toEqual(["Ctrl", "Alt", ","]);

    supportsDesktopCommands.mockReturnValue(true);
    isNativeShell.mockReturnValue(true);
    rerender(<KeyboardShortcutsList />);
    expect(keysFor("Open Settings")).toEqual(["Ctrl", ","]);
    expect(keysFor("Close tab, or leave the session")).toEqual(["Ctrl", "W"]);
    expect(keysFor("Close window")).toEqual(["Ctrl", "⇧", "W"]);
    expect(keysFor("Pin or unpin current session")).toEqual(["Ctrl", "Alt", "P"]);
    expect(keysFor("Archive current session")).toEqual(["Ctrl", "⇧", "A"]);
    expect(keysFor("Fork current session")).toEqual(["Ctrl", "Alt", "F"]);
    expect(keysFor("Quit Omnigent")).toEqual(["Ctrl", "Q"]);
    expect(keysFor("Open a new browser tab")).toEqual(["Ctrl", "Alt", "B"]);
    expect(keysFor("Reload the browser tab")).toEqual(["Ctrl", "R"]);
    expect(keysFor("Focus the browser address bar")).toEqual(["Ctrl", "L"]);
    expect(keysFor("Show the next workspace tab")).toEqual(["Ctrl", "⇧", "]"]);
    expect(keysFor("Reopen the last closed tab")).toEqual(["Ctrl", "⇧", "T"]);
  });
});

describe("KeyboardShortcutsList question rows", () => {
  it("lists the question keys with the chat shortcuts on desktop", () => {
    render(<KeyboardShortcutsList />);

    expect(keysFor("Next question / submit")).toEqual(["Ctrl", "↵"]);
    expect(keysFor("Select option")).toEqual(["Space"]);
    expect(keysFor("Leave card")).toEqual(["Esc"]);
  });

  it("keeps configurable card-scoped bindings listed on touch-primary devices", () => {
    const matchMedia = window.matchMedia;
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query.includes("max-width"),
    }));
    render(<KeyboardShortcutsList />);

    expect(keysFor("Next question / submit")).toEqual(["Ctrl", "↵"]);
    expect(keysFor("Select option")).toEqual(["Space"]);
    expect(keysFor("Leave card")).toEqual(["Esc"]);
  });
});
