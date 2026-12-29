import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import {
  APPROVAL_TIMEOUT_STORAGE_KEY,
  createDefaultApprovalCardPolicy,
  readApprovalTimeoutPreferences,
  writeApprovalTimeoutPreferences,
} from "@/lib/approvalTimeoutPreferences";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";
import { SettingsPage } from "@/pages/SettingsPage";
import { SettingsSearch } from "@/shell/settingsSearch/SettingsSearch";
import { settingsRouteTable, type SettingsRoute } from "@/test/settingsPageRoutes";

import { SETTINGS_HIGHLIGHT_ATTRIBUTE } from "./settingsReveal";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

const PREFERENCE_PATH = "/v1/me/parent-approval-preference";
const SAVE_LABEL = "Save changes";
const REFRESH_LABEL = "Refresh approval preference";
const REVOKE_LABEL = "Revoke all now";
const CONFIRM_LABEL =
  "I understand expanding these classes lets the parent session see redacted facts or decide eligible new child requests in the selected classes.";

const ALL_HIGH_RISK = [
  "destructive_ops",
  "external_actions",
  "secrets_credentials",
  "governance_controls",
] as const;

const BASE_SERVER_INFO: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  accounts_enabled: true,
  login_url: "/login",
  sibling_sessions: true,
  enabled_connections: ["mcp"],
  session_title_instructions: true,
  features: {
    session_peer_messaging: true,
    session_peer_reach: true,
    session_peer_reach_ready: true,
  },
} as ServerInfo;

const BASE_ROUTES: readonly SettingsRoute[] = [
  { url: "/v1/me", body: { user_id: "alice", is_admin: true } },
  {
    url: "/v1/hosts",
    body: {
      hosts: [
        {
          host_id: "host_1",
          name: "laptop",
          owner: "alice",
          status: "online",
          sandbox_provider: null,
          configured_harnesses: { "claude-native": true },
        },
      ],
    },
  },
  { url: "/v1/settings/session-title-instructions", body: { instructions: null, max_chars: 500 } },
  { url: "/v1/calling-defaults/catalogs", body: { rows: [] } },
  { url: "/v1/calling-defaults/catalogs?cached_only=true", body: { rows: [] } },
  { url: "/v1/calling-defaults/model-overrides", body: { rows: [], next_after: null } },
  { url: "/v1/model-connections", body: { connections: [], can_manage: false } },
  {
    url: "/v1/me/permission-reviewer",
    body: {
      enabled: false,
      connection: "",
      row: "",
      model: "",
      fallback_row: "",
      fallback_model: "",
      effort: "default",
      policy: "",
      resolved_model: null,
      resolved_fallback_model: null,
      default_policy: "Default reviewer rules.",
      default_policy_version: "v1",
      prompt_digest: "digest-default",
      status: "not_configured",
      status_label: "Not configured",
      providers: [],
    },
  },
];

interface ParentPref {
  version: number;
  enabled: boolean;
  has_explicit_levels: boolean;
  has_explicit_high_risk_categories: boolean;
  high_risk_categories: (typeof ALL_HIGH_RISK)[number][];
  available_high_risk_categories: (typeof ALL_HIGH_RISK)[number][];
  levels: Record<"C1" | "C2" | "C3" | "C4" | "C5", "hidden" | "advice" | "approve">;
  offer_guidance: string | null;
  decline_guidance: string | null;
  default_offer_guidance: string;
  default_decline_guidance: string;
  guidance_max_chars: number;
  revision: string;
  eligible_classes: ("C1" | "C2" | "C3" | "C4" | "C5")[];
  constraint: "none" | "routing_off" | "restricted" | "unavailable";
}

function makeParentPref(overrides: Partial<ParentPref> = {}): ParentPref {
  return {
    version: 2,
    enabled: false,
    has_explicit_levels: true,
    has_explicit_high_risk_categories: true,
    high_risk_categories: [...ALL_HIGH_RISK],
    available_high_risk_categories: [...ALL_HIGH_RISK],
    levels: {
      C1: "approve",
      C2: "advice",
      C3: "advice",
      C4: "hidden",
      C5: "advice",
    },
    offer_guidance: null,
    decline_guidance: null,
    default_offer_guidance: "Default offer text.",
    default_decline_guidance: "Default decline text.",
    guidance_max_chars: 2000,
    revision: "rev-1",
    eligible_classes: ["C1"],
    constraint: "restricted",
    ...overrides,
  };
}

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location-probe">{`${location.pathname}${location.search}${location.hash}`}</output>
  );
}

