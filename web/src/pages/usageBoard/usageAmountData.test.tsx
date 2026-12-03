import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { patchUsageBoardPreferences } from "@/lib/usageContextPreferences";
import { UsageBoardRoute } from "./UsageBoardRoute";
import { usageBoardData } from "./usageBoardFixtures";
import {
  sampleTotals,
  usageActivityFixture,
  usageAnalysisV2Fixture,
  usageIssuesFixture,
} from "./usageActivityFixtures";
import { UsageCostCard, UsageErrorMark } from "./UsageAmounts";
import { accountTone } from "./usageBoardSelect";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
const INFO = { usage_board_enabled: true } as ServerInfo;
vi.mock("@/lib/identity", () => ({ authenticatedFetch: fetchMock }));

beforeEach(() => {
  localStorage.clear();
  fetchMock.mockReset();
  patchUsageBoardPreferences({ enabled: true });
  fetchMock.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://app.example.test");
    const activity = usageActivityFixture(url.searchParams);
    const overview = usageBoardData();
    overview.accounts.find((item) => item.id === "litellm")!.mark = {
      level: "serious",
      requests: 60,
      failed: 15,
      rate: 25,
    };
    return new Response(
      JSON.stringify(
        url.pathname.endsWith("/analysis") && url.searchParams.has("group")
          ? usageAnalysisV2Fixture(url.searchParams)
          : url.pathname.endsWith("/analysis")
            ? {
                generated_at: activity.generated_at,
                span: activity.accounts[0].span,
                pool_catalog: [],
                rows: activity.accounts.flatMap((item) =>
                  item.series.map((point) => ({
                    account_id: item.account,
                    parent_account_id: item.account,
                    model: item.models?.[0]?.model ?? "",
                    hour: point.at,
                    tokens: point.tokens,
                    requests: point.requests,
                    failed: point.failed,
                    contributes_usage: true,
                    contributes_money: true,
                    coverage: "complete",
                    reason: null,
                    attributed: false,
                    pool_id: null,
                  })),
                ),
                partial: false,
                truncated: false,
              }
            : url.pathname.endsWith("/events")
              ? { events: [], next_before: null }
              : url.pathname.endsWith("/sources")
                ? { sources: [] }
                : url.pathname.endsWith("/activity")
                  ? activity
                  : url.pathname.endsWith("/issues")
                    ? usageIssuesFixture(activity)
                    : url.pathname.endsWith("/models")
                      ? {
                          account: "litellm",
                          display_name: "LiteLLM",
                          range: "d7",
                          span: null,
                          models: [
                            {
                              id: "model-a",
                              sources: [],
                              pricing: null,
                              usage: sampleTotals(1, 1000),
                            },
                          ],
                        }
                      : overview,
      ),
    );
  });
});
afterEach(cleanup);

function mount(path = "/usage/board/analysis") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesContext.Provider value={INFO}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/usage/board" element={<UsageBoardRoute />} />
            <Route path="/usage/board/cost" element={<UsageBoardRoute view="cost" />} />
            <Route path="/usage/board/analysis" element={<UsageBoardRoute view="cost" />} />
            <Route path="/usage/board/issues" element={<UsageBoardRoute view="issues" />} />
            <Route
              path="/usage/board/:accountId/issues"
              element={<UsageBoardRoute view="issues" />}
            />
            <Route
              path="/usage/board/:accountId/models"
              element={<UsageBoardRoute view="models" />}
            />
            <Route path="/usage/board/:accountId" element={<UsageBoardRoute view="account" />} />
          </Routes>
        </MemoryRouter>
      </CapabilitiesContext.Provider>
    </QueryClientProvider>,
  );
}

describe("money projections", () => {
  it("renders server fee, metered efficiency, and failure percentages", () => {
    patchUsageBoardPreferences({ range: { key: "d30" } });
    const item = usageActivityFixture().accounts[2];
    const measured = {
      ...item,
      fee_per_million: 17,
      totals: {
        ...sampleTotals(20, 2_000_000, { requests: 10, failed: 2 }),
        failure_pct: 24.2,
        metered: { ...sampleTotals(10, 2_000_000), per_million: 8 },
      },
    };
    render(
      <MemoryRouter>
        <UsageCostCard accounts={[measured]} account={usageBoardData().accounts[2]} />
      </MemoryRouter>,
    );
    expect(screen.getByRole("button", { name: /Per 1M tokens/ })).toHaveTextContent("$8.00");
    expect(screen.getByText(/24\.2%/)).toBeVisible();
    expect(screen.getByText(/\$17\.00/)).toBeVisible();
  });

  it.each([
    ["account", "money"],
    ["account", "tokens"],
    ["overview", "money"],
    ["overview", "tokens"],
  ] as const)("uses metered Per 1M on the %s card in %s mode", (surface, unit) => {
    patchUsageBoardPreferences({ unit });
    const item = usageActivityFixture().accounts[2];
    const mixed = {
      ...item,
      totals: { ...sampleTotals(92, 10000), metered: sampleTotals(2, 1000) },
      previous: {
        ...item.previous!,
        totals: { ...sampleTotals(46, 10000), metered: sampleTotals(1, 1000) },
      },
    };
    render(
      <MemoryRouter>
        <UsageCostCard
          accounts={[mixed]}
          account={surface === "account" ? usageBoardData().accounts[2] : undefined}
        />
      </MemoryRouter>,
    );
    const efficiency = screen.getByRole("button", { name: /Per 1M tokens/ });
    expect(efficiency.textContent).toContain("$2,000");
    expect(efficiency.querySelector('[aria-label="Higher than previous"]')).toBeTruthy();
    fireEvent.click(efficiency);
    const tip = screen.getByTestId("usage-tip-card");
    expect(tip.textContent).toContain("$1,000");
  });
});

