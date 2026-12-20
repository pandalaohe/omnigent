import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ServerInfo } from "@/lib/capabilities";
import type * as UsageBoardDataModule from "./usageBoardData";
import {
  DEFAULT_USAGE_CONTEXT_PREFERENCES,
  type UsageBoardPreferences,
} from "@/lib/usageContextPreferences";

import { UsageBoardRoute } from "./UsageBoardRoute";
import { usageBoardData } from "./usageBoardFixtures";
import {
  formatPercent,
  formatRingIntegerPercent,
  formatTimeLeft,
  stateTone,
} from "./usageBoardFormat";
import { boardBands, moveTile, seedBands } from "./usageBoardLayout";
import { bandPeakPercent, stitchedCardPoolSummary } from "./usageBoardSelect";
import { windowTip } from "./usageBoardTips";
import { UsageBoardSettings } from "./UsageBoardSettings";
import { UsageTipCard } from "./UsageTip";

const mocks = vi.hoisted(() => ({
  overview: { current: undefined as unknown },
  info: { current: undefined as unknown },
  board: {
    current: {
      enabled: true,
      density: "std",
      bands: [],
      windows: {},
      renewals: {},
      hidden: [],
    } as UsageBoardPreferences,
  },
  collab: { current: undefined as unknown },
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => mocks.info.current,
  useCachedServerInfo: () => mocks.info.current,
}));

vi.mock("./usageBoardData", async (importOriginal) => ({
  ...(await importOriginal<typeof UsageBoardDataModule>()),
  useUsageOverview: () => mocks.overview.current,
}));

vi.mock("@/hooks/useUsageContextPreferences", () => ({
  useUsageContextPreferences: () => ({
    ...DEFAULT_USAGE_CONTEXT_PREFERENCES,
    board: mocks.board.current,
  }),
}));

vi.mock("@/hooks/useSessionCollabPreferences", () => ({
  useSessionCollabPreferences: () => mocks.collab.current,
}));

const SERVER_INFO = {
  usage_board_enabled: true,
} as unknown as ServerInfo;

const LOADED = { isPending: false, error: null, refetch: vi.fn(), data: { accounts: [] } };

function LocationProbe() {
  const { pathname, search, hash } = useLocation();
  return (
    <span data-testid="board-location">
      {pathname}
      {search}
      {hash}
    </span>
  );
}

