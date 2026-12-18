// Findings from the slice's first review, each as its own case: the copied
// Connect command must submit, arrangement must not navigate on Enter, Compact
// must not lose arrangement, phone targets must reach 44 px, and the colour
// line's two handles must be independently operable.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ServerInfo } from "@/lib/capabilities";
import { readSessionCollabPreferences } from "@/lib/sessionCollabPreferences";
import { PALETTES } from "@/lib/themePalette";
import { DEFAULT_USAGE_CONTEXT_PREFERENCES } from "@/lib/usageContextPreferences";
import { useThemeModePreviewStore } from "@/store/themeModePreview";
import { useThemePaletteStore } from "@/store/themePalette";
import type * as PrefsModule from "@/lib/usageContextPreferences";
import type * as UsageBoardDataModule from "@/pages/usageBoard/usageBoardData";

import { TooltipProvider } from "@/components/ui/tooltip";
import { UsageBoardRoute } from "../usageBoard/UsageBoardRoute";
import { UsageBoardSettings } from "../usageBoard/UsageBoardSettings";
import { UsageSettingsDrawer } from "../usageBoard/UsageSettingsDrawer";
import { sampleTotals } from "./usageActivityFixtures";
import { usageBoardData } from "../usageBoard/usageBoardFixtures";
import {
  buildConnectCommand,
  CONNECT_SAMPLE_RESET_SECONDS,
  connectCommandPayload,
} from "../usageBoard/usageBoardConnect";
import {
  boardBands,
  moveTile,
  placePool,
  removePoolGroup,
  seedBands,
} from "../usageBoard/usageBoardLayout";

const mocks = vi.hoisted(() => ({
  extensions: { current: [] as unknown[] },
  patched: { current: [] as Record<string, unknown>[] },
  overview: { current: undefined as unknown },
  info: { current: undefined as unknown },
  board: {
    current: undefined as unknown,
  },
  collab: { current: undefined as unknown },
}));

vi.mock("@/extensions/ExtensionProvider", () => ({
  useExtensions: () => mocks.extensions.current,
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => mocks.info.current,
  useCachedServerInfo: () => mocks.info.current,
}));

vi.mock("@/pages/usageBoard/usageBoardData", async (importOriginal) => ({
  ...(await importOriginal<typeof UsageBoardDataModule>()),
  useUsageOverview: () => mocks.overview.current,
}));

vi.mock("@/lib/usageContextPreferences", async (importOriginal) => {
  const actual = await importOriginal<typeof PrefsModule>();
  return {
    ...actual,
    editUsageBoardArrangement: async (
      edit: (board: PrefsModule.UsageBoardPreferences) => PrefsModule.UsageBoardBand[],
    ) => {
      const board = mocks.board.current as PrefsModule.UsageBoardPreferences;
      const bands = edit(board);
      mocks.board.current = { ...board, bands };
      mocks.patched.current.push({ bands });
      window.dispatchEvent(new Event(actual.USAGE_CONTEXT_CHANGED_EVENT));
      return bands;
    },
    readUsageContextPreferences: () => ({
      ...actual.readUsageContextPreferences(),
      board: mocks.board.current,
    }),
    patchUsageBoardPreferences: (patch: Record<string, unknown>) => {
      mocks.patched.current.push(patch);
    },
  };
});

vi.mock("@/hooks/useSessionCollabPreferences", () => ({
  useSessionCollabPreferences: () => mocks.collab.current,
}));

const SERVER_INFO = { usage_board_enabled: true } as unknown as ServerInfo;
const LOADED = { isPending: false, error: null, refetch: vi.fn(), data: { accounts: [] } };
const clipboardDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, "clipboard");
const execCommandDescriptor = Object.getOwnPropertyDescriptor(Document.prototype, "execCommand");

function BoardLocation() {
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="board-location">{pathname + search + hash}</output>
      <button type="button" onClick={() => navigate(-1)}>
        Browser Back
      </button>
    </>
  );
}

function renderBoard(path = "/usage/board", prior?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={prior ? [prior, path] : [path]}>
        <BoardLocation />
        <Routes>
          {["", "/frame"].flatMap((prefix) =>
            (
              [
                ["", "board"],
                ["/analysis", "cost"],
                ["/issues", "issues"],
                ["/:accountId", "account"],
                ["/:accountId/settings", "account_settings"],
                ["/:accountId/issues", "issues"],
              ] as const
            ).map(([suffix, view]) => (
              <Route
                key={prefix + suffix}
                path={`${prefix}/usage/board${suffix}`}
                element={<UsageBoardRoute view={view} />}
              />
            )),
          )}
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.extensions.current = [];
  mocks.patched.current = [];
  mocks.info.current = SERVER_INFO;
  mocks.overview.current = { ...LOADED, data: usageBoardData() };
  mocks.board.current = {
    enabled: true,
    density: "std",
    bands: [],
    windows: {},
    renewals: {},
    hidden: [],
  };
  mocks.collab.current = {
    quotaTightBelowPct: 50,
    quotaLowBelowPct: 20,
    quotaFloorPct: null,
    quotaPeriodDefault: null,
    quotaPeriods: {},
  };
});

afterEach(() => {
  cleanup();
  if (clipboardDescriptor) {
    Object.defineProperty(Navigator.prototype, "clipboard", clipboardDescriptor);
  } else {
    delete (Navigator.prototype as { clipboard?: unknown }).clipboard;
  }
  if (execCommandDescriptor) {
    Object.defineProperty(Document.prototype, "execCommand", execCommandDescriptor);
  } else {
    delete (Document.prototype as { execCommand?: unknown }).execCommand;
  }
});