function SearchHarness() {
  const [query, setQuery] = useState("");
  return <SettingsSearch query={query} onQueryChange={setQuery} />;
}

function createClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

interface MountedApp {
  client: QueryClient;
  unmount: () => void;
}

let activeClients: QueryClient[] = [];

function mountSettingsApp(initialPath: string): MountedApp {
  const client = createClient();
  activeClients.push(client);
  const view = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={BASE_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[initialPath]}>
            <SidebarDataProvider identityReady={false}>
              <LocationProbe />
              <SearchHarness />
              <SettingsPage />
            </SidebarDataProvider>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return {
    client,
    unmount: () => {
      view.unmount();
      client.clear();
    },
  };
}

async function pickSearchResult(query: string, dataValue: string, expectedText: RegExp) {
  const search = screen.getByRole("combobox", { name: "Search settings" });
  fireEvent.change(search, { target: { value: query } });
  const option = await waitFor(() => {
    const found = screen
      .getAllByRole("option")
      .find((node) => node.getAttribute("data-value") === dataValue);
    if (!found) {
      throw new Error(`Option with data-value="${dataValue}" not found for query "${query}"`);
    }
    return found;
  });
  expect(option).toHaveTextContent(expectedText);
  fireEvent.click(option);
}

describe("approval-timeout search, reveal, save, rejection, and readback regressions", () => {
  beforeEach(() => {
    localStorage.clear();
    ui.language = "en";
    activeClients = [];
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
  });

  afterEach(() => {
    cleanup();
    for (const client of activeClients) client.clear();
    activeClients = [];
    resetUserPreferencesSyncForTests();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.clear();
    ui.language = "en";
  });

  it("reveals Simple controls directly", async () => {
    const routes = settingsRouteTable([
      ...BASE_ROUTES,
      { url: PREFERENCE_PATH, body: makeParentPref() },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    mountSettingsApp("/settings/general");

    await pickSearchResult("Expiry window", "approval-timeout:minutes", /Expiry window/i);
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/approvals#approval-timeout:minutes",
    );
    const expiry = await screen.findByLabelText("Expiry window");
    expect(expiry).toHaveAttribute("data-settings-control", "approval-timeout:minutes");
    await waitFor(() => expect(document.activeElement).toBe(expiry));

    await pickSearchResult("On expiry", "approval-timeout:simpleTimeoutAction", /On expiry/i);
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/approvals#approval-timeout:simpleTimeoutAction",
    );
    const onExpiry = await screen.findByRole("combobox", { name: "On expiry" });
    await waitFor(() => expect(document.activeElement).toBe(onExpiry));
  });

  it("falls back to Simple mode without mutating mode for Advanced-only targets", async () => {
    const routes = settingsRouteTable([
      ...BASE_ROUTES,
      { url: PREFERENCE_PATH, body: makeParentPref() },
    ]);
    vi.stubGlobal("fetch", routes.fetch);
    mountSettingsApp("/settings/general");
    for (const target of [
      {
        query: "Decline continuation guidance",
        value: "approval-timeout:parentDeclineGuidance",
        text: /Decline continuation guidance/i,
        expectedPath: "/settings/approvals#approval-timeout:parentDeclineGuidance",
      },
      {
        query: "C1 · Routine local",
        value: "approval-timeout:parentLevelC1",
        text: /C1 · Routine local/i,
        expectedPath: "/settings/approvals#approval-timeout:parentLevelC1",
      },
      {
        query: "Destructive operations (C2)",
        value: "approval-timeout:parentHighRiskDestructiveOps",
        text: /Destructive operations \(C2\)/i,
        expectedPath: "/settings/approvals#approval-timeout:parentHighRiskDestructiveOps",
      },
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- each search/reveal transition must settle sequentially
      await pickSearchResult(target.query, target.value, target.text);
      expect(screen.getByTestId("location-probe")).toHaveTextContent(target.expectedPath);
      // oxlint-disable-next-line no-await-in-loop -- waits for revealed fallback control in DOM
      const simpleMode = await screen.findByTestId("approval-policy-mode-simple");
      const row = simpleMode.closest('[data-settings-item="approval-timeout"]');
      expect(row).not.toBeNull();
      expect(row!.hasAttribute(SETTINGS_HIGHLIGHT_ATTRIBUTE)).toBe(true);
      // oxlint-disable-next-line no-await-in-loop -- verifies focus settles before next query
      await waitFor(() => expect(document.activeElement).toBe(simpleMode));
      expect(readApprovalTimeoutPreferences().policy.mode).toBe("simple");
      expect(screen.queryByTestId("parent-approval-preference")).toBeNull();
    }
  });

  it("hands focus over from stand-in to Advanced controls once deferred GET resolves and reveals C2 expiry", async () => {
    const routes = settingsRouteTable(BASE_ROUTES);
    let releaseGet!: (response: Response) => void;
    const makeDeferredGet = () =>
      new Promise<Response>((resolve) => {
        releaseGet = resolve;
      });
    let pendingGet = makeDeferredGet();
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === PREFERENCE_PATH && (!init?.method || init.method === "GET")) {
        return pendingGet;
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    const cases = [
      {
        query: "Decline continuation guidance",
        value: "approval-timeout:parentDeclineGuidance",
        text: /Decline continuation guidance/i,
        resolveTarget: () => screen.getByTestId("parent-decline-guidance-input"),
      },
      {
        query: "C1 · Routine local",
        value: "approval-timeout:parentLevelC1",
        text: /C1 · Routine local/i,
        resolveTarget: () => screen.getByTestId("parent-level-C1-approve"),
      },
      {
        query: "Destructive operations (C2)",
        value: "approval-timeout:parentHighRiskDestructiveOps",
        text: /Destructive operations \(C2\)/i,
        resolveTarget: () => screen.getByTestId("parent-high-risk-destructive_ops"),
      },
    ];

    for (const entry of cases) {
      pendingGet = makeDeferredGet();
      const app = mountSettingsApp("/settings/sessions");
      // oxlint-disable-next-line no-await-in-loop -- each deferred GET scenario runs sequentially
      await pickSearchResult(entry.query, entry.value, entry.text);
      // oxlint-disable-next-line no-await-in-loop -- awaits stand-in before releasing deferred GET
      const standIn = await screen.findByTestId("approval-policy-mode-advanced");
      // oxlint-disable-next-line no-await-in-loop -- confirms stand-in focus before GET settles
      await waitFor(() => expect(document.activeElement).toBe(standIn));
      // oxlint-disable-next-line no-await-in-loop -- flushes deferred response resolution
      await act(async () => {
        releaseGet(Response.json(makeParentPref()));
      });
      // oxlint-disable-next-line no-await-in-loop -- confirms focus hands over to resolved control
      await waitFor(() => expect(document.activeElement).toBe(entry.resolveTarget()));
      app.unmount();
    }

    pendingGet = Promise.resolve(Response.json(makeParentPref()));
    mountSettingsApp("/settings/approvals");
    await pickSearchResult("C2 on expiry", "approval-timeout:c2Timeout", /C2 on expiry/i);
    const c2Expiry = await screen.findByRole("combobox", { name: "C2 on expiry" });
    await waitFor(() => expect(document.activeElement).toBe(c2Expiry));
  });

  it("redirects legacy General approval links and localizes Chinese search and reveal", async () => {
    const routes = settingsRouteTable([
      ...BASE_ROUTES,
      { url: PREFERENCE_PATH, body: makeParentPref() },
    ]);
    vi.stubGlobal("fetch", routes.fetch);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    const enApp = mountSettingsApp(
      "/settings/general?source=search#approval-timeout:parentDeclineGuidance",
    );
    await waitFor(() =>
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/settings/approvals?source=search#approval-timeout:parentDeclineGuidance",
      ),
    );
    const textarea = await screen.findByTestId("parent-decline-guidance-input");
    await waitFor(() => expect(document.activeElement).toBe(textarea));
    enApp.unmount();

    ui.language = "zh-CN";
    vi.resetModules();

    const { CapabilitiesProvider: ZhCapabilitiesProvider } =
      await import("@/lib/CapabilitiesContext");
    const { SidebarDataProvider: ZhSidebarDataProvider } = await import("@/hooks/useSidebarData");
    const { TooltipProvider: ZhTooltipProvider } = await import("@/components/ui/tooltip");
    const { SettingsPage: ZhSettingsPage } = await import("@/pages/SettingsPage");
    const { SettingsSearch: ZhSettingsSearch } =
      await import("@/shell/settingsSearch/SettingsSearch");
    const { useLocation: zhUseLocation, MemoryRouter: ZhMemoryRouter } =
      await import("react-router-dom");

    function ZhLocationProbe() {
      const location = zhUseLocation();
      return (
        <output data-testid="location-probe">{`${location.pathname}${location.search}${location.hash}`}</output>
      );
    }

    function ZhSearchHarness() {
      const [query, setQuery] = useState("");
      return <ZhSettingsSearch query={query} onQueryChange={setQuery} />;
    }

    const client = createClient();
    activeClients.push(client);
    render(
      <QueryClientProvider client={client}>
        <ZhCapabilitiesProvider info={BASE_SERVER_INFO}>
          <ZhTooltipProvider>
            <ZhMemoryRouter initialEntries={["/settings/general"]}>
              <ZhSidebarDataProvider identityReady={false}>
                <ZhLocationProbe />
                <ZhSearchHarness />
                <ZhSettingsPage />
              </ZhSidebarDataProvider>
            </ZhMemoryRouter>
          </ZhTooltipProvider>
        </ZhCapabilitiesProvider>
      </QueryClientProvider>,
    );

    // APPROVAL_TIMEOUT_ENTRY.label remains "Approval policy" while Chinese keywords still match it.
    await pickSearchResult("母会话代批", "approval-timeout", /Approval policy/i);
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/approvals#approval-timeout",
    );
    await pickSearchResult(
      "拒绝续办指引",
      "approval-timeout:parentDeclineGuidance",
      /拒绝续办指引/,
    );
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/approvals#approval-timeout:parentDeclineGuidance",
    );
    const zhTextarea = await screen.findByTestId("parent-decline-guidance-input");
    await waitFor(() => expect(document.activeElement).toBe(zhTextarea));
  });

  it("persists local policy toggles and server-backed parent delegation changes across route switch and remount", async () => {
    let serverPref = makeParentPref();
    let serverTimeout: Record<string, unknown> | null = null;
    const parentPatches: Record<string, unknown>[] = [];
    const getCacheModes: (RequestCache | undefined)[] = [];
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/approval_timeout" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { value: Record<string, unknown> | null };
        serverTimeout = body.value;
        return Response.json({ version: 1, settings: { approval_timeout: serverTimeout } });
      }
      if (url === PREFERENCE_PATH) {
        if (init?.method === "PATCH") {
          const body = JSON.parse(String(init.body)) as Record<string, unknown>;
          parentPatches.push(body);
          serverPref = {
            ...serverPref,
            enabled: true,
            revision: "rev-2",
            levels: (body.levels as ParentPref["levels"]) ?? serverPref.levels,
            high_risk_categories:
              (body.high_risk_categories as ParentPref["high_risk_categories"]) ??
              serverPref.high_risk_categories,
            offer_guidance:
              "offer_guidance" in body
                ? (body.offer_guidance as string | null)
                : serverPref.offer_guidance,
            decline_guidance:
              "decline_guidance" in body
                ? (body.decline_guidance as string | null)
                : serverPref.decline_guidance,
            eligible_classes: ["C1", "C2"],
            constraint: "none",
          };
          return Response.json(serverPref);
        }
        getCacheModes.push(init?.cache);
        return Response.json(serverPref);
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const app = mountSettingsApp("/settings/approvals");

    fireEvent.change(screen.getByLabelText("Expiry window"), { target: { value: "90" } });
    fireEvent.click(screen.getByRole("switch", { name: "Stop turn on timeout" }));
    fireEvent.click(screen.getByRole("switch", { name: "Async approvals" }));
    fireEvent.click(screen.getByRole("switch", { name: "Route child approvals to parent first" }));
    fireEvent.click(screen.getByRole("switch", { name: "Also advise on C4 (redacted first)" }));
    fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));

    const c2Approve = await screen.findByTestId("parent-level-C2-approve");
    await waitFor(() => expect(c2Approve).toBeEnabled());
    // C4 and C5 hard locks remain in place in the per-class matrix.
    expect(
      screen.getAllByLabelText("Locked: never auto-approved or approved on timeout."),
    ).toHaveLength(2);

    // Edit C2 class rule (handling -> auto), then wait for approval_timeout sync ack & ceiling reload.
    const c2Handling = screen.getByRole("combobox", { name: "C2 handling" });
    c2Handling.focus();
    fireEvent.keyDown(c2Handling, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Auto (parent / reviewer)" }));
    await waitFor(() => expect(serverTimeout).not.toBeNull());
    await waitFor(() => expect(screen.getByTestId("parent-level-C2-approve")).toBeEnabled());

    // Edit parent delegation: C2 approve, remove destructive_ops, set both guidance fields.
    fireEvent.click(screen.getByTestId("parent-level-C2-approve"));
    fireEvent.click(screen.getByTestId("parent-high-risk-destructive_ops"));
    fireEvent.change(screen.getByTestId("parent-offer-guidance-input"), {
      target: { value: "Custom offer guidance." },
    });
    fireEvent.change(screen.getByTestId("parent-decline-guidance-input"), {
      target: { value: "Custom decline guidance." },
    });
    fireEvent.click(screen.getByLabelText(CONFIRM_LABEL));

    const getCountBeforeSave = getCacheModes.length;
    const saveButton = screen.getByRole("button", { name: SAVE_LABEL });
    await waitFor(() => expect(saveButton).toBeEnabled());
    fireEvent.click(saveButton);

    expect(await screen.findByText("Saved · per-class delegation active")).toBeVisible();
    expect(parentPatches).toHaveLength(1);
    expect(parentPatches[0]).toEqual({
      expected_revision: "rev-1",
      confirm_expansion: true,
      levels: { C1: "approve", C2: "approve", C3: "advice", C4: "hidden", C5: "advice" },
      high_risk_categories: ["external_actions", "secrets_credentials", "governance_controls"],
      offer_guidance: "Custom offer guidance.",
      decline_guidance: "Custom decline guidance.",
    });
    expect(getCacheModes.slice(getCountBeforeSave)).toContain("no-store");

    // Reopen via route switch.
    await pickSearchResult("Open at latest", "open-session-at-latest", /Open at latest/i);
    expect(await screen.findByRole("heading", { name: "Session settings" })).toBeVisible();
    await pickSearchResult("Expiry window", "approval-timeout:minutes", /Expiry window/i);

    expect(await screen.findByLabelText("Expiry window")).toHaveValue(90);
    expect(screen.getByRole("switch", { name: "Stop turn on timeout" })).not.toBeChecked();
    expect(screen.getByRole("switch", { name: "Async approvals" })).not.toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Route child approvals to parent first" }),
    ).not.toBeChecked();
    expect(await screen.findByTestId("parent-level-C2-approve")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).not.toBeChecked();
    expect(screen.getByTestId("parent-offer-guidance-input")).toHaveValue("Custom offer guidance.");
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue(
      "Custom decline guidance.",
    );

    // Reopen via unmount/remount.
    app.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByLabelText("Expiry window")).toHaveValue(90);
    expect(screen.getByRole("switch", { name: "Stop turn on timeout" })).not.toBeChecked();
    expect(screen.getByRole("switch", { name: "Async approvals" })).not.toBeChecked();
    expect(
      screen.getByRole("switch", { name: "Route child approvals to parent first" }),
    ).not.toBeChecked();
    expect(readApprovalTimeoutPreferences().policy.c4_redacted_advice).toBe(true);
    expect(readApprovalTimeoutPreferences().policy.mode).toBe("advanced");
    expect(readApprovalTimeoutPreferences().policy.classes.C2.degree).toBe("auto");
    expect(await screen.findByTestId("parent-level-C2-approve")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).not.toBeChecked();
    expect(screen.getByTestId("parent-offer-guidance-input")).toHaveValue("Custom offer guidance.");
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue(
      "Custom decline guidance.",
    );
  });

  it("rolls back HTTP 422 on approval_timeout preferences so rejected edits do not persist on reopen", async () => {
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/approval_timeout" && init?.method === "PATCH") {
        return Response.json({ detail: "invalid timeout policy" }, { status: 422 });
      }
      if (url === PREFERENCE_PATH) {
        return Response.json(makeParentPref());
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");

    const app = mountSettingsApp("/settings/approvals");
    const expiry = await screen.findByLabelText("Expiry window");
    const stopSwitch = screen.getByRole("switch", { name: "Stop turn on timeout" });

    fireEvent.change(expiry, { target: { value: "120" } });
    fireEvent.click(stopSwitch);
    fireEvent.click(screen.getByTestId("approval-policy-mode-advanced"));

    await waitFor(() => expect(expiry).toHaveValue(60));
    expect(stopSwitch).toBeChecked();
    expect(readApprovalTimeoutPreferences().policy.mode).toBe("simple");
    expect(localStorage.getItem(APPROVAL_TIMEOUT_STORAGE_KEY)).toBeNull();

    app.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByLabelText("Expiry window")).toHaveValue(60);
    expect(screen.getByRole("switch", { name: "Stop turn on timeout" })).toBeChecked();
    expect(readApprovalTimeoutPreferences().policy.mode).toBe("simple");
  });

  it.each([
    [422, "Could not save the approval preference. Refresh before trying again."],
    [
      409,
      "The approval preference changed elsewhere. Your draft is kept for review; refresh before saving.",
    ],
    [503, "Could not save the approval preference. Refresh before trying again."],
  ])(
    "handles HTTP %i rejection on parent-approval-preference honestly and restores server state on refresh/reopen",
    async (status, expectedMessage) => {
      const serverPref = makeParentPref();
      let patchAttempts = 0;
      const routes = settingsRouteTable(BASE_ROUTES);
      const fetcher = vi.fn<typeof fetch>(async (input, init) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === PREFERENCE_PATH) {
          if (init?.method === "PATCH") {
            patchAttempts += 1;
            return Response.json({ detail: "rejected" }, { status });
          }
          return Response.json(serverPref);
        }
        return routes.fetch(input, init);
      });
      vi.stubGlobal("fetch", fetcher);

      const advancedPolicy = createDefaultApprovalCardPolicy();
      advancedPolicy.mode = "advanced";
      writeApprovalTimeoutPreferences({ policy: advancedPolicy });

      const app = mountSettingsApp("/settings/approvals");
      const c2Approve = await screen.findByTestId("parent-level-C2-approve");
      await waitFor(() => expect(c2Approve).toBeEnabled());

      fireEvent.click(c2Approve);
      fireEvent.click(screen.getByLabelText(CONFIRM_LABEL));
      const saveButton = screen.getByRole("button", { name: SAVE_LABEL });
      fireEvent.click(saveButton);

      expect(await screen.findByText(expectedMessage)).toBeVisible();
      expect(screen.queryByText("Parent approval preference saved.")).not.toBeInTheDocument();
      expect(saveButton).toBeDisabled();
      expect(patchAttempts).toBe(1);

      fireEvent.click(screen.getByRole("button", { name: REFRESH_LABEL }));
      await waitFor(() =>
        expect(screen.getByTestId("parent-level-C2-advice")).toHaveAttribute(
          "aria-checked",
          "true",
        ),
      );
      expect(patchAttempts).toBe(1);

      app.unmount();
      mountSettingsApp("/settings/approvals");
      expect(await screen.findByTestId("parent-level-C2-advice")).toHaveAttribute(
        "aria-checked",
        "true",
      );
    },
  );

  it("shows inline secret error on 422 guidance_contains_secret for decline_guidance and restores saved text on reopen", async () => {
    const serverPref = makeParentPref({ decline_guidance: "Keep safe guidance." });
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === PREFERENCE_PATH) {
        if (init?.method === "PATCH") {
          return Response.json(
            {
              detail: {
                code: "guidance_contains_secret",
                field: "decline_guidance",
                message: "secret detected",
              },
            },
            { status: 422 },
          );
        }
        return Response.json(serverPref);
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    const app = mountSettingsApp("/settings/approvals");
    const declineInput = await screen.findByTestId("parent-decline-guidance-input");
    await waitFor(() => expect(declineInput).toBeEnabled());
    expect(declineInput).toHaveValue("Keep safe guidance.");

    fireEvent.change(declineInput, { target: { value: "Candidate secret-bearing note." } });
    const saveButton = screen.getByRole("button", { name: SAVE_LABEL });
    fireEvent.click(saveButton);

    expect(
      await screen.findByText(
        "Remove credentials or secret values from guidance text before saving.",
      ),
    ).toBeVisible();
    expect(declineInput).toBeEnabled();
    expect(declineInput).toHaveValue("Candidate secret-bearing note.");
    expect(saveButton).toBeDisabled();

    // Editing re-enables save cleanly without locking controls.
    fireEvent.change(declineInput, { target: { value: "Revised clean note." } });
    expect(saveButton).toBeEnabled();

    // Reopening without saving restores the server-confirmed guidance.
    app.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByTestId("parent-decline-guidance-input")).toHaveValue(
      "Keep safe guidance.",
    );
  });

  it("keeps a conflicting draft until Refresh loads the server preference", async () => {
    const initial = makeParentPref({ revision: "rev-1" });
    const actualServer = makeParentPref({
      revision: "rev-server",
      levels: { C1: "approve", C2: "advice", C3: "advice", C4: "hidden", C5: "advice" },
      high_risk_categories: [...ALL_HIGH_RISK],
      decline_guidance: "Server kept text.",
    });
    let step: "initial" | "after-patch" | "resolved" = "initial";
    let readbackStarted = false;
    let releaseReadback!: (response: Response) => void;
    const heldReadback = new Promise<Response>((resolve) => {
      releaseReadback = resolve;
    });
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === PREFERENCE_PATH) {
        if (init?.method === "PATCH") {
          step = "after-patch";
          return Response.json(
            makeParentPref({
              revision: "rev-2",
              levels: { C1: "approve", C2: "approve", C3: "advice", C4: "hidden", C5: "advice" },
              high_risk_categories: [
                "external_actions",
                "secrets_credentials",
                "governance_controls",
              ],
              decline_guidance: "Client desired text.",
            }),
          );
        }
        if (step === "after-patch") {
          step = "resolved";
          readbackStarted = true;
          return heldReadback;
        }
        return Response.json(step === "initial" ? initial : actualServer);
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    const app = mountSettingsApp("/settings/approvals");
    const c2Approve = await screen.findByTestId("parent-level-C2-approve");
    await waitFor(() => expect(c2Approve).toBeEnabled());
    fireEvent.click(c2Approve);
    fireEvent.click(screen.getByTestId("parent-high-risk-destructive_ops"));
    fireEvent.change(screen.getByTestId("parent-decline-guidance-input"), {
      target: { value: "Client desired text." },
    });
    fireEvent.click(screen.getByLabelText(CONFIRM_LABEL));
    fireEvent.click(screen.getByRole("button", { name: SAVE_LABEL }));

    await waitFor(() => expect(readbackStarted).toBe(true));
    expect(screen.queryByText("Parent approval preference saved.")).not.toBeInTheDocument();
    expect(screen.queryByText("Saved · per-class delegation active")).not.toBeInTheDocument();

    await act(async () => {
      releaseReadback(Response.json(actualServer));
    });

    expect(
      await screen.findByText(
        "The approval preference changed elsewhere. Your draft is kept for review; refresh before saving.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("Parent approval preference saved.")).not.toBeInTheDocument();
    expect(screen.getByTestId("parent-level-C2-approve")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).not.toBeChecked();
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue("Client desired text.");
    expect(screen.getByRole("button", { name: SAVE_LABEL })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: REFRESH_LABEL }));
    await waitFor(() =>
      expect(screen.getByTestId("parent-level-C2-advice")).toHaveAttribute("aria-checked", "true"),
    );
    expect(screen.getByTestId("parent-high-risk-destructive_ops")).toBeChecked();
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue("Server kept text.");

    app.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByTestId("parent-level-C2-advice")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue("Server kept text.");
  });

  it("shows readback failure on mandatory GET error and recovers true state on Refresh/reopen", async () => {
    const initial = makeParentPref({ revision: "rev-1" });
    const saved = makeParentPref({
      revision: "rev-2",
      enabled: true,
      levels: { C1: "approve", C2: "approve", C3: "advice", C4: "hidden", C5: "advice" },
      eligible_classes: ["C1", "C2"],
    });
    const recoveredFromServer = makeParentPref({
      revision: "rev-3",
      enabled: true,
      levels: { C1: "approve", C2: "approve", C3: "approve", C4: "hidden", C5: "advice" },
      eligible_classes: ["C1", "C2", "C3"],
      decline_guidance: "Recovered from server.",
    });
    let getAttempt = 0;
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === PREFERENCE_PATH) {
        if (init?.method === "PATCH") return Response.json(saved);
        getAttempt += 1;
        if (getAttempt === 1) return Response.json(initial);
        if (getAttempt === 2) return Response.json({ detail: "boom" }, { status: 500 });
        return Response.json(recoveredFromServer);
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    const app = mountSettingsApp("/settings/approvals");
    const c2Approve = await screen.findByTestId("parent-level-C2-approve");
    await waitFor(() => expect(c2Approve).toBeEnabled());
    fireEvent.click(c2Approve);
    fireEvent.click(screen.getByLabelText(CONFIRM_LABEL));
    const saveButton = screen.getByRole("button", { name: SAVE_LABEL });
    fireEvent.click(saveButton);

    expect(
      await screen.findByText(
        "Could not confirm the saved preference. Refresh to check the current setting.",
      ),
    ).toBeVisible();
    expect(saveButton).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: REFRESH_LABEL }));
    await waitFor(() =>
      expect(screen.getByTestId("parent-level-C3-approve")).toHaveAttribute("aria-checked", "true"),
    );
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue(
      "Recovered from server.",
    );

    app.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByTestId("parent-level-C3-approve")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("parent-decline-guidance-input")).toHaveValue(
      "Recovered from server.",
    );
  });

  it("verifies Revoke all now honest readback for both matching and disagreeing GET responses", async () => {
    const initial = makeParentPref({ revision: "rev-1" });
    const allHidden = {
      C1: "hidden" as const,
      C2: "hidden" as const,
      C3: "hidden" as const,
      C4: "hidden" as const,
      C5: "hidden" as const,
    };
    const revoked = makeParentPref({
      revision: "rev-revoked",
      enabled: false,
      levels: allHidden,
      eligible_classes: [],
    });
    let currentGet = initial;
    let nextReadback = revoked;
    let afterRevokePatch = false;
    let holdFirstRevokeReadback = true;
    let readbackStarted = false;
    let releaseReadback!: (response: Response) => void;
    const heldReadback = new Promise<Response>((resolve) => {
      releaseReadback = resolve;
    });
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === PREFERENCE_PATH) {
        if (init?.method === "PATCH") {
          currentGet = nextReadback;
          afterRevokePatch = true;
          return Response.json(revoked);
        }
        if (afterRevokePatch && holdFirstRevokeReadback) {
          afterRevokePatch = false;
          holdFirstRevokeReadback = false;
          readbackStarted = true;
          return heldReadback;
        }
        return Response.json(currentGet);
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);

    const advancedPolicy = createDefaultApprovalCardPolicy();
    advancedPolicy.mode = "advanced";
    writeApprovalTimeoutPreferences({ policy: advancedPolicy });

    // Case 1: disagreeing GET reports conflict and never reports revoked while confirmation is pending.
    nextReadback = makeParentPref({
      revision: "rev-stale",
      levels: { C1: "approve", C2: "advice", C3: "advice", C4: "hidden", C5: "advice" },
    });
    const app1 = mountSettingsApp("/settings/approvals");
    const revoke1 = await screen.findByRole("button", { name: REVOKE_LABEL });
    await waitFor(() => expect(revoke1).toBeEnabled());
    fireEvent.click(revoke1);

    await waitFor(() => expect(readbackStarted).toBe(true));
    expect(screen.queryByText("All parent delegation revoked.")).not.toBeInTheDocument();

    await act(async () => {
      releaseReadback(Response.json(nextReadback));
    });

    expect(
      await screen.findByText(
        "The approval preference changed elsewhere. Your draft is kept for review; refresh before saving.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("All parent delegation revoked.")).not.toBeInTheDocument();
    expect(screen.getByTestId("parent-level-C1-approve")).toHaveAttribute("aria-checked", "true");
    app1.unmount();

    // Case 2: matching revoked GET confirms revocation and persists on reopen.
    currentGet = initial;
    nextReadback = revoked;
    const app2 = mountSettingsApp("/settings/approvals");
    const revoke2 = await screen.findByRole("button", { name: REVOKE_LABEL });
    await waitFor(() => expect(revoke2).toBeEnabled());
    fireEvent.click(revoke2);
    expect(await screen.findByText("All parent delegation revoked.")).toBeVisible();

    app2.unmount();
    mountSettingsApp("/settings/approvals");
    expect(await screen.findByTestId("parent-level-C1-hidden")).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });
});