it.each(["/usage/board/issues", "/usage/board/litellm/issues"])(
  "does not call an unsuccessful Issues read empty at %s",
  async (path) => {
    fetchMock.mockImplementation(async (url: string) =>
      url.includes("/issues")
        ? new Response(JSON.stringify({ detail: "Issue store unavailable" }), { status: 503 })
        : new Response(JSON.stringify(usageBoardData())),
    );
    mount(path);
    await screen.findByText("Issue store unavailable");
    expect(screen.queryByText("No reported failures in this range.")).toBeNull();
    expect(screen.queryByText("No unpriced usage in this range.")).toBeNull();
    expect(screen.queryByText("No source issues in this range.")).toBeNull();
  },
);

it("shows empty Issues only after a successful empty read", async () => {
  fetchMock.mockImplementation(
    async (url: string) =>
      new Response(
        JSON.stringify(
          url.includes("/issues")
            ? { failures: [], unpriced_models: [], source_reports: [] }
            : usageBoardData(),
        ),
      ),
  );
  mount("/usage/board/issues");
  expect(screen.queryByText("No reported failures in this range.")).toBeNull();
  await screen.findByText("No reported failures in this range.");
  expect(screen.getByText("No unpriced usage in this range.")).toBeTruthy();
  expect(screen.getByText("No source issues in this range.")).toBeTruthy();
});

it("includes pools hidden from the grid in Analysis and applies only the Analysis selection", async () => {
  patchUsageBoardPreferences({ hidden: ["litellm", "pi"] });
  mount();
  const list = await screen.findByRole("table", { name: "Each item" });
  expect(within(list).getByText("LiteLLM")).toBeTruthy();
  expect(
    fetchMock.mock.calls
      .filter(([path]) => path.includes("/analysis?"))
      .map(([path]) => new URL(path, "https://app.example.test").searchParams.getAll("account")),
  ).toEqual([[]]);
  cleanup();
  mount("/usage/board/analysis?account=litellm");
  await screen.findByRole("table", { name: "Each item" });
  expect(
    fetchMock.mock.calls.some(([path]) => {
      const url = new URL(path, "https://app.example.test");
      return url.pathname.endsWith("/analysis") && url.searchParams.get("account") === "litellm";
    }),
  ).toBe(true);
});

it("opens Analysis from Pools and reaches ranged Issues", async () => {
  patchUsageBoardPreferences({ hidden: ["litellm"] });
  mount("/usage/board");
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "Usage pages" })).getByRole("link", {
      name: "Analysis",
    }),
  );
  await screen.findByRole("heading", { name: "Usage", level: 1 });
  await screen.findByRole("table", { name: "Each item" });
  fireEvent.click(screen.getByText("Analysis tools"));
  fireEvent.click(screen.getByRole("link", { name: "Issues" }));
  await screen.findByRole("heading", { name: "Issues", level: 1 });
  expect((await screen.findByRole("region", { name: "Failures" })).textContent).toContain(
    "timeout",
  );
  expect(screen.getByRole("region", { name: "Unpriced models" }).textContent).toContain("model-b");
  fireEvent.click(screen.getByRole("button", { name: "Usage range" }));
  fireEvent.click(screen.getByRole("button", { name: /^24 hours/ }));
  await waitFor(() =>
    expect(fetchMock.mock.calls.some(([path]) => path.includes("/issues?range=h24"))).toBe(true),
  );
});