describe("Connect command", () => {
  // The route's own contract: `observed_at` is a strict number, `resets_at`
  // must not be in the past, and a window needs percent_used or used_value.
  const NOW = 1_793_000_000;

  it("posts a numeric observation time and a future reset", () => {
    const payload = connectCommandPayload(buildConnectCommand("https://omnigent.example"), NOW) as {
      observed_at: number;
      windows: { id: string; percent_used: number; window_minutes: number; resets_at: number }[];
    };
    expect(typeof payload.observed_at).toBe("number");
    expect(payload.observed_at).toBe(NOW);
    const [window] = payload.windows;
    expect(window.id).toBe("month");
    expect(typeof window.percent_used).toBe("number");
    expect(typeof window.window_minutes).toBe("number");
    expect(window.resets_at).toBe(NOW + CONNECT_SAMPLE_RESET_SECONDS);
    expect(window.resets_at).toBeGreaterThan(NOW);
  });

  it("keeps the body double-quoted so the shell substitutes, and names the route", () => {
    const command = buildConnectCommand("https://omnigent.example");
    expect(command).toContain('-d "');
    expect(command).not.toContain("-d '");
    expect(command).toContain("https://omnigent.example/v1/me/usage/accounts/my-gateway");
  });

  it("shows exactly that command in the Connect drawer section", async () => {
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter>
            <UsageSettingsDrawer open onOpenChange={() => {}} />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    fireEvent.change(screen.getByRole("combobox", { name: "Source type" }), {
      target: { value: "Custom report" },
    });
    fireEvent.click(screen.getByRole("option", { name: "Custom report" }));
    const shown = await screen.findByText(/\/v1\/me\/usage\/accounts\/my-gateway/);
    expect(shown.textContent).toBe(buildConnectCommand(window.location.origin));
  });

  it("copies through the fallback and confirms without the Clipboard API", async () => {
    const copiedText = vi.fn();
    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: undefined,
    });
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn((command: string) => {
        if (command !== "copy") return false;
        const event = new Event("copy", { bubbles: true, cancelable: true }) as ClipboardEvent;
        Object.defineProperty(event, "clipboardData", {
          value: { setData: copiedText },
        });
        document.dispatchEvent(event);
        return event.defaultPrevented;
      }),
    });
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter>
            <UsageSettingsDrawer open onOpenChange={() => {}} />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    fireEvent.change(screen.getByRole("combobox", { name: "Source type" }), {
      target: { value: "Custom report" },
    });
    fireEvent.click(screen.getByRole("option", { name: "Custom report" }));
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    await waitFor(() => {
      expect(copiedText).toHaveBeenCalledWith(
        "text/plain",
        buildConnectCommand(window.location.origin),
      );
    });
    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expect(await screen.findByText(/^Copied$/)).toBeTruthy();
  });

  it("keeps UsageSettingsDrawer sections available when the sidebar switch is off", async () => {
    mocks.board.current = { ...(mocks.board.current as object), enabled: false };
    const settingsView = render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter>
            <UsageBoardSettings />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    expect(screen.getByRole("switch", { name: "Show Usage in the sidebar" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Open Usage settings" })).toHaveAttribute(
      "href",
      "/usage/board?settings=1",
    );
    settingsView.unmount();

    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter>
            <UsageSettingsDrawer open onOpenChange={() => {}} />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    const drawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(drawer).getByText("Price source")).toBeTruthy();
    expect(within(drawer).getByRole("combobox", { name: "Source type" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Pricing" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Display" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Quota rules" })).toBeTruthy();
  });
});

describe("arrangement", () => {
  it("creates a named group without changing the existing pool order", () => {
    renderBoard();
    fireEvent.click(screen.getByRole("button", { name: "Arrange pools" }));
    fireEvent.click(screen.getByRole("button", { name: "Add group" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Group name" }), {
      target: { value: "Metered" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save group" }));
    expect(mocks.patched.current.at(-1)?.bands).toEqual([
      {
        id: "all",
        name: "Accounts",
        accounts: usageBoardData().accounts.map(({ id }) => id),
        open: true,
      },
      { id: expect.any(String), name: "Metered", accounts: [], open: true },
    ]);
  });

  it("writes the same membership from pool settings and keeps hidden members", async () => {
    const bands = [
      { id: "sub", name: "Subscription", accounts: ["codex", "claude"], open: true },
      { id: "all", name: "Metered", accounts: ["litellm"], open: true },
    ];
    mocks.board.current = { ...DEFAULT_USAGE_CONTEXT_PREFERENCES.board, bands, hidden: ["claude"] };
    renderBoard("/usage/board?pool=codex&poolView=settings");
    const drawer = await screen.findByRole("dialog");
    const membership = within(drawer).getByRole("combobox", { name: "Pool group" });
    expect(membership).toHaveValue("sub");
    fireEvent.change(membership, { target: { value: "all" } });
    expect(mocks.patched.current.at(-1)?.bands).toEqual([
      { ...bands[0], accounts: ["claude"] },
      { ...bands[1], accounts: expect.arrayContaining(["litellm", "codex"]) },
    ]);
  });

  it("moves a pool across groups with the arrangement buttons", () => {
    const first = { id: "all", name: "Accounts", accounts: ["codex"], open: true };
    const second = { id: "other", name: "Other", accounts: ["claude"], open: false };
    mocks.board.current = { ...DEFAULT_USAGE_CONTEXT_PREFERENCES.board, bands: [first, second] };
    renderBoard();
    fireEvent.click(screen.getByRole("button", { name: "Arrange pools" }));
    fireEvent.click(screen.getByRole("button", { name: "Move Codex forward" }));
    expect(mocks.patched.current.at(-1)?.bands).toEqual([
      { ...first, accounts: [] },
      { ...second, accounts: usageBoardData().accounts.map(({ id }) => id) },
    ]);
    expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board");
  });

  it("hands keyboard focus to the moved card and announces its destination", async () => {
    const first = { id: "all", name: "Accounts", accounts: ["codex"], open: true };
    const second = { id: "other", name: "Other", accounts: ["claude"], open: false };
    mocks.board.current = { ...DEFAULT_USAGE_CONTEXT_PREFERENCES.board, bands: [first, second] };
    renderBoard();
    fireEvent.click(screen.getByRole("button", { name: "Arrange pools" }));
    const move = screen.getByRole("button", { name: "Move Codex forward" });
    move.focus();
    fireEvent.click(move);
    await waitFor(() =>
      expect(screen.getByTestId("pool-arrangement-status")).toHaveTextContent(
        "Codex moved to Other",
      ),
    );
    const movedControl = screen.getByRole("button", { name: "Move Codex forward" });
    expect(movedControl).not.toBe(move);
    expect(movedControl).toBeEnabled();
    expect(document.activeElement).toBe(movedControl);
  });

  it("drops pools on a card or a group and preserves members when a group is removed", () => {
    const first = { id: "all", name: "Accounts", accounts: ["codex", "claude"], open: false };
    const second = { id: "metered", name: "Metered", accounts: [], open: true };
    const reordered = placePool([first, second], "codex", first.id, "claude");
    expect(reordered[0].accounts).toEqual(["claude", "codex"]);
    const moved = placePool(reordered, "codex", second.id);
    expect(moved.map((band) => band.accounts)).toEqual([["claude"], ["codex"]]);
    expect(removePoolGroup(moved, second.id)).toEqual([
      { ...first, accounts: ["claude", "codex"], open: true },
    ]);
  });

  it("materializes an account that arrived after the arrangement was made", () => {
    const board = {
      enabled: true,
      density: "std" as const,
      bands: [{ id: "paid", name: "Paid", accounts: ["codex"], open: true }],
      windows: {},
      renewals: {},
      hidden: [],
    };
    const accounts = usageBoardData().accounts;
    // It shows through the leftover rule …
    const rendered = boardBands(board, accounts);
    expect(rendered[0].accounts.map((account) => account.id)).toContain("grok");
    // … and seeding writes it into membership so a move can find it.
    const seeded = seedBands(board, accounts);
    expect(seeded[0].accounts).toEqual(expect.arrayContaining(["codex", "grok"]));
    // With membership materialized, a move finds the tile's band.
    const before = seeded[0].accounts.indexOf("grok");
    const moved = moveTile(seeded, accounts, board, "grok", -1);
    expect(moved[0].accounts.indexOf("grok")).toBe(before - 1);
  });
});

describe("Pools signals", () => {
  it("shows server attention for visible pools and opens the indicated quota window", async () => {
    const data = usageBoardData();
    data.attention = [
      {
        account_id: "codex",
        severity: "critical",
        reasons: ["over_90"],
        window_id: "7d",
        used_pct: 94,
        reset_at: null,
      },
      {
        account_id: "claude",
        severity: "warning",
        reasons: ["stale_report"],
        window_id: null,
        used_pct: null,
        reset_at: null,
      },
    ];
    mocks.board.current = { ...DEFAULT_USAGE_CONTEXT_PREFERENCES.board, hidden: ["claude"] };
    mocks.overview.current = { ...LOADED, data };
    renderBoard();
    expect(screen.getByText("Needs attention · 1")).toBeTruthy();
    expect(within(screen.getByTestId("usage-overview")).getByText("Over 90% used")).toBeTruthy();
    fireEvent.click(screen.getByTestId("usage-attention-trigger"));
    const panel = screen.getByTestId("usage-attention-panel");
    fireEvent.click(within(panel).getByRole("button", { name: /Codex.*Over 90% used/ }));
    const drawer = await screen.findByRole("dialog");
    expect(drawer.querySelector("[data-focused=true]")).toBeTruthy();
    expect(screen.getByTestId("board-location")).toHaveTextContent("quotaFocus=7d");
  });

  it("links a host's reported reading to its pool and shows its freshness", async () => {
    const data = usageBoardData();
    const host = data.accounts[0].hosts[0];
    host.observed_at = host.read_at;
    host.freshness = "old";
    mocks.overview.current = { ...LOADED, data };
    renderBoard();
    const section = screen.getByText("Current host accounts").closest("details")!;
    const entry = within(section).getByRole("button", {
      name: /workstation.*Codex.*Stale reading/,
    });
    expect(entry.querySelector("time")).toHaveAttribute("datetime");
    fireEvent.click(entry);
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText(/Stale reading/)).toBeTruthy();
    expect(screen.getByTestId("board-location")).toHaveTextContent("reportHost=h1");
  });
});

describe("detail tips on a phone", () => {
  it("opens the window card by tapping its ring", async () => {
    renderBoard("/usage/board?account=codex&view=details");
    const ring = within(await screen.findByRole("dialog")).getAllByTestId("usage-ring")[0];
    fireEvent.click(ring);
    expect(await screen.findByTestId("usage-tip-card")).toBeTruthy();
  });
});

describe("UsageSettingsDrawer sections and dismissal", () => {
  it("lists hidden and visible accounts with last push time, mounts Quota rules, and closes on close button, Escape, and header swipe-right", async () => {
    const data = usageBoardData();
    data.accounts[0].source_at = 1_793_000_000;
    mocks.overview.current = { ...LOADED, data };
    mocks.board.current = {
      ...(mocks.board.current as object),
      hidden: [data.accounts[0].id],
    };
    renderBoard("/usage/board?settings=1");
    const drawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(drawer).getByText("Display")).toBeTruthy();
    expect(within(drawer).getByText(/Last push:/)).toBeTruthy();
    expect(
      within(drawer).getByRole("switch", {
        name: `Show ${data.accounts[0].display_name} on the board`,
      }),
    ).toHaveAttribute("aria-checked", "false");
    expect(within(drawer).getByLabelText("Tight below (%)")).toBeTruthy();
    expect(within(drawer).getByLabelText("Low below (%)")).toBeTruthy();
    expect(within(drawer).getByRole("button", { name: "Save quota display" })).toBeTruthy();

    fireEvent.click(within(drawer).getByRole("button", { name: "Close settings" }));
    await waitFor(() => {
      expect(screen.getByTestId("board-location").textContent).toBe("/usage/board");
      expect(screen.queryByRole("dialog", { name: "Usage settings" })).toBeNull();
      expect(screen.getByTestId("usage-settings-trigger")).toHaveFocus();
    });

    const trigger = screen.getByTestId("usage-settings-trigger");
    trigger.focus();
    fireEvent.click(trigger);
    expect(screen.getByTestId("board-location").textContent).toBe("/usage/board?settings=1");
    const reopened = screen.getByRole("dialog", { name: "Usage settings" });
    fireEvent.keyDown(reopened, { key: "Escape" });
    await waitFor(() => {
      expect(screen.getByTestId("board-location").textContent).toBe("/usage/board");
      expect(screen.queryByRole("dialog", { name: "Usage settings" })).toBeNull();
      expect(trigger).toHaveFocus();
    });

    trigger.focus();
    fireEvent.click(trigger);
    const header = screen
      .getByRole("dialog", { name: "Usage settings" })
      .querySelector(".usage-drawer-header") as HTMLElement;
    fireEvent.pointerDown(header, { clientX: 20 });
    fireEvent.pointerUp(header, { clientX: 110 });
    await waitFor(() => {
      expect(screen.getByTestId("board-location").textContent).toBe("/usage/board");
      expect(screen.queryByRole("dialog", { name: "Usage settings" })).toBeNull();
      expect(trigger).toHaveFocus();
    });
  });

  it("restores focus to the Connect CTA even after crossing 1024px while open", async () => {
    let desktop = true;
    const listeners = new Set<() => void>();
    const originalMatchMedia = window.matchMedia;
    vi.stubGlobal("matchMedia", () => ({
      get matches() {
        return desktop;
      },
      media: "(min-width: 1024px)",
      addEventListener: (_: string, cb: () => void) => listeners.add(cb),
      removeEventListener: (_: string, cb: () => void) => listeners.delete(cb),
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
      onchange: null,
    }));
    try {
      mocks.overview.current = { ...LOADED, data: { accounts: [] } };
      renderBoard("/usage/board");
      const cta = screen.getByRole("button", { name: "Connect a source" });
      cta.focus();
      fireEvent.click(cta);
      expect(screen.getByRole("dialog", { name: "Usage settings" })).toBeInTheDocument();

      // Flip across 1024px, then close right away inside the same batch so any
      // deferred cleanup from the previous Content does not steal focus to the gear.
      act(() => {
        desktop = false;
        for (const cb of listeners) cb();
        fireEvent.click(
          within(screen.getByRole("dialog", { name: "Usage settings" })).getByRole("button", {
            name: "Close settings",
          }),
        );
      });
      await waitFor(() => {
        expect(screen.queryByRole("dialog", { name: "Usage settings" })).toBeNull();
        expect(cta).toHaveFocus();
      });

      // Reset back to desktop, reopen, cross 1024px so Radix actually remounts, and verify Escape restores CTA focus.
      act(() => {
        desktop = true;
        for (const cb of listeners) cb();
      });
      cta.focus();
      fireEvent.click(cta);
      await waitFor(() => expect(document.body).not.toHaveAttribute("data-scroll-locked"));
      const beforeResize = screen.getByRole("dialog", { name: "Usage settings" });
      act(() => {
        desktop = false;
        for (const cb of listeners) cb();
      });
      await waitFor(() => expect(document.body).toHaveAttribute("data-scroll-locked"));
      const afterResize = screen.getByRole("dialog", { name: "Usage settings" });
      expect(afterResize).not.toBe(beforeResize);
      fireEvent.keyDown(afterResize, { key: "Escape" });
      await waitFor(() => {
        expect(screen.queryByRole("dialog", { name: "Usage settings" })).toBeNull();
        expect(cta).toHaveFocus();
      });
    } finally {
      vi.stubGlobal("matchMedia", originalMatchMedia);
    }
  });

  it("shows Display loading and retryable failure states instead of empty state", () => {
    mocks.overview.current = { isPending: true, error: null, refetch: vi.fn(), data: undefined };
    renderBoard("/usage/board?settings=1");
    const loadingDrawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(loadingDrawer).getByText("Reading your usage…")).toBeTruthy();
    expect(within(loadingDrawer).queryByText("No accounts reported yet.")).toBeNull();
    cleanup();

    const refetch = vi.fn();
    mocks.overview.current = {
      isPending: false,
      error: new Error("timeout"),
      refetch,
      data: undefined,
    };
    renderBoard("/usage/board?settings=1");
    const errorDrawer = screen.getByRole("dialog", { name: "Usage settings" });
    const display = within(errorDrawer)
      .getByRole("heading", { name: "Display" })
      .closest("section")!;
    expect(within(display).getByText("Usage could not be read")).toBeTruthy();
    expect(
      within(display).getByText("The reading could not be fetched from this server."),
    ).toBeTruthy();
    expect(within(display).queryByText("timeout")).toBeNull();
    expect(within(display).queryByText("No accounts reported yet.")).toBeNull();
    fireEvent.click(within(display).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    cleanup();

    mocks.overview.current = { ...LOADED, data: { accounts: [] } };
    renderBoard("/usage/board?settings=1");
    const emptyDrawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(emptyDrawer).getByText("No accounts reported yet.")).toBeTruthy();
  });

  it.each([
    ["dark", "light"],
    ["light", "dark"],
  ] as const)(
    "isolates %s shell from ?theme=%s across board, drawer, switch, select, and Add price source dialog",
    async (shellMode, boardMode) => {
      const github = PALETTES.find((palette) => palette.id === "github")!;
      const hadDark = document.documentElement.classList.contains("dark");
      const hadLight = document.documentElement.classList.contains("light");
      document.documentElement.classList.toggle("dark", shellMode === "dark");
      document.documentElement.classList.toggle("light", shellMode === "light");
      useThemePaletteStore.setState({ selection: "github" });
      useThemeModePreviewStore.setState({ mode: null });
      const fixture = usageBoardData();
      mocks.info.current = { ...SERVER_INFO, is_admin: true };
      mocks.overview.current = { ...LOADED, data: fixture };
      const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
        const url = String(input instanceof Request ? input.url : input);
        const payload = url.includes("/events")
          ? { events: [], next_before: null }
          : url.includes("/sources")
            ? { sources: [] }
            : url.includes("/activity")
              ? { accounts: [] }
              : url.includes("/models")
                ? { models: [] }
                : {
                    source: "builtin",
                    format: null,
                    url: null,
                    can_edit: true,
                    model_count: 1,
                    fetched_at: 1,
                    version: "1",
                    state: "fresh",
                    error: null,
                  };
        return new Response(JSON.stringify(payload), {
          headers: { "Content-Type": "application/json" },
        });
      });
      try {
        const { container } = renderBoard(`/usage/board?theme=${boardMode}&settings=1`);
        expect(useThemeModePreviewStore.getState().mode).toBeNull();
        const scroll = container.querySelector(".usage-scroll") as HTMLElement;
        expect(scroll).toHaveClass(boardMode);
        expect(scroll).toHaveAttribute("data-theme", "github");
        expect(scroll.style.getPropertyValue("--background")).toBe(
          github.tokens[boardMode].background,
        );
        const drawer = screen.getByTestId("usage-settings-drawer");
        expect(scroll.contains(drawer)).toBe(true);
        expect(drawer).toHaveClass(boardMode);
        expect(drawer).toHaveAttribute("data-theme", "github");
        expect(drawer.style.getPropertyValue("--background")).toBe(
          github.tokens[boardMode].background,
        );

        const displaySwitch = within(drawer).getByRole("switch", {
          name: `Show ${fixture.accounts[0].display_name} on the board`,
        });
        expect(scroll.contains(displaySwitch)).toBe(true);
        const priceSelect = await within(drawer).findByLabelText("Price source");
        expect(scroll.contains(priceSelect)).toBe(true);
        const addPrice = within(drawer).getByRole("button", { name: "Add price source URL" });
        fireEvent.click(addPrice);
        const priceDialog = await screen.findByRole("dialog", { name: "Add price source" });
        expect(scroll.contains(priceDialog)).toBe(true);
        expect(priceDialog).toHaveClass("menu-surface");
      } finally {
        fetchSpy.mockRestore();
        document.documentElement.classList.toggle("dark", hadDark);
        document.documentElement.classList.toggle("light", hadLight);
        useThemePaletteStore.setState({ selection: "omni" });
      }
    },
  );

  it("resets the Pools tab link to /usage/board when leaving account details", () => {
    renderBoard("/usage/board?account=codex&view=details");
    const tabs = screen.getByRole("navigation", { name: "Usage pages", hidden: true });
    expect(within(tabs).getByText("Pools")).toHaveAttribute("href", "/usage/board");
    cleanup();
    renderBoard("/frame/usage/board?theme=dark&account=codex&view=details");
    const frameTabs = screen.getByRole("navigation", { name: "Usage pages", hidden: true });
    expect(within(frameTabs).getByText("Pools")).toHaveAttribute(
      "href",
      "/frame/usage/board?theme=dark",
    );
  });

  it("saves quota threshold changes from the drawer Quota rules section", () => {
    renderBoard("/usage/board?settings=1");
    const drawer = screen.getByRole("dialog", { name: "Usage settings" });
    fireEvent.change(within(drawer).getByLabelText("Tight below (%)"), { target: { value: "70" } });
    fireEvent.change(within(drawer).getByLabelText("Low below (%)"), { target: { value: "30" } });
    fireEvent.click(within(drawer).getByRole("button", { name: "Save quota display" }));
    const preferences = readSessionCollabPreferences();
    expect(preferences).toMatchObject({
      quotaTightBelowPct: 70,
      quotaLowBelowPct: 30,
    });
  });
});

it.each([
  ["/frame", "dark"],
  ["", "light"],
])(
  "keeps the selected account, its settings and the %s theme navigation together",
  (prefix, theme) => {
    const path = `${prefix}/usage/board`;
    renderBoard(`${path}?theme=${theme}`);
    const board = within(screen.getByTestId("usage-overview"));
    const codex = board.getByRole("button", { name: "Codex" });
    fireEvent.click(codex);
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      `${path}?theme=${theme}&pool=codex`,
    );
    fireEvent.click(screen.getByRole("button", { name: "Account settings" }));
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      `${path}?theme=${theme}&pool=codex&poolView=settings`,
    );
    expect(
      screen.getByRole("heading", { name: "Account settings" }).closest(".usage-drawer"),
    ).toHaveClass(theme);
    expect(document.querySelector("[data-usage-theme]")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Account details" }));
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      `${path}?theme=${theme}&pool=codex`,
    );
    expect(screen.getByText("Usage tools")).toBeInTheDocument();
  },
);