function renderRoute(path = "/usage/board") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <LocationProbe />
        <Routes>
          <Route path="/usage/board" element={<UsageBoardRoute view="board" />} />
          <Route path="/usage/board/cost" element={<UsageBoardRoute view="cost" />} />
          <Route path="/usage/board/analysis" element={<UsageBoardRoute view="cost" />} />
          <Route path="/usage/board/:accountId" element={<UsageBoardRoute view="account" />} />
          <Route
            path="/usage/board/:accountId/settings"
            element={<UsageBoardRoute view="account_settings" />}
          />
          <Route path="/settings/general" element={<div>settings page</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.info.current = SERVER_INFO;
  mocks.overview.current = LOADED;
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

afterEach(() => cleanup());

describe("formatting", () => {
  it("writes time left in two units, and only minutes under an hour", () => {
    expect(formatTimeLeft(6 * 86_400 + 2 * 3_600)).toBe("6d 2h");
    expect(formatTimeLeft(4 * 3_600 + 51 * 60)).toBe("4h 51m");
    expect(formatTimeLeft(45 * 60)).toBe("45m");
    expect(formatTimeLeft(null)).toBe("");
  });

  it("reads a sliver above zero as <1, and nothing as an em dash", () => {
    expect(formatPercent(0.4)).toBe("<1");
    expect(formatPercent(0)).toBe("0");
    expect(formatPercent(null)).toBe("—");
  });

  it("maps the server's pace states to the three colours", () => {
    expect(stateTone("ok")).toBe("ok");
    expect(stateTone("tight")).toBe("warn");
    expect(stateTone("low")).toBe("crit");
    expect(stateTone("exhausted")).toBe("crit");
    expect(stateTone("stale")).toBe("mute");
    expect(stateTone("past_reset")).toBe("mute");
  });
});

describe("board", () => {
  it("shows one card per visible pool and gives quota plus Credits two columns", () => {
    const data = usageBoardData();
    data.accounts[0].balances = [{ id: "credits", remaining: 49_651, unit: "credits" }];
    mocks.overview.current = { ...LOADED, data };
    renderRoute();
    const board = within(screen.getByTestId("usage-overview"));
    expect(board.getAllByTestId("usage-tile")).toHaveLength(data.accounts.length);
    const codex = board.getByRole("button", { name: "Codex" }).closest("article");
    expect(codex).toHaveAttribute("data-span", "2");
    expect(within(codex!).getByTestId("usage-balances")).toBeVisible();
    const grok = board.getByRole("button", { name: "Grok" }).closest("article");
    expect(grok).toHaveAttribute("data-span", "1");
    expect(within(grok!).getByTestId("usage-ring")).toHaveAttribute("data-state", "none");
  });

  it("selects an account in the URL and displays every quota window", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    renderRoute();
    const board = within(screen.getByTestId("usage-overview"));
    const codex = board.getByRole("button", { name: "Codex" });
    const claude = board.getByRole("button", { name: "Claude" });
    fireEvent.click(codex);
    await waitFor(() => expect(codex).toHaveAttribute("aria-expanded", "true"));
    expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board?pool=codex");
    const drawer = screen.getByRole("dialog", { name: "Codex" });
    expect(within(drawer).getAllByText(/^Resets /)).toHaveLength(2);
    expect(screen.getByTestId("usage-overview")).toBeVisible();
    fireEvent.click(claude);
    expect(screen.getByRole("dialog", { name: "Claude" })).toBeVisible();
    expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board?pool=claude");
    fireEvent.click(claude);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("board-location").textContent).toBe("/usage/board");
  });

  it("replaces an old account URL with a selected overview and retains its theme and fragment", () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    renderRoute("/usage/board/codex?theme=dark#quota");
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      "/usage/board?theme=dark&pool=codex#quota",
    );
    expect(screen.getByTestId("usage-overview").closest(".usage-scroll")).toHaveClass("dark");
    expect(document.querySelector("[data-usage-theme]")).toBeNull();
    const drawer = screen.getByRole("dialog", { name: "Codex" });
    expect(drawer).toHaveClass("dark");
    fireEvent.click(within(drawer).getByRole("button", { name: "Close pool details" }));
    expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board?theme=dark");
  });

  it("keeps default values and unknown parameters on a legacy analysis bookmark", () => {
    const suffix = "?range=d30&extra=keep&group=account&theme=invalid#summary";
    renderRoute(`/usage/board/cost${suffix}`);
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      `/usage/board/analysis${suffix}`,
    );
    const scroll = screen.getByRole("heading", { level: 1 }).closest(".usage-scroll");
    expect(scroll).not.toHaveClass("dark");
    expect(scroll).not.toHaveClass("light");
    expect(document.querySelector("[data-usage-theme]")).toBeNull();
  });

  it("shows the stale reading and the value-only quota on their selected account", () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    renderRoute("/usage/board?account=claude");
    const quota = screen.getByRole("heading", { name: "Quota" }).closest("section")!;
    expect(within(quota).getByText("Read 3 h ago")).toBeTruthy();
    expect(within(quota).getByTestId("usage-ring")).toHaveAttribute("data-tone", "mute");
    cleanup();
    renderRoute("/usage/board?account=litellm");
    expect(within(screen.getByRole("dialog")).getByTestId("usage-figure")).toHaveTextContent(
      "$41.00",
    );
  });

  it("keeps settings controls off the board and the detail page", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    renderRoute();
    await screen.findByTestId("usage-overview");
    expect(screen.queryAllByRole("switch").length).toBe(0);
    expect(screen.queryAllByRole("radio").length).toBe(0);
  });

  it("leaves an account the user switched off off the board, keeping its page", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    mocks.board.current = { ...mocks.board.current, hidden: ["codex"] };
    renderRoute();
    await screen.findByTestId("usage-overview");
    expect(screen.queryByText("Codex")).toBeNull();
    cleanup();
    // A bookmark to the account still resolves: the switch hides it from the
    // board, it does not delete its reading.
    renderRoute("/usage/board/codex");
    expect(await screen.findByRole("heading", { level: 2, name: "Codex" })).toBeTruthy();
  });

  it("shows server spend in four ordered links and passes only visible accounts", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    mocks.board.current = { ...mocks.board.current, hidden: ["codex"] };
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = new URL(String(input), "https://example.test");
      if (url.pathname.endsWith("/activity")) return Response.json({ accounts: [] });
      if (!url.pathname.endsWith("/activity/spend")) return Response.json({}, { status: 404 });
      expect(url.searchParams.getAll("board_account")).toEqual(
        usageBoardData()
          .accounts.map(({ id }) => id)
          .filter((id) => id !== "codex")
          .sort(),
      );
      return Response.json(
        Object.fromEntries(
          ["d30", "today", "h24", "d7"].map((range, index) => [
            range,
            {
              currency: "USD",
              state: index === 2 ? "partial" : "exact",
              formatted: {
                low: index === 2 ? "2.00" : `${index + 10}.00`,
                high: index === 2 ? null : `${index + 10}.00`,
              },
            },
          ]),
        ),
      );
    });
    try {
      renderRoute("/usage/board?theme=dark&focus=codex");
      const spend = await screen.findByTestId("usage-pool-spend");
      await within(spend).findByText("≥$2.00");
      const calendar =
        "The 7-day and 30-day calendar windows start at local midnight on the first included day.";
      fireEvent.click(within(spend).getByRole("button", { name: calendar }));
      expect(screen.getByTestId("usage-tip-card")).toHaveTextContent(calendar);
      const links = within(spend).getAllByRole("link");
      expect(links.map((link) => link.getAttribute("href"))).toEqual([
        "/usage/board/analysis?theme=dark",
        "/usage/board/analysis?range=today&theme=dark",
        "/usage/board/analysis?range=h24&theme=dark",
        "/usage/board/analysis?range=d7&theme=dark",
      ]);
      expect(links[0]).toHaveTextContent("$10.00");
    } finally {
      fetch.mockRestore();
    }
  });

  it("says an unknown account is gone rather than rendering an empty page", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    renderRoute("/usage/board/nobody");
    expect(await screen.findByText("This account is not on the board any more.")).toBeTruthy();
  });

  it("keeps the direct route open when the sidebar item is hidden", () => {
    mocks.board.current = { ...mocks.board.current, enabled: false };
    renderRoute();
    expect(screen.getByRole("heading", { level: 1, name: "Usage" })).toBeTruthy();
    expect(screen.queryByText("Usage board is off")).toBeNull();
  });

  it("keeps account and account settings sub-routes reachable when the board switch is off", async () => {
    mocks.overview.current = { ...LOADED, data: usageBoardData() };
    mocks.board.current = { ...mocks.board.current, enabled: false };
    renderRoute("/usage/board/codex");
    expect((await screen.findByRole("heading", { level: 2, name: "Codex" })).textContent).toBe(
      "Codex",
    );
    expect(screen.queryByText("Usage board is off")).toBeNull();
    cleanup();
    renderRoute("/usage/board/codex/settings");
    const drawer = await screen.findByRole("dialog", { name: "Codex" });
    expect(
      within(drawer).getByRole("heading", { level: 3, name: "Account settings" }),
    ).toBeVisible();
    expect(screen.getByTestId("board-location")).toHaveTextContent(
      "/usage/board?pool=codex&poolView=settings",
    );
    expect(screen.getByText("Window")).toBeTruthy();
    expect(screen.getByText("Renews")).toBeTruthy();
    expect(screen.queryByText("Usage board is off")).toBeNull();
  });

  it("says the deployment turned the module off rather than showing an empty board", () => {
    mocks.info.current = { usage_board_enabled: false } as unknown as ServerInfo;
    renderRoute();
    expect(screen.getByText("Usage is off on this server")).toBeTruthy();
  });

  it("shows the empty state CTA and opens the settings drawer via ?settings=1", () => {
    mocks.info.current = {
      usage_board_enabled: true,
      single_user: true,
      push_credentials_required: false,
    } as unknown as ServerInfo;
    renderRoute();
    const empty = screen.getByTestId("usage-empty-state");
    expect(within(empty).getByText("No usage source connected yet")).toBeTruthy();
    fireEvent.click(within(empty).getByRole("button", { name: "Connect a source" }));
    expect(screen.getByTestId("board-location")).toHaveTextContent("/usage/board?settings=1");
    const drawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(drawer).getByRole("heading", { name: "Connect" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Pricing" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Display" })).toBeTruthy();
    expect(within(drawer).getByRole("heading", { name: "Quota rules" })).toBeTruthy();
    expect(within(drawer).getByText("Server deployment only")).toBeTruthy();
    expect(within(drawer).getByText(/No key needed on this machine/i)).toBeTruthy();
    expect(within(drawer).queryByRole("link", { name: "Manage API keys in Settings" })).toBeNull();
    fireEvent.change(within(drawer).getByRole("combobox", { name: "Source type" }), {
      target: { value: "Custom report" },
    });
    fireEvent.click(screen.getByRole("option", { name: "Custom report" }));
    expect(drawer.querySelector("pre")?.textContent ?? "").not.toContain("Authorization: Bearer");
  });

  it("gates the API keys link and bearer header in Connect on push_credentials_required and api_keys_available", () => {
    mocks.info.current = {
      usage_board_enabled: true,
      single_user: false,
      push_credentials_required: true,
      api_keys_available: true,
    } as unknown as ServerInfo;
    const first = renderRoute("/usage/board?settings=1");
    let drawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(
      within(drawer).getByRole("link", { name: "Manage API keys in Settings" }),
    ).toHaveAttribute("href", "/settings/api-keys");
    fireEvent.change(within(drawer).getByRole("combobox", { name: "Source type" }), {
      target: { value: "Custom report" },
    });
    fireEvent.click(screen.getByRole("option", { name: "Custom report" }));
    expect(drawer.querySelector("pre")?.textContent ?? "").toContain(
      "Authorization: Bearer $USAGE_KEY",
    );
    first.unmount();

    mocks.info.current = {
      usage_board_enabled: true,
      single_user: false,
      push_credentials_required: true,
      api_keys_available: false,
    } as unknown as ServerInfo;
    renderRoute("/usage/board?settings=1");
    drawer = screen.getByRole("dialog", { name: "Usage settings" });
    expect(within(drawer).queryByRole("link", { name: "Manage API keys in Settings" })).toBeNull();
    expect(within(drawer).queryByText("Server deployment only")).toBeNull();
  });

  it("shows the loading state while the first read is in flight", () => {
    mocks.overview.current = { ...LOADED, isPending: true, data: undefined };
    renderRoute();
    expect(screen.getByText("Reading your usage…")).toBeTruthy();
  });

  it("reports a failed read instead of drawing an empty board", () => {
    mocks.overview.current = { ...LOADED, error: new Error("Usage read failed (500)") };
    renderRoute();
    expect(screen.getByText("Usage could not be read")).toBeTruthy();
    expect(screen.getByText("Usage read failed (500)")).toBeTruthy();
  });

  it("opens the account's settings without a control on the display page", async () => {
    const data = usageBoardData();
    data.accounts[0] = {
      ...data.accounts[0],
      source: "Quota reader",
      source_type: "subscription",
      source_at: 1794000000,
    };
    mocks.overview.current = { ...LOADED, data };
    renderRoute("/usage/board/codex/settings");
    const drawer = within(await screen.findByRole("dialog", { name: "Codex" }));
    expect(drawer.getByRole("heading", { name: "Account settings" })).toBeVisible();
    // The preview tile and the two rows that apply at once; no Save button.
    expect(screen.queryAllByRole("switch").length).toBe(0);
    expect(screen.queryByText("Save")).toBeNull();
    expect(screen.getByText("Window")).toBeTruthy();
    expect(screen.getByText("Renews")).toBeTruthy();
    expect(screen.getByText("Reported by Quota reader")).toBeTruthy();
    expect(screen.getByText("Source type: subscription")).toBeTruthy();
    expect(screen.getByText(/^Reported (Mon|Tue|Wed|Thu|Fri|Sat|Sun)/)).toBeTruthy();
  });
});