it("opens an error card without navigating and suppresses a stale reading's triangle", async () => {
  const account = usageBoardData().accounts[2];
  const mark = { level: "down", requests: 100, failed: 60, rate: 60 };
  const result = render(<UsageErrorMark account={{ ...account, mark }} />);
  fireEvent.click(screen.getByRole("button", { name: /errors in the last 24 hours/ }));
  expect(await screen.findByText("60.0%")).toBeTruthy();
  expect(
    screen.getByRole("button").querySelector("svg")?.classList.contains("fill-destructive"),
  ).toBe(true);
  result.rerender(<UsageErrorMark account={{ ...account, mark, freshness: "old" }} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("keeps missing usage, request counts and Previous absent instead of inventing zeroes", () => {
  const noUsage = usageActivityFixture().accounts.find((item) => item.account === "grok")!;
  render(
    <MemoryRouter>
      <UsageCostCard accounts={[noUsage]} account={usageBoardData().accounts[3]} />
    </MemoryRouter>,
  );
  expect(screen.queryByText(/^Previous/)).toBeNull();
  expect(screen.queryByText(/requests/)).toBeNull();
  expect(screen.queryByText(/Per 1M/)).toBeNull();
  expect(screen.getByRole("button", { name: "—" })).toBeTruthy();
});

it("keeps /usage/board reachable and fetching even when the sidebar switch is off", async () => {
  fetchMock.mockImplementation(async (path: string) =>
    path.includes("/analysis")
      ? new Response(JSON.stringify({ detail: "Hours unavailable" }), { status: 503 })
      : new Response(JSON.stringify(usageBoardData())),
  );
  mount();
  expect(await screen.findByRole("alert")).toHaveTextContent("Hours unavailable");
  cleanup();
  fetchMock.mockClear();
  patchUsageBoardPreferences({ enabled: false });
  mount();
  expect(await screen.findByRole("heading", { name: "Usage", level: 1 })).toBeTruthy();
  expect(fetchMock).toHaveBeenCalled();
  cleanup();
  fetchMock.mockClear();
  mount("/usage/board");
  expect(await screen.findByRole("heading", { name: "Usage", level: 1 })).toBeTruthy();
  expect(fetchMock).toHaveBeenCalled();
});

it("loads Issues, account activity and account models while the board switch is off", async () => {
  patchUsageBoardPreferences({ enabled: false });
  mount("/usage/board/issues");
  await screen.findByRole("heading", { name: "Issues", level: 1 });
  expect((await screen.findByRole("region", { name: "Failures" })).textContent).toContain(
    "timeout",
  );
  cleanup();
  mount("/usage/board/litellm/issues");
  const drawer = await screen.findByRole("dialog", { name: "LiteLLM" });
  expect((await within(drawer).findByRole("region", { name: "Failures" })).textContent).toContain(
    "timeout",
  );
  cleanup();
  mount("/usage/board?account=litellm&view=details");
  await screen.findByRole("heading", { name: "LiteLLM", level: 2 });
  await waitFor(() =>
    expect(fetchMock.mock.calls.some(([path]) => String(path).includes("/activity"))).toBe(true),
  );
  cleanup();
  mount("/usage/board/litellm/models");
  await screen.findByText("model-a");
});

it("shows the drawer host's supplied token count and share", async () => {
  const respond = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation(async (path: string) => {
    const url = new URL(path, "https://app.example.test");
    if (!url.pathname.endsWith("/activity")) return respond(path);
    const activity = usageActivityFixture(url.searchParams);
    const account = activity.accounts.find((item) => item.account === "codex");
    if (account) {
      account.hosts = [{ host_id: "h1", ...sampleTotals(0, 1234), share_pct: 17 }];
    }
    return Response.json(activity);
  });
  mount("/usage/board?account=codex&view=details&reportHost=h1");
  const host = (await screen.findByText("1.23K Token", { exact: true })).closest("li")!;
  expect(within(host).getByText("17%", { exact: true })).toBeVisible();
  expect(within(host).getByText("workstation")).toBeVisible();
});

it("does not compare a subset of account Previous against the selected total", async () => {
  const { UsageAnalysisChart } = await import("./UsageCostChart");
  const account = usageActivityFixture().accounts[0];
  render(
    <UsageAnalysisChart
      series={[{ at: account.span.counted_from, tokens: 200, previous: null, payment: null }]}
      span={account.span}
      previousUnavailable
    />,
  );
  expect(screen.getByText("Previous selected hourly series not available yet")).toBeTruthy();
});

it("shows a provider refusal despite a positive balance and preserves its provenance", async () => {
  const account = {
    ...usageBoardData().accounts[2],
    state: "stopped",
    source_type: "relay",
    reason: "billing_disabled",
    source: "sample-feeder",
    source_at: 2_000_000,
    mark: {
      provider_refusal: {
        source: "sample-session:sample-turn",
        observed_at: 2_000_000,
        resets_at: null,
      },
    },
    balances: [{ id: "credit", remaining: 10, unit: "USD" }],
    windows: [],
  };
  expect(accountTone(account, false)).toBe("crit");
  render(<UsageErrorMark account={account} />);
  expect(screen.getByText("Stopped")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /provider stopped requests/ }));
  expect(await screen.findByText("Billing is disabled")).toBeTruthy();
  expect(screen.getByText("sample-session:sample-turn")).toBeTruthy();
  expect(screen.getByText("Not provided")).toBeTruthy();
});