it("returns from account issues to the original focused detail and keeps the frame theme", () => {
  const path = "/frame/usage/board";
  renderBoard(`${path}/codex/issues?focus=Pool+B&theme=dark`);
  const drawer = screen.getByRole("dialog", { name: "Codex" });
  expect(within(drawer).getByRole("heading", { name: /issues/i })).toBeVisible();
  fireEvent.click(within(drawer).getByRole("button", { name: "Account details" }));
  expect(screen.getByTestId("board-location")).toHaveTextContent(
    `${path}?focus=Pool+B&theme=dark&pool=codex`,
  );
  expect(screen.getByText("Usage tools")).toBeInTheDocument();
});

it("loads event history for the open pool when Records is expanded", async () => {
  const fetch = vi
    .spyOn(globalThis, "fetch")
    .mockImplementation(async () => Response.json({ accounts: [], events: [], sources: [] }));
  try {
    renderBoard("/usage/board?pool=codex");
    const drawer = within(screen.getByRole("dialog", { name: "Codex" }));
    expect(fetch.mock.calls.map(([value]) => String(value))).not.toEqual(
      expect.arrayContaining([expect.stringContaining("/usage/events?")]),
    );
    fireEvent.click(drawer.getByText("Records", { exact: true }));
    await waitFor(() =>
      expect(fetch.mock.calls.map(([value]) => String(value))).toEqual(
        expect.arrayContaining([
          expect.stringContaining("/usage/events?limit=6&account=codex"),
          expect.stringContaining("/usage/sources?account=codex"),
        ]),
      ),
    );
  } finally {
    fetch.mockRestore();
  }
});