describe("board spend mount", () => {
  it("loads spend cards, period cost, and tile money from include=board without heavy mounts", async () => {
    const requestedUrls: string[] = [];
    const boardData = usageBoardData();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url =
        typeof input === "string" ? input : input instanceof Request ? input.url : String(input);
      requestedUrls.push(url);
      if (url.includes("/usage/activity/spend")) {
        const makeSpend = (text: string) => ({
          state: "exact",
          currency: "USD",
          formatted: { low: text, high: text },
        });
        return new Response(
          JSON.stringify({
            today: makeSpend("3.50"),
            h24: makeSpend("8.00"),
            d7: makeSpend("41.00"),
            d30: makeSpend("120.00"),
            board: {
              account_classes: { codex: "subscription", litellm: "metered" },
              account_money: {
                litellm: {
                  cost_class: "metered",
                  show_money: true,
                  estimated: false,
                  spend: {
                    state: "exact",
                    low: "41.00",
                    high: "41.00",
                    currency: "USD",
                    reason: null,
                    formatted: { low: "41.00", high: "41.00" },
                  },
                },
              },
              period_accounts: [
                {
                  account: "codex",
                  span: {
                    requested_from: 1700000000,
                    counted_from: 1700000000,
                    until: 1700086400,
                    approx: false,
                  },
                  mark: null,
                  totals: {
                    cost_usd: 2.4,
                    counted_cost_usd: 2.4,
                    tokens: 12000,
                    unpriced: 0,
                    per_million: 200,
                    covered_cost_usd: 2.4,
                    covered_tokens: 12000,
                    cost_coverage_pct: 100,
                    tokens_complete: true,
                    requests: 3,
                    failed: 0,
                    failure_pct: 0,
                    reasons: {},
                  },
                  series: [],
                  previous: null,
                },
              ],
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    try {
      mocks.overview.current = { ...LOADED, data: boardData };
      renderRoute("/usage/board");
      await waitFor(() => {
        expect(screen.getByText("$120.00")).toBeTruthy();
      });
      const board = within(screen.getByTestId("usage-overview"));
      const codex = board.getByRole("button", { name: "Codex" }).closest("article")!;
      expect(codex.querySelector(".usage-period")).toHaveTextContent("$2.40");
      const litellm = board.getByRole("button", { name: "LiteLLM" }).closest("article")!;
      expect(litellm).toHaveTextContent("$41.00");
      expect(screen.getAllByText("$41.00").length).toBeGreaterThanOrEqual(2);
      expect(
        requestedUrls.some(
          (url) =>
            url.includes("/usage/activity/spend") &&
            url.includes("include=board") &&
            url.includes("money_range=d7"),
        ),
      ).toBe(true);
      expect(requestedUrls.some((url) => url.includes("/usage/analysis"))).toBe(false);
      expect(requestedUrls.some((url) => url.includes("/usage/pricing-baseline"))).toBe(false);
      expect(
        requestedUrls.some(
          (url) => url.includes("/usage/activity?") && !url.includes("/usage/activity/spend"),
        ),
      ).toBe(false);
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it("omits money_range=period and falls back to range=period analysis without 422", async () => {
    const requestedUrls: string[] = [];
    const boardData = usageBoardData();
    mocks.board.current = { ...mocks.board.current, range: { key: "period" } };
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url =
        typeof input === "string" ? input : input instanceof Request ? input.url : String(input);
      requestedUrls.push(url);
      if (url.includes("/usage/activity/spend")) {
        const makeSpend = (text: string) => ({
          state: "exact",
          currency: "USD",
          formatted: { low: text, high: text },
        });
        return new Response(
          JSON.stringify({
            today: makeSpend("3.50"),
            h24: makeSpend("8.00"),
            d7: makeSpend("41.00"),
            d30: makeSpend("120.00"),
            board: {
              account_classes: { codex: "subscription", litellm: "metered" },
              account_money: {
                litellm: {
                  cost_class: "metered",
                  show_money: true,
                  estimated: false,
                  spend: {
                    state: "exact",
                    low: "41.00",
                    high: "41.00",
                    currency: "USD",
                    reason: null,
                    formatted: { low: "41.00", high: "41.00" },
                  },
                },
              },
              period_accounts: [],
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/usage/analysis")) {
        return new Response(
          JSON.stringify({
            pricing: {
              account_money: {
                litellm: {
                  cost_class: "metered",
                  show_money: true,
                  estimated: false,
                  spend: {
                    state: "exact",
                    low: "19.50",
                    high: "19.50",
                    currency: "USD",
                    reason: null,
                    formatted: { low: "19.50", high: "19.50" },
                  },
                },
              },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    try {
      mocks.overview.current = { ...LOADED, data: boardData };
      renderRoute("/usage/board");
      await waitFor(() => {
        expect(screen.getByText("$120.00")).toBeTruthy();
      });
      const board = within(screen.getByTestId("usage-overview"));
      await waitFor(() => {
        const litellm = board.getByRole("button", { name: "LiteLLM" }).closest("article")!;
        expect(litellm).toHaveTextContent("$19.50");
      });
      expect(requestedUrls.some((url) => url.includes("money_range=period"))).toBe(false);
      expect(
        requestedUrls.some(
          (url) => url.includes("/usage/activity/spend") && url.includes("include=board"),
        ),
      ).toBe(true);
      expect(
        requestedUrls.some(
          (url) => url.includes("/usage/analysis") && url.includes("range=period"),
        ),
      ).toBe(true);
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it("does not display stale previous-range account money while a new range fetch is pending", async () => {
    const boardData = usageBoardData();
    let resolveD30: ((response: Response) => void) | undefined;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url =
        typeof input === "string" ? input : input instanceof Request ? input.url : String(input);
      if (url.includes("money_range=d30")) {
        return new Promise<Response>((resolve) => {
          resolveD30 = resolve;
        });
      }
      const makeSpend = (text: string) => ({
        state: "exact",
        currency: "USD",
        formatted: { low: text, high: text },
      });
      return Promise.resolve(
        new Response(
          JSON.stringify({
            today: makeSpend("3.50"),
            h24: makeSpend("8.00"),
            d7: makeSpend("41.00"),
            d30: makeSpend("120.00"),
            board: {
              account_classes: { codex: "subscription", litellm: "metered" },
              account_money: {
                litellm: {
                  cost_class: "metered",
                  show_money: true,
                  estimated: false,
                  spend: {
                    state: "exact",
                    low: "87.65",
                    high: "87.65",
                    currency: "USD",
                    reason: null,
                    formatted: { low: "87.65", high: "87.65" },
                  },
                },
              },
              period_accounts: [],
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
    });

    try {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      mocks.overview.current = { ...LOADED, data: boardData };
      const ui = () => (
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/usage/board"]}>
            <LocationProbe />
            <Routes>
              <Route path="/usage/board" element={<UsageBoardRoute view="board" />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      );
      const rendered = render(ui());
      const board = within(screen.getByTestId("usage-overview"));
      await waitFor(() => {
        const litellm = board.getByRole("button", { name: "LiteLLM" }).closest("article")!;
        expect(litellm).toHaveTextContent("$87.65");
      });

      mocks.board.current = { ...mocks.board.current, range: { key: "d30" } };
      rendered.rerender(ui());

      await waitFor(() => {
        expect(resolveD30).toBeDefined();
      });
      const litellmWhilePending = board
        .getByRole("button", { name: "LiteLLM" })
        .closest("article")!;
      expect(litellmWhilePending).not.toHaveTextContent("$87.65");
      resolveD30!(new Response(JSON.stringify({}), { status: 200 }));
    } finally {
      fetchSpy.mockRestore();
    }
  });
});

describe("tip card", () => {
  it("renders a title, a status chip, bars and rows, never one stacked sentence", () => {
    render(
      <UsageTipCard
        model={{
          title: "7d",
          chip: { label: "Faster than time", tone: "warn" },
          rows: [
            { label: "Used", value: "72%", bar: 72, tone: "warn" },
            { label: "Elapsed", value: "40%", bar: 40, tone: "ok" },
            { label: "Resets", value: "Fri Nov 7, 16:07" },
          ],
          dividerBefore: 2,
        }}
      />,
    );
    const card = screen.getByTestId("usage-tip-card");
    expect(within(card).getByText("7d")).toBeTruthy();
    expect(within(card).getByText("Faster than time")).toBeTruthy();
    expect(within(card).getByText("72%")).toBeTruthy();
    expect(within(card).getByText("Fri Nov 7, 16:07")).toBeTruthy();
    expect(card.className).toContain("w-[216px]");
  });
});

describe("layout", () => {
  const accounts = usageBoardData().accounts;

  it("renders one implicit band in the server's order before anything is arranged", () => {
    const bands = boardBands({ ...mocks.board.current, bands: [] }, accounts);
    expect(bands).toHaveLength(1);
    expect(bands[0].accounts.map((account) => account.id)).toEqual(
      accounts.map((account) => account.id),
    );
  });

  it("keeps the stored order and appends an account the arrangement never saw", () => {
    const bands = boardBands(
      {
        ...mocks.board.current,
        bands: [{ id: "b1", name: "Paid", accounts: ["litellm"], open: true }],
      },
      accounts,
    );
    expect(bands[0].accounts[0].id).toBe("litellm");
    // Everything else follows in the last band, so a new account never vanishes.
    expect(bands[0].accounts).toHaveLength(accounts.length);
  });

  it("drops a hidden account from every band", () => {
    const bands = boardBands({ ...mocks.board.current, hidden: ["grok"] }, accounts);
    expect(bands[0].accounts.map((account) => account.id)).not.toContain("grok");
  });

  it("groups a silent account under Disabled and restores its saved placement after a read", () => {
    const active = accounts[0];
    const board = {
      ...mocks.board.current,
      bands: [{ id: "b1", name: "Paid", accounts: [active.id], open: true }],
    };
    const disabled = { ...active, state: "disabled", freshness: "old" as const };
    const pausedBands = boardBands(board, [disabled, ...accounts.slice(1)]);
    expect(pausedBands[0].accounts.map(({ id }) => id)).not.toContain(active.id);
    expect(pausedBands.at(-1)).toMatchObject({ name: "Disabled / Archived", accounts: [disabled] });
    expect(boardBands(board, accounts)[0].accounts[0].id).toBe(active.id);
  });

  it("opens a disabled account for inspection from the collapsed group", () => {
    const data = usageBoardData();
    const disabled = { ...data.accounts[0], state: "disabled", freshness: "old" };
    mocks.overview.current = { ...LOADED, data: { ...data, accounts: [disabled] } };
    renderRoute();
    const toggle = screen.getByRole("button", { name: /^Disabled/ });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.querySelector('[data-account="codex"]')).toBeNull();
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(document.querySelector('[data-account="codex"]')).toBeTruthy();
  });

  it("swaps a tile with its neighbour, and hands it on at the edge", () => {
    const seeded = seedBands({ ...mocks.board.current, bands: [] }, accounts);
    expect(seeded[0].accounts[0]).toBe(accounts[0].id);
    const swapped = moveTile(seeded, accounts, mocks.board.current, accounts[0].id, 1);
    expect(swapped[0].accounts[1]).toBe(accounts[0].id);
    // A second band receives a tile pushed past the end of the first.
    const twoBands = [
      { id: "a", name: "A", accounts: [accounts[0].id], open: true },
      { id: "b", name: "B", accounts: [accounts[1].id], open: true },
    ];
    const moved = moveTile(
      twoBands,
      accounts,
      { ...mocks.board.current, bands: twoBands },
      accounts[0].id,
      1,
    );
    expect(moved[1].accounts[0]).toBe(accounts[0].id);
  });

  it("auto-groups accounts by band when saved bands are empty and folds archive bands closed", () => {
    const bandAccounts = usageBoardData().accounts;
    const banded = [
      { ...bandAccounts[0], id: "acct-alpha", display_name: "Alpha", band: "Primary Group" },
      { ...bandAccounts[1], id: "acct-beta", display_name: "Beta", band: "Primary Group" },
      { ...bandAccounts[0], id: "acct-old", display_name: "Old Card", band: "Stopped / Archived" },
    ];
    const bands = boardBands({ ...mocks.board.current, bands: [] }, banded);
    expect(bands.map((band) => [band.name, band.open, band.accounts.length])).toEqual([
      ["Primary Group", true, 2],
      ["Stopped / Archived", false, 1],
    ]);
    expect(bandPeakPercent(bands[1].accounts)).toBe(
      Math.round(Math.max(...banded[2].windows.map((w) => w.percent_used ?? 0))),
    );
  });

  it("renders stitched monthly-card pools and rotates to the next usable card when one is used up", () => {
    const baseAccount = usageBoardData().accounts[0];
    const activePass = {
      ...baseAccount,
      id: "monthly-pool",
      display_name: "Monthly Pass Pool",
      plan: "Monthly Pass",
      balances: [{ id: "bal", label: "Wallet", remaining: 64.85, unit: "CNY" }],
      group: {
        total: 2,
        usable: 2,
        pick: "card-queued",
        members: [
          {
            id: "card-active",
            kind: "account" as const,
            label: "Monthly Card A",
            status: "available" as const,
            resets_at: 1_900_000_000,
            windows: [
              {
                id: "card",
                kind: "rolling",
                label: "Card",
                group: null,
                percent_used: 34.37,
                remaining_pct: 65.63,
                window_minutes: 10080,
                resets_at: 1_900_000_000,
                time_left_s: 3600,
                pace_pct: 50,
                state: "ok",
                ahead_pts: null,
                used_value: 399.57,
                limit_value: 1162.5,
                unit: "USD",
                past_reset: false,
              },
            ],
          },
          {
            id: "card-queued",
            kind: "account" as const,
            label: "Monthly Card B",
            status: "available" as const,
            is_pick: true,
            resets_at: 1_900_200_000,
            windows: [
              {
                id: "card",
                kind: "rolling",
                label: "Card",
                group: null,
                percent_used: 0,
                remaining_pct: 100,
                window_minutes: 10080,
                resets_at: 1_900_200_000,
                time_left_s: 7200,
                pace_pct: 100,
                state: "ok",
                ahead_pts: null,
                used_value: 0,
                limit_value: 1162.5,
                unit: "USD",
                past_reset: false,
              },
            ],
          },
        ],
      },
    };
    const activeSummary = stitchedCardPoolSummary(activePass)!;
    expect(activeSummary.leadCard.id).toBe("card-active");
    expect(formatRingIntegerPercent(activeSummary.leadCard.usedPct)).toBe("34");
    expect(activeSummary.totalRemaining).toBeCloseTo(1925.43, 2);

    mocks.overview.current = { ...LOADED, data: { ...usageBoardData(), accounts: [activePass] } };
    renderRoute();
    expect(screen.getByText("Monthly Pass +1")).toBeTruthy();
    const cardsBox = screen.getByTestId("usage-stitched-cards");
    expect(cardsBox).toHaveTextContent("● Monthly Card A");
    expect(cardsBox).toHaveTextContent("$762.93");
    expect(cardsBox).toHaveTextContent("Monthly Card B");
    expect(cardsBox).toHaveTextContent("$1,162.50");
    expect(cardsBox).toHaveTextContent("Total $1,925.43 / $2,325.00");

    // Exhaust card A and verify rotation to card B with card A clamped at $0.00.
    const rotatedPool = {
      ...activePass,
      group: {
        ...activePass.group,
        usable: 1,
        members: [
          {
            ...activePass.group.members[0],
            status: "exhausted" as const,
            windows: [
              {
                ...activePass.group.members[0].windows[0],
                percent_used: 100,
                remaining_pct: 0,
                state: "exhausted",
                used_value: 1162.5,
              },
            ],
          },
          activePass.group.members[1],
        ],
      },
    };
    const rotatedSummary = stitchedCardPoolSummary(rotatedPool)!;
    expect(rotatedSummary.leadCard.id).toBe("card-queued");
    expect(rotatedSummary.cards[0].remaining).toBe(0);
    expect(rotatedSummary.totalRemaining).toBeCloseTo(1162.5, 2);
  });

  it("switches view density, exposes unpriced warning, inline group creation, and archive", async () => {
    const data = usageBoardData();
    const archivedAccount = { ...data.accounts[0], id: "custom-acct", kind: "account" as const };
    mocks.overview.current = { ...LOADED, data: { ...data, accounts: [archivedAccount] } };
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("activity/spend")) {
        return Response.json({
          d30: { currency: "USD", state: "exact", formatted: { low: "10.00", high: "10.00" } },
          today: { currency: "USD", state: "exact", formatted: { low: "1.00", high: "1.00" } },
          h24: { currency: "USD", state: "exact", formatted: { low: "2.00", high: "2.00" } },
          d7: { currency: "USD", state: "exact", formatted: { low: "5.00", high: "5.00" } },
          board: {
            account_classes: { "custom-acct": null },
            account_money: {
              "custom-acct": {
                cost_class: null,
                show_money: true,
                show_payback: false,
                estimated: false,
                spend: { currency: "USD", state: "unknown", low: null, high: null },
                api_value: { currency: "USD", state: "unknown", low: null, high: null },
                paid: { currency: "USD", state: "unknown", low: null, high: null },
                payback: { currency: "USD", state: "unknown", low: null, high: null },
              },
            },
            period_accounts: [],
          },
        });
      }
      if (url.endsWith("/archive?reason=account_settings_archive")) {
        return new Response(null, { status: 204 });
      }
      return Response.json({});
    });
    try {
      mocks.board.current = { ...mocks.board.current, density: "mini" };
      renderRoute();
      expect(await screen.findByTestId("usage-unpriced-warning")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Add group" })).toBeTruthy();
      expect(document.querySelector(".usage-mini")).toBeTruthy();
      expect(screen.queryByText(/Set pricing/)).toBeNull();

      cleanup();
      renderRoute("/usage/board/custom-acct/settings");
      fireEvent.click(await screen.findByRole("button", { name: "Archive" }));
      await waitFor(() =>
        expect(fetch).toHaveBeenCalledWith(
          expect.stringContaining("/v1/me/usage/accounts/custom-acct/archive"),
          expect.objectContaining({ method: "POST" }),
        ),
      );
    } finally {
      fetch.mockRestore();
    }
  });

  it("keeps the session usage sidebar toggle off by default in settings", () => {
    mocks.info.current = {
      ...SERVER_INFO,
      features: { usage_page: true },
    } as unknown as ServerInfo;
    render(
      <MemoryRouter>
        <UsageBoardSettings />
      </MemoryRouter>,
    );
    const sessionToggle = screen.getByRole("switch", {
      name: "Show session usage page (/usage)",
    });
    expect(sessionToggle.getAttribute("aria-checked")).toBe("false");
  });

  it("renders sparse accounts without throwing when optional host windows or timestamps are omitted", async () => {
    const base = usageBoardData().accounts[0];
    const sparse = {
      id: "sparse-pool",
      kind: "account",
      display_name: "Sparse Pool",
      plan: null,
      band: null,
      product: null,
      details_url: null,
      state: "ok",
      reason: null,
      deciding_window: null,
      pace_pct: null,
      freshness: "fresh",
      mark: null,
      windows: [],
      hosts: [{ host_id: "h-mac", name: "Host Mac", read_at: 1_700_000_000 }],
      models: [],
      balances: [{ id: "bal-1", label: "Credits", group: "Credits", remaining: 12.5, unit: "USD" }],
      balance_freshness: "fresh",
      balance_read_at: 1_700_000_000,
      source_type: "quota_push",
      member_of: [],
    } as unknown as typeof base;
    mocks.overview.current = {
      ...LOADED,
      data: { ...usageBoardData(), accounts: [sparse] },
    };
    renderRoute("/usage/board/sparse-pool");
    expect(await screen.findByRole("heading", { level: 2, name: "Sparse Pool" })).toBeTruthy();
    expect(screen.getByText("No window")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Set pricing" })).toBeTruthy();
  });

  it("keeps crit severity over warning attention in mini view, renders non-button empty attention, and handles omitted age_s", () => {
    const sampleData = usageBoardData();
    const critWithWarn = {
      ...sampleData.accounts[0],
      id: "mini-crit",
      display_name: "Mini Crit",
      state: "low",
      freshness: "fresh" as const,
      windows: [{ ...sampleData.accounts[0].windows[0], state: "low" }],
    };
    mocks.board.current = { ...mocks.board.current, density: "mini" };
    mocks.overview.current = {
      ...LOADED,
      data: {
        ...sampleData,
        accounts: [critWithWarn],
        attention: [
          {
            account_id: "mini-crit",
            severity: "warning",
            reasons: ["over_70"],
            window_id: critWithWarn.windows[0].id,
            used_pct: 75,
            reset_at: null,
          },
        ],
      },
    };
    renderRoute();
    expect(document.querySelector(".usage-mini")?.getAttribute("data-tone")).toBe("crit");

    cleanup();
    const staleOmittedAge = {
      ...sampleData.accounts[0],
      id: "stale-omitted-age",
      display_name: "Stale Omitted Age",
      freshness: "old" as const,
    };
    Reflect.deleteProperty(staleOmittedAge as unknown as Record<string, unknown>, "age_s");
    mocks.board.current = { ...mocks.board.current, density: "std" };
    mocks.overview.current = {
      ...LOADED,
      data: { ...sampleData, accounts: [staleOmittedAge], attention: [] },
    };
    renderRoute();
    expect(screen.getByRole("button", { name: "Not read" })).toBeTruthy();
    expect(
      windowTip(staleOmittedAge, staleOmittedAge.windows[0], null, {
        pinned: false,
        stale: true,
        auto: true,
      }).rows.some((tipRow) => tipRow.label === "Last read"),
    ).toBe(false);
    const trigger = screen.getByTestId("usage-attention-trigger");
    expect(trigger.tagName).toBe("DIV");
    expect(trigger).toHaveAttribute("data-has-attention", "false");
    expect(screen.queryByRole("button", { name: /Needs attention/i })).toBeNull();
  });

  it("excludes unread stitched members from usable count, clamps exhausted remaining with null used_value, and labels all-exhausted cards Used up", async () => {
    const template = usageBoardData().accounts[0];
    const windowTemplate = {
      id: "card",
      kind: "rolling",
      label: "Card",
      group: null,
      percent_used: 100,
      remaining_pct: 0,
      window_minutes: 10080,
      resets_at: 1_900_000_000,
      time_left_s: 3600,
      pace_pct: 100,
      state: "exhausted",
      ahead_pts: null,
      used_value: null,
      limit_value: 1162.5,
      unit: "USD",
      past_reset: false,
    };
    const mixedUnreadPool = {
      ...template,
      id: "mixed-unread-pool",
      display_name: "Mixed Unread Pool",
      windows: [windowTemplate],
      group: {
        total: 2,
        usable: 0,
        pick: null,
        members: [
          {
            id: "card-exhausted-null",
            kind: "account" as const,
            label: "Exhausted Card",
            status: "exhausted" as const,
            windows: [windowTemplate],
          },
          {
            id: "card-unread",
            kind: "account" as const,
            label: "Unread Card",
            status: "unread" as const,
            windows: [{ ...windowTemplate, percent_used: 0, remaining_pct: 100, state: "ok" }],
          },
        ],
      },
    };
    const mixedSummary = stitchedCardPoolSummary(mixedUnreadPool)!;
    expect(mixedSummary.usableCount).toBe(0);
    expect(mixedSummary.cards[0].remaining).toBe(0);
    expect(mixedSummary.cards[0].used).toBe(1162.5);
    expect(mixedSummary.totalRemaining).toBeCloseTo(1162.5, 2);

    const allExhaustedPool = {
      ...mixedUnreadPool,
      id: "exhausted-pool",
      display_name: "Exhausted Pool",
      group: {
        total: 1,
        usable: 0,
        pick: null,
        members: [mixedUnreadPool.group.members[0]],
      },
    };
    mocks.overview.current = {
      ...LOADED,
      data: { ...usageBoardData(), accounts: [allExhaustedPool] },
    };
    renderRoute("/usage/board/exhausted-pool");
    const breakdown = await screen.findByTestId("stitched-card-breakdown");
    expect(within(breakdown).getByText("Used up")).toBeTruthy();
    expect(within(breakdown).queryByText("Active")).toBeNull();
  });

  it("merges multi-pool accounts by distinct account_group while keeping same-group sub-cards separate and unmerging in arrange mode", async () => {
    const sampleBoard = usageBoardData();
    const baseLeaf = sampleBoard.accounts[0];
    const groupA = {
      ...baseLeaf,
      id: "model-pool-a",
      kind: "account" as const,
      display_name: "Route Pool A",
      source: "router",
      windows: [],
      group: {
        total: 1,
        usable: 1,
        pick: "acct-alpha-a",
        members: [
          {
            id: "acct-alpha-a",
            kind: "account" as const,
            label: "Provider Alpha (20x)",
            status: "available" as const,
            windows: [],
          },
        ],
      },
    };
    const groupB = {
      ...baseLeaf,
      id: "model-pool-b",
      kind: "account" as const,
      display_name: "Route Pool B",
      source: "router",
      windows: [],
      group: {
        total: 1,
        usable: 1,
        pick: "acct-alpha-b",
        members: [
          {
            id: "acct-alpha-b",
            kind: "account" as const,
            label: "Provider Alpha (20x)",
            status: "available" as const,
            windows: [],
          },
        ],
      },
    };
    const poolA = {
      ...baseLeaf,
      id: "acct-alpha-a",
      kind: "account" as const,
      display_name: "Provider Alpha · Model A",
      plan: null,
      group: null,
      source: "provider-alpha",
      member_of: ["model-pool-a"],
      state: "ok",
      deciding_window: "d7",
      windows: [
        {
          ...baseLeaf.windows[0],
          id: "h5",
          label: "5h",
          percent_used: 15,
          remaining_pct: 85,
          state: "ok",
        },
        {
          ...baseLeaf.windows[0],
          id: "d7",
          label: "7d",
          percent_used: 30,
          remaining_pct: 70,
          state: "ok",
        },
      ],
    };
    const poolB = {
      ...baseLeaf,
      id: "acct-alpha-b",
      kind: "account" as const,
      display_name: "Provider Alpha · Model B",
      plan: null,
      group: null,
      source: "provider-alpha",
      member_of: ["model-pool-b"],
      state: "exhausted",
      deciding_window: "d7",
      windows: [
        {
          ...baseLeaf.windows[0],
          id: "h5",
          label: "5h",
          percent_used: 95,
          remaining_pct: 5,
          state: "low",
        },
        {
          ...baseLeaf.windows[0],
          id: "d7",
          label: "7d",
          percent_used: 100,
          remaining_pct: 0,
          state: "exhausted",
        },
      ],
    };
    const sameGroupOne = {
      ...baseLeaf,
      id: "card-one",
      kind: "account" as const,
      display_name: "Cycle Card 1",
      group: null,
      source: "card-provider",
      member_of: ["card-pool"],
    };
    const sameGroupTwo = {
      ...baseLeaf,
      id: "card-two",
      kind: "account" as const,
      display_name: "Cycle Card 2",
      group: null,
      source: "card-provider",
      member_of: ["card-pool"],
    };

    mocks.board.current = {
      ...mocks.board.current,
      hidden: ["model-pool-a", "model-pool-b"],
      bands: [
        {
          id: "band-multi",
          name: "Multi Pools",
          accounts: ["acct-alpha-a", "acct-alpha-b"],
          open: true,
        },
        {
          id: "band-same-group",
          name: "Same Group",
          accounts: ["card-one", "card-two"],
          open: true,
        },
      ],
    };
    mocks.overview.current = {
      ...LOADED,
      data: {
        ...sampleBoard,
        accounts: [groupA, groupB, poolA, poolB, sameGroupOne, sameGroupTwo],
      },
    };

    renderRoute();
    const overviewEl = screen.getByTestId("usage-overview");
    const allTiles = within(overviewEl).getAllByTestId("usage-tile");
    expect(allTiles).toHaveLength(3);

    const mergedTile = overviewEl.querySelector<HTMLElement>(
      '[data-merged-accounts="acct-alpha-a,acct-alpha-b"]',
    );
    expect(mergedTile).toBeTruthy();
    expect(mergedTile).toHaveAttribute("data-span", "2");
    expect(within(mergedTile!).getByRole("button", { name: "Provider Alpha (20x)" })).toBeTruthy();

    const boxes = mergedTile!.querySelectorAll<HTMLElement>(".usage-box");
    expect(boxes).toHaveLength(2);
    expect(boxes[0]).toHaveAttribute("data-tone", "ok");
    expect(boxes[1]).toHaveAttribute("data-tone", "crit");
    expect(within(boxes[0]).getByText("Model A")).toBeTruthy();
    expect(within(boxes[1]).getByText("Model B")).toBeTruthy();

    const multiBandTitle = within(overviewEl).getByRole("button", { name: /Multi Pools/i });
    expect(within(multiBandTitle).getByText("1")).toBeTruthy();
    const sameGroupTitle = within(overviewEl).getByRole("button", { name: /Same Group/i });
    expect(within(sameGroupTitle).getByText("2")).toBeTruthy();

    // Arrange mode restores 1:1 underlying tiles so ordering edits target exact IDs.
    fireEvent.click(within(overviewEl).getByRole("button", { name: "Arrange pools" }));
    expect(within(overviewEl).getAllByTestId("usage-tile")).toHaveLength(4);
    expect(overviewEl.querySelector("[data-merged-accounts]")).toBeNull();
    fireEvent.click(within(overviewEl).getByRole("button", { name: "Done arranging" }));
    expect(within(overviewEl).getAllByTestId("usage-tile")).toHaveLength(3);

    // Clicking second pool box opens poolB in the drawer and renders the sibling switcher.
    const liveBoxes = overviewEl.querySelectorAll<HTMLElement>(
      '[data-merged-accounts="acct-alpha-a,acct-alpha-b"] .usage-box',
    );
    fireEvent.click(liveBoxes[1]);
    await waitFor(() => {
      expect(screen.getByTestId("board-location").textContent).toContain("pool=acct-alpha-b");
    });
    const switcher = await screen.findByTestId("merged-pool-switcher");
    expect(within(switcher).getByRole("link", { name: "Model A" })).not.toHaveAttribute(
      "aria-current",
    );
    expect(within(switcher).getByRole("link", { name: "Model B" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    // Mini mode merges into one row showing the worst (exhausted crit) pool.
    cleanup();
    mocks.board.current = { ...mocks.board.current, density: "mini" };
    renderRoute("/usage/board");
    const miniTiles = within(screen.getByTestId("usage-overview")).getAllByTestId("usage-tile");
    expect(miniTiles).toHaveLength(3);
    const mergedMini = screen
      .getByTestId("usage-overview")
      .querySelector<HTMLElement>('[data-merged-accounts="acct-alpha-a,acct-alpha-b"]');
    expect(mergedMini).toBeTruthy();
    expect(mergedMini).toHaveAttribute("data-tone", "crit");
    expect(within(mergedMini!).getByText("Provider Alpha (20x)")).toBeTruthy();
  });

  it("splits quiet accounts out of main on cold cache when bundled period_accounts is served", async () => {
    const data = usageBoardData();
    const active = data.accounts[0];
    const quiet = {
      ...data.accounts[1],
      id: "quiet-pool",
      display_name: "Quiet Pool",
      kind: "account" as const,
      state: "ok" as const,
      windows: [],
      balances: [],
      hosts: [],
      product: null,
      read_at: null,
      balance_read_at: null,
      last_activity_at: null,
    };
    mocks.board.current = {
      ...mocks.board.current,
      density: "std",
      bands: [],
      windows: {},
      hidden: [],
    };
    mocks.overview.current = {
      ...LOADED,
      data: {
        ...data,
        generated_at: 1_700_000_000,
        accounts: [active, quiet],
      },
    };
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.includes("/usage/activity/spend")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              today: { total: { state: "exact", formatted: { low: "0.00", high: "0.00" } } },
              h24: { total: { state: "exact", formatted: { low: "0.00", high: "0.00" } } },
              d7: { total: { state: "exact", formatted: { low: "1.00", high: "1.00" } } },
              d30: { total: { state: "exact", formatted: { low: "1.00", high: "1.00" } } },
              board: {
                account_classes: { [active.id]: "subscription", [quiet.id]: "metered" },
                account_money: {},
                period_accounts: [
                  {
                    account: active.id,
                    span: {
                      requested_from: 1_699_913_600,
                      counted_from: 1_699_913_600,
                      until: 1_700_000_000,
                      approx: false,
                    },
                    mark: null,
                    totals: {
                      cost_usd: 1,
                      counted_cost_usd: 1,
                      tokens: 1000,
                      unpriced: 0,
                      per_million: 1000,
                      covered_cost_usd: 1,
                      covered_tokens: 1000,
                      cost_coverage_pct: 100,
                      tokens_complete: true,
                      requests: 2,
                      failed: 0,
                      failure_pct: 0,
                      reasons: {},
                    },
                    series: [],
                    previous: null,
                  },
                ],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(new Response(JSON.stringify({ accounts: [] }), { status: 200 }));
    });
    try {
      renderRoute("/usage/board");
      await waitFor(() => {
        const mainTiles = within(screen.getByTestId("usage-overview")).getAllByTestId("usage-tile");
        expect(mainTiles.map((el) => el.getAttribute("data-account"))).toEqual([active.id]);
      });
      expect(screen.getByText(/Other sources · 1/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Quiet Pool" })).toBeInTheDocument();
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