it.each(["", "/frame"])("keeps the analysis theme on the issues round trip under %j", (prefix) => {
  const path = `${prefix}/usage/board`;
  renderBoard(`${path}/analysis?theme=light`);
  fireEvent.click(screen.getByText("Analysis tools"));
  fireEvent.click(screen.getByRole("link", { name: "Issues" }));
  expect(screen.getByTestId("board-location")).toHaveTextContent(`${path}/issues?theme=light`);
  fireEvent.click(screen.getByRole("link", { name: "Back to Analysis" }));
  expect(screen.getByTestId("board-location")).toHaveTextContent(`${path}/analysis?theme=light`);
});

describe("Account detail composition", () => {
  it("gives long window disclosures a named keyboard button and the same tap tip", async () => {
    const data = usageBoardData();
    const account = data.accounts[0];
    const name = "Monthly quota window with a meaningful full-name suffix";
    account.windows = [{ ...account.windows[0], label: name }];
    mocks.overview.current = { ...LOADED, data };
    renderBoard(`/usage/board?account=${encodeURIComponent(account.id)}&view=details`);
    const trigger = screen.getByRole("button", { name: `${name} details` });
    expect(trigger.tabIndex).toBe(0);
    expect(trigger.querySelector("button")).toBeNull();
    const matches = vi
      .spyOn(trigger, "matches")
      .mockImplementation((selector) => selector === ":focus-visible");
    fireEvent.focus(trigger);
    expect(await within(screen.getByTestId("usage-tip-card")).findByText(name)).toBeTruthy();
    fireEvent.keyDown(trigger, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("usage-tip-card")).toBeNull());
    matches.mockRestore();
    fireEvent.click(trigger);
    expect(await within(screen.getByTestId("usage-tip-card")).findByText(name)).toBeTruthy();
  });

  it("shows each balance once in Quota after the card windows", () => {
    const data = usageBoardData();
    const account = data.accounts[0];
    account.balances = [{ id: "balance", remaining: 298.24, unit: "CNY" }];
    account.balance_freshness = "fresh";
    mocks.overview.current = { ...LOADED, data };
    renderBoard(`/usage/board?account=${encodeURIComponent(account.id)}&view=details`);
    const balance = within(screen.getByRole("dialog")).getByTitle("¥298.24");
    const quota = within(screen.getByRole("dialog"))
      .getByText("Quota", { exact: true })
      .closest("section")!;
    expect(quota.contains(balance)).toBe(true);
    const rings = within(quota).getAllByTestId("usage-ring");
    expect(
      rings.at(-1)!.compareDocumentPosition(balance) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("prioritizes the requested quota group and retains support workflows", () => {
    const data = usageBoardData();
    const account = data.accounts[0];
    account.windows = [
      { ...account.windows[0], id: "first", group: "Pool A" },
      { ...account.windows[0], id: "second", group: "Pool B" },
    ];
    mocks.overview.current = { ...LOADED, data };
    const view = renderBoard(`/usage/board/${encodeURIComponent(account.id)}?focus=Pool%20B`);
    expect(view.container.querySelector("[data-pool]")?.getAttribute("data-pool")).toBe("Pool B");
    expect(screen.getByRole("group", { name: "Cost time range" })).toBeTruthy();
    expect(
      within(screen.getByRole("dialog")).getByText("Hosts", { exact: true }).closest("details")
        ?.open,
    ).toBe(false);
    expect(screen.getByText("Records", { exact: true })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Account settings" })).toBeVisible();
    expect(screen.getByRole("link", { name: "Models" })).toHaveAttribute(
      "href",
      expect.stringContaining("poolView=models"),
    );
  });

  it("keeps failed overview reads visible instead of claiming the account was removed", () => {
    mocks.overview.current = { ...LOADED, error: new Error("Source unavailable"), data: undefined };
    renderBoard("/usage/board?account=example&view=details");
    expect(within(screen.getByRole("dialog")).getByText("Usage could not be read")).toBeTruthy();
    expect(screen.queryByText("This account is not on the board any more.")).toBeNull();
  });
});

describe("Action-row cleanup and Model pools removal", () => {
  it("omits any external Model pools links or settings from the Usage module", () => {
    mocks.extensions.current = [
      {
        id: "example.pools",
        pages: [{ id: "model-pools", title: "Example pool explorer", route: "main" }],
      },
    ];
    mocks.board.current = {
      ...(mocks.board.current as object),
      modelPoolsPage: "/extensions/example.pools/main",
    };
    renderBoard("/usage/board?settings=1");
    expect(screen.queryByRole("link", { name: /Model pools/ })).toBeNull();
    expect(screen.queryByText(/Model pools/)).toBeNull();
  });
});

it("uses server Token coverage for a measured free pool", async () => {
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (path) =>
    String(path).includes("/pricing-baseline")
      ? Response.json({ defaults: {}, cards: [], account_classes: { codex: "free" } })
      : Response.json({
          accounts: [
            {
              account: "codex",
              span: { requested_from: 3600, counted_from: 3600, until: 7200, approx: false },
              totals: sampleTotals(null, 9),
              series: [{ at: 3600, ...sampleTotals(null, 9) }],
              previous: null,
              chart: {
                bucket_unit: "day",
                tz: "UTC",
                mark: "≥",
                previous_mark: null,
                money: [{ at: 3600, now: null, previous: null, bucket: null }],
                tokens: [
                  {
                    at: 3600,
                    now: 27,
                    previous: 10,
                    bucket: 27,
                    now_incomplete: true,
                    previous_incomplete: true,
                    bucket_incomplete: true,
                  },
                ],
              },
            },
          ],
        }),
  );
  try {
    renderBoard("/usage/board?pool=codex");
    await screen.findByText("≥27", { selector: ".usage-legend b" });
    const chartTotals = screen.getAllByTestId("usage-chart-now");
    expect(chartTotals).toHaveLength(1);
    expect(chartTotals[0]).toHaveTextContent("≥27");
    expect(screen.getByText("≥10", { selector: ".usage-legend b" })).toBeVisible();
    expect(fetch.mock.calls.map(([value]) => String(value))).toEqual(
      expect.arrayContaining([expect.stringMatching(/range=period.*chart=true/)]),
    );
  } finally {
    fetch.mockRestore();
  }
});

it("replaces the drawer entry for Set pricing and preserves Back", async () => {
  renderBoard("/usage/board", "/usage/board/analysis");
  fireEvent.click(screen.getByRole("button", { name: /^Codex$/ }));
  const drawer = await screen.findByRole("dialog", { name: "Codex" });
  fireEvent.click(within(drawer).getByRole("link", { name: "Set pricing" }));
  expect(screen.getByTestId("board-location")).toHaveTextContent(
    "/usage/board?pool=codex&poolView=settings#usage-pricing",
  );
  fireEvent.click(within(drawer).getByRole("button", { name: "Close pool details" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Codex" })).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));
  expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board/analysis");
});

describe("Proven pool usage", () => {
  it.each(["tokens", "money"])("scopes %s tools to the selected pool", async (unit) => {
    const account = usageBoardData().accounts[0].id;
    mocks.board.current = { ...(mocks.board.current as object), unit };
    const totals = sampleTotals(3.2, 1000);
    const now = Date.now() / 1000;
    const span = {
      requested_from: now - 86400,
      counted_from: now - 86400,
      until: now,
      approx: false,
    };
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            events: [],
            sources: [],
            pool_activity: {
              account,
              span,
              totals,
              series: [{ at: now - 3600, ...totals }],
              models: [{ model: "selected-model", ...totals }],
              hosts: [],
            },
            pool_chart: {
              bucket_unit: "day",
              tz: "UTC",
              mark: null,
              previous_mark: null,
              money: [{ at: now - 3600, now: 3.2, previous: 1.2, bucket: 3.2 }],
              tokens: [{ at: now - 3600, now: 1000, previous: 400, bucket: 1000 }],
            },
            generated_at: now,
            accounts: [
              {
                account,
                span: { requested_from: now - 86400, counted_from: now - 86400, until: now },
                totals: sampleTotals(99, 99999),
                series: [],
                previous: null,
                models: [{ model: "parent-model", ...sampleTotals(99, 99999) }],
              },
            ],
            previous: {
              generated_at: now,
              span: {
                requested_from: now - 172800,
                counted_from: now - 172800,
                until: now - 86400,
                approx: false,
              },
              account_spans: {},
              pool_catalog: [
                {
                  parent_account_id: account,
                  pool_id: "pool-a",
                  display_name: "Pool A",
                  usage_available: true,
                },
              ],
              pool_activity: {
                span: { ...span, counted_from: now - 172800, until: now - 86400 },
                totals: sampleTotals(1.2, 400),
                series: [],
              },
              pools: [
                {
                  parent_account_id: account,
                  pool_id: "pool-a",
                  channel: "usage",
                  totals: sampleTotals(1.2, 400),
                },
              ],
              rows: [
                {
                  parent_account_id: account,
                  pool_id: "pool-a",
                  channel: "usage",
                  hour: now - 90000,
                  model: "raw-model",
                  cost_usd: 98,
                  tokens: 98989,
                  contributes_money: true,
                  contributes_usage: true,
                },
              ],
            },
            span: {
              requested_from: now - 86400,
              counted_from: now - 86400,
              until: now,
              approx: false,
            },
            account_spans: {},
            pool_catalog: [
              {
                parent_account_id: account,
                pool_id: "pool-a",
                display_name: "Pool A",
                usage_available: true,
              },
            ],
            pools: [
              {
                parent_account_id: account,
                pool_id: "pool-a",
                channel: "usage",
                totals: sampleTotals(98, 98989),
              },
              {
                parent_account_id: account,
                pool_id: "pool-b",
                channel: "usage",
                totals: sampleTotals(99, 99999),
              },
            ],
            rows: [
              {
                parent_account_id: account,
                pool_id: "pool-a",
                channel: "usage",
                hour: now - 3600,
                model: "raw-model",
                cost_usd: 98,
                tokens: 98989,
                contributes_money: true,
                contributes_usage: true,
              },
              {
                parent_account_id: account,
                pool_id: "pool-b",
                channel: "usage",
                hour: now - 3600,
                model: "other-model",
                cost_usd: 99,
                tokens: 99999,
                contributes_money: true,
                contributes_usage: true,
              },
            ],
          }),
          { headers: { "Content-Type": "application/json" } },
        ),
    );
    try {
      renderBoard(`/usage/board/${encodeURIComponent(account)}?focus=Pool%20A`);
      const cells = screen.getByRole("group", { name: "Cost time range" });
      await waitFor(() =>
        expect(
          [...cells.querySelectorAll("b")].filter((el) => el.textContent === "$3.20"),
        ).toHaveLength(2),
      );
      await waitFor(() =>
        expect(cells.closest("section")!.textContent).toContain("Previous $1.20"),
      );
      fireEvent.click(screen.getByText("Cost breakdown", { exact: true }));
      expect(
        within(screen.getByText("Cost breakdown", { exact: true }).closest("details")!).getByText(
          "selected-model",
          { exact: true },
        ).parentElement?.textContent,
      ).toContain("$3.20");
      expect(screen.queryByText("other-model", { exact: true })).toBeNull();
      expect(within(cells).queryByText("$99.00")).toBeNull();
      fireEvent.click(screen.getByText("Usage tools", { exact: true }));
      const tools = screen.getByText("Usage tools", { exact: true }).closest("details")!;
      fireEvent.click(within(tools).getByText("By model", { exact: true }));
      expect(within(tools).getByText("selected-model", { exact: true })).toBeTruthy();
      expect(
        within(tools).getByText("selected-model", { exact: true }).parentElement?.textContent,
      ).toContain(unit === "tokens" ? "1K" : "$3.20");
      expect(tools.querySelector(".text-3xl")?.textContent).toContain(
        unit === "tokens" ? "1K" : "$3.20",
      );
      expect(tools.textContent).not.toContain("99,999");
      expect(tools.textContent).not.toContain("parent-model");
      expect(tools.textContent).not.toContain("raw-model");
      expect(tools.textContent).not.toContain("other-model");
    } finally {
      fetch.mockRestore();
    }
  });

  it("keeps Usage tools unknown when the focused pool has no proven cohort", async () => {
    const account = usageBoardData().accounts[0].id;
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            events: [],
            sources: [],
            generated_at: Date.now() / 1000,
            accounts: [
              {
                account,
                span: { requested_from: 1, counted_from: 1, until: 2, approx: false },
                totals: sampleTotals(99, 99999),
                series: [],
                previous: null,
              },
            ],
            pool_catalog: [],
            pools: [],
            rows: [],
          }),
        ),
    );
    try {
      renderBoard(`/usage/board/${encodeURIComponent(account)}?focus=Unproven`);
      fireEvent.click(screen.getByText("Usage tools", { exact: true }));
      const tools = screen.getByText("Usage tools", { exact: true }).closest("details")!;
      expect(
        await within(tools).findByText(
          "Not reported · No proven usage for this pool.",
          {},
          { timeout: 10000 },
        ),
      ).toBeTruthy();
      expect(tools.textContent).not.toContain("$99.00");
      expect(within(tools).queryByRole("region", { name: "Cost" })).toBeNull();
    } finally {
      fetch.mockRestore();
    }
  });
});
