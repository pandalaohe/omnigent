import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import {
  COLLAB_DIRTY_KEY,
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";
import { SESSION_COLLAB_STORAGE_KEY } from "@/lib/sessionCollabPreferences";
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
  { url: "/v1/child-checkin/defaults", body: { instructions: "Check on the child." } },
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

function mountSettingsApp(
  initialPath: string,
  infoOverrides: Partial<ServerInfo> = {},
): MountedApp {
  const client = createClient();
  activeClients.push(client);
  const info: ServerInfo = {
    ...BASE_SERVER_INFO,
    ...infoOverrides,
    features: {
      ...BASE_SERVER_INFO.features,
      ...infoOverrides.features,
    },
  };
  const view = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={info}>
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

async function pickSearchResult(query: string, optionName: RegExp) {
  const search = screen.getByRole("combobox", { name: "Search settings" });
  fireEvent.change(search, { target: { value: query } });
  const option = await screen.findByRole("option", { name: optionName });
  fireEvent.click(option);
}

describe("session-peer-reach search, reveal, save, rejection, and readback regressions", () => {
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

  it("finds and reveals each peer-reach control from SettingsSearch in English", async () => {
    const routes = settingsRouteTable(BASE_ROUTES);
    vi.stubGlobal("fetch", routes.fetch);
    await initializeUserPreferencesSync({ version: 1, settings: {} }, routes.fetch, "alice");
    mountSettingsApp("/settings/general");

    const cases = [
      {
        query: "Between child sessions",
        option: /Between child sessions/i,
        hash: "/settings/sessions#session-peer-reach:childPeerReach",
        controlId: "session-peer-reach:childPeerReach",
        role: "combobox" as const,
        name: "Between child sessions",
      },
      {
        query: "Parent and child sessions in different trees",
        option: /Parent and child sessions in different trees/i,
        hash: "/settings/sessions#session-peer-reach:crossTreeInitiator",
        controlId: "session-peer-reach:crossTreeInitiator",
        role: "combobox" as const,
        name: "Parent and child sessions in different trees",
      },
      {
        query: "Restore default scope",
        option: /Restore default scope/i,
        hash: "/settings/sessions#session-peer-reach:restoreDefault",
        controlId: "session-peer-reach:restoreDefault",
        role: "button" as const,
        name: "Restore default scope",
      },
    ];

    for (const entry of cases) {
      // oxlint-disable-next-line no-await-in-loop -- verifies each search/reveal transition sequentially
      await pickSearchResult(entry.query, entry.option);
      expect(screen.getByTestId("location-probe")).toHaveTextContent(entry.hash);
      const disclosure = document.getElementById("session-collab");
      expect(disclosure).toHaveAttribute("open");
      // oxlint-disable-next-line no-await-in-loop -- waits for revealed control in DOM
      const target = await screen.findByRole(entry.role, { name: entry.name });
      expect(target).toHaveAttribute("data-settings-control", entry.controlId);
      const row = target.closest('[data-settings-item="session-peer-reach"]');
      expect(row).not.toBeNull();
      expect(row!.hasAttribute(SETTINGS_HIGHLIGHT_ATTRIBUTE)).toBe(true);
      // oxlint-disable-next-line no-await-in-loop -- confirms focus settles before next query
      await waitFor(() => expect(document.activeElement).toBe(target));
    }
  });

  it("redirects legacy General links and hides peer-reach search when session collaboration is disabled", async () => {
    const routes = settingsRouteTable(BASE_ROUTES);
    vi.stubGlobal("fetch", routes.fetch);
    const enabledApp = mountSettingsApp(
      "/settings/general?source=search#session-peer-reach:childPeerReach",
    );

    await waitFor(() =>
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/settings/sessions?source=search#session-peer-reach:childPeerReach",
      ),
    );
    expect(document.getElementById("session-collab")).toHaveAttribute("open");
    const childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    await waitFor(() => expect(document.activeElement).toBe(childSelect));

    enabledApp.unmount();

    mountSettingsApp("/settings/general#session-peer-reach:childPeerReach", {
      features: {
        session_peer_messaging: false,
        session_peer_reach: false,
        session_peer_reach_ready: false,
      },
    });

    expect(await screen.findByRole("heading", { name: "General" })).toBeInTheDocument();
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/settings/general#session-peer-reach:childPeerReach",
    );
    expect(screen.queryByTestId("session-collab-settings")).toBeNull();

    const search = screen.getByRole("combobox", { name: "Search settings" });
    fireEvent.change(search, { target: { value: "Between child sessions" } });
    expect(screen.queryByRole("option", { name: /Between child sessions/i })).toBeNull();
  });

  it("searches and reveals localized peer-reach controls in Chinese", async () => {
    ui.language = "zh-CN";
    vi.resetModules();

    const zhSync = await import("@/lib/userPreferencesSync");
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

    const routes = settingsRouteTable(BASE_ROUTES);
    vi.stubGlobal("fetch", routes.fetch);
    await zhSync.initializeUserPreferencesSync({ version: 1, settings: {} }, routes.fetch, "alice");
    const client = createClient();
    activeClients.push(client);
    try {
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

      for (const item of [
        {
          query: "不同会话树的父子会话",
          option: /不同会话树的父子会话/,
          path: "/settings/sessions#session-peer-reach:crossTreeInitiator",
          role: "combobox" as const,
          name: "不同会话树的父子会话",
          controlId: "session-peer-reach:crossTreeInitiator",
        },
        {
          query: "子会话之间",
          option: /子会话之间/,
          path: "/settings/sessions#session-peer-reach:childPeerReach",
          role: "combobox" as const,
          name: "子会话之间",
          controlId: "session-peer-reach:childPeerReach",
        },
        {
          query: "恢复默认范围",
          option: /恢复默认范围/,
          path: "/settings/sessions#session-peer-reach:restoreDefault",
          role: "button" as const,
          name: "恢复默认范围",
          controlId: "session-peer-reach:restoreDefault",
        },
      ]) {
        // oxlint-disable-next-line no-await-in-loop -- verifies each localized reveal transition sequentially
        await pickSearchResult(item.query, item.option);
        expect(screen.getByTestId("location-probe")).toHaveTextContent(item.path);
        // oxlint-disable-next-line no-await-in-loop -- waits for localized control in DOM
        const target = await screen.findByRole(item.role, { name: item.name });
        expect(target).toHaveAttribute("data-settings-control", item.controlId);
        // oxlint-disable-next-line no-await-in-loop -- confirms focus settles before next query
        await waitFor(() => expect(document.activeElement).toBe(target));
      }
    } finally {
      zhSync.resetUserPreferencesSyncForTests();
    }
  });

  it("saves peer-reach changes, restores defaults, toggles collaboration off/on, and preserves values across three reopen paths", async () => {
    let serverCollab: Record<string, unknown> = {
      enabled: true,
      childPeerReach: "owner",
      crossTreeInitiator: "both",
    };
    const patches: Record<string, unknown>[] = [];
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { value: Record<string, unknown> };
        patches.push(body.value);
        serverCollab = { ...serverCollab, ...body.value };
        return Response.json({ version: 1, settings: { session_collab: serverCollab } });
      }
      if (url === "/v1/me") {
        return Response.json({
          user_id: "alice",
          is_admin: true,
          preferences: { version: 1, settings: { session_collab: serverCollab } },
        });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: serverCollab } },
      fetcher,
      "alice",
    );

    const firstApp = mountSettingsApp("/settings/sessions#session-collab");
    let childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    let crossTreeSelect = screen.getByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    const restoreButton = screen.getByRole("button", { name: "Restore default scope" });

    fireEvent.change(childSelect, { target: { value: "project" } });
    await waitFor(() => expect(childSelect).toBeEnabled());
    expect(childSelect).toHaveValue("project");

    fireEvent.change(childSelect, { target: { value: "tree" } });
    await waitFor(() => expect(childSelect).toBeEnabled());
    expect(childSelect).toHaveValue("tree");

    fireEvent.change(crossTreeSelect, { target: { value: "parent" } });
    await waitFor(() => expect(crossTreeSelect).toBeEnabled());
    expect(crossTreeSelect).toHaveValue("parent");

    fireEvent.click(restoreButton);
    await waitFor(() => expect(childSelect).toHaveValue("owner"));
    expect(crossTreeSelect).toHaveValue("both");
    await waitFor(() => expect(childSelect).toBeEnabled());

    fireEvent.change(childSelect, { target: { value: "none" } });
    await waitFor(() => expect(childSelect).toBeEnabled());
    fireEvent.change(crossTreeSelect, { target: { value: "child" } });
    await waitFor(() => expect(crossTreeSelect).toBeEnabled());

    const masterSwitch = screen.getByRole("switch", { name: "Enable session collaboration" });
    fireEvent.click(masterSwitch);
    await waitFor(() => expect(masterSwitch).not.toBeChecked());
    await waitFor(() => expect(masterSwitch).toBeEnabled());
    expect(childSelect).toBeDisabled();
    expect(childSelect).toHaveValue("none");
    expect(crossTreeSelect).toBeDisabled();
    expect(crossTreeSelect).toHaveValue("child");
    expect(restoreButton).toBeDisabled();

    expect(patches).toEqual([
      { childPeerReach: "project" },
      { childPeerReach: "tree" },
      { crossTreeInitiator: "parent" },
      { childPeerReach: "owner", crossTreeInitiator: "both" },
      { childPeerReach: "none" },
      { crossTreeInitiator: "child" },
      { enabled: false },
    ]);

    // Reopen path (a): collapse and reopen disclosure summary.
    const summary = screen.getByText("Session collaboration", { selector: "summary" });
    fireEvent.click(summary);
    await waitFor(() =>
      expect(screen.queryByRole("combobox", { name: "Between child sessions" })).toBeNull(),
    );
    fireEvent.click(summary);
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    crossTreeSelect = screen.getByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    expect(screen.getByRole("switch", { name: "Enable session collaboration" })).not.toBeChecked();
    expect(childSelect).toHaveValue("none");
    expect(childSelect).toBeDisabled();
    expect(crossTreeSelect).toHaveValue("child");
    expect(crossTreeSelect).toBeDisabled();

    // Reopen path (b): navigate away and back via SettingsSearch.
    await pickSearchResult("Expiry window", /Expiry window/i);
    expect(await screen.findByRole("heading", { name: "Approvals & questions" })).toBeVisible();
    await pickSearchResult("Between child sessions", /Between child sessions/i);
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    expect(childSelect).toHaveValue("none");
    expect(childSelect).toBeDisabled();
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toHaveValue("child");
    expect(screen.getByRole("switch", { name: "Enable session collaboration" })).not.toBeChecked();

    // Reopen path (c): unmount and remount SettingsPage cleanly.
    firstApp.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    crossTreeSelect = screen.getByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    const remountedSwitch = screen.getByRole("switch", { name: "Enable session collaboration" });
    expect(remountedSwitch).not.toBeChecked();
    expect(childSelect).toHaveValue("none");
    expect(childSelect).toBeDisabled();
    expect(crossTreeSelect).toHaveValue("child");
    expect(crossTreeSelect).toBeDisabled();

    // Toggle back ON preserves saved scope values.
    fireEvent.click(remountedSwitch);
    await waitFor(() => expect(remountedSwitch).toBeChecked());
    await waitFor(() => expect(childSelect).toBeEnabled());
    expect(childSelect).toHaveValue("none");
    expect(crossTreeSelect).toHaveValue("child");
    expect(patches.at(-1)).toEqual({ enabled: true });
  });

  it("rolls back HTTP 422 on childPeerReach without phantom persistence on reopen, then succeeds on Retry", async () => {
    let serverCollab: Record<string, unknown> = {
      enabled: true,
      childPeerReach: "owner",
      crossTreeInitiator: "both",
    };
    let rejectNext = true;
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        if (rejectNext) {
          return Response.json({ detail: "rejected" }, { status: 422 });
        }
        const body = JSON.parse(String(init.body)) as { value: Record<string, unknown> };
        serverCollab = { ...serverCollab, ...body.value };
        return Response.json({ version: 1, settings: { session_collab: serverCollab } });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: serverCollab } },
      fetcher,
      "alice",
    );

    const app = mountSettingsApp("/settings/sessions#session-collab");
    let childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    fireEvent.change(childSelect, { target: { value: "tree" } });

    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    expect(childSelect).toHaveValue("owner");
    expect(localStorage.getItem(COLLAB_DIRTY_KEY)).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toHaveAttribute(
      "data-settings-control",
      "session-peer-reach:retry",
    );

    // Reopen WITHOUT clicking Retry: disclosure collapse/reopen still shows "owner".
    const summary = screen.getByText("Session collaboration", { selector: "summary" });
    fireEvent.click(summary);
    await waitFor(() =>
      expect(screen.queryByRole("combobox", { name: "Between child sessions" })).toBeNull(),
    );
    fireEvent.click(summary);
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    expect(childSelect).toHaveValue("owner");

    // Full unmount/remount WITHOUT clicking Retry still shows "owner".
    app.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    expect(childSelect).toHaveValue("owner");

    // Retry path commits "tree" and survives reopen.
    fireEvent.change(childSelect, { target: { value: "tree" } });
    const retryButton = await screen.findByRole("button", { name: "Retry" });
    rejectNext = false;
    fireEvent.click(retryButton);
    await waitFor(() => expect(childSelect).toHaveValue("tree"));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    await waitFor(() => expect(childSelect).toBeEnabled());

    const reopenedSummary = screen.getByText("Session collaboration", { selector: "summary" });
    fireEvent.click(reopenedSummary);
    await waitFor(() =>
      expect(screen.queryByRole("combobox", { name: "Between child sessions" })).toBeNull(),
    );
    fireEvent.click(reopenedSummary);
    expect(await screen.findByRole("combobox", { name: "Between child sessions" })).toHaveValue(
      "tree",
    );
  });

  it("rolls back HTTP 409 rollout conflict on crossTreeInitiator, refreshes /v1/me, and keeps server value on reopen", async () => {
    const serverCollab = {
      enabled: true,
      childPeerReach: "project",
      crossTreeInitiator: "parent",
    };
    let meRefreshCount = 0;
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        return Response.json({ detail: "rollout conflict" }, { status: 409 });
      }
      if (url === "/v1/me") {
        meRefreshCount += 1;
        return Response.json({
          user_id: "alice",
          is_admin: true,
          preferences: { version: 1, settings: { session_collab: serverCollab } },
        });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          session_collab: {
            enabled: true,
            childPeerReach: "owner",
            crossTreeInitiator: "both",
          },
        },
      },
      fetcher,
      "alice",
    );

    const app = mountSettingsApp("/settings/sessions#session-collab");
    const crossTreeSelect = await screen.findByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    fireEvent.change(crossTreeSelect, { target: { value: "child" } });

    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    await waitFor(() => expect(meRefreshCount).toBeGreaterThanOrEqual(1));
    await waitFor(() => expect(crossTreeSelect).toHaveValue("parent"));
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveValue("project");

    app.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    expect(
      await screen.findByRole("combobox", {
        name: "Parent and child sessions in different trees",
      }),
    ).toHaveValue("parent");
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveValue("project");
  });

  it("rolls back HTTP 422 on master collaboration switch OFF and retries cleanly", async () => {
    let serverCollab = {
      enabled: true,
      childPeerReach: "owner",
      crossTreeInitiator: "both",
    };
    let rejectNext = true;
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        if (rejectNext) return Response.json({ detail: "rejected" }, { status: 422 });
        const body = JSON.parse(String(init.body)) as { value: Record<string, unknown> };
        serverCollab = { ...serverCollab, ...body.value };
        return Response.json({ version: 1, settings: { session_collab: serverCollab } });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: serverCollab } },
      fetcher,
      "alice",
    );

    const app = mountSettingsApp("/settings/sessions#session-collab");
    const masterSwitch = await screen.findByRole("switch", {
      name: "Enable session collaboration",
    });
    fireEvent.click(masterSwitch);

    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    expect(masterSwitch).toBeChecked();
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toBeEnabled();

    app.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    const reopenedSwitch = await screen.findByRole("switch", {
      name: "Enable session collaboration",
    });
    expect(reopenedSwitch).toBeChecked();
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toBeEnabled();

    rejectNext = false;
    fireEvent.click(reopenedSwitch);
    await waitFor(() => expect(reopenedSwitch).not.toBeChecked());
    await waitFor(() => expect(reopenedSwitch).toBeEnabled());
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toBeDisabled();
  });

  it("holds peer-reach controls when session_peer_reach_ready is false while keeping master switch usable", async () => {
    let serverCollab = {
      enabled: true,
      childPeerReach: "tree",
      crossTreeInitiator: "child",
    };
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { value: Record<string, unknown> };
        serverCollab = { ...serverCollab, ...body.value };
        return Response.json({ version: 1, settings: { session_collab: serverCollab } });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: serverCollab } },
      fetcher,
      "alice",
    );

    mountSettingsApp("/settings/sessions#session-collab", {
      features: { session_peer_reach_ready: false },
    });

    const childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    const crossTreeSelect = screen.getByRole("combobox", {
      name: "Parent and child sessions in different trees",
    });
    const masterSwitch = screen.getByRole("switch", { name: "Enable session collaboration" });

    expect(childSelect).toBeDisabled();
    expect(childSelect).toHaveValue("tree");
    expect(crossTreeSelect).toBeDisabled();
    expect(crossTreeSelect).toHaveValue("child");
    expect(screen.getByRole("button", { name: "Restore default scope" })).toBeDisabled();
    expect(
      screen.getByText("You can change the scope once earlier messages have been processed."),
    ).toBeVisible();
    expect(masterSwitch).toBeEnabled();

    fireEvent.click(masterSwitch);
    await waitFor(() => expect(masterSwitch).not.toBeChecked());
    await waitFor(() => expect(masterSwitch).toBeEnabled());
    expect(serverCollab.enabled).toBe(false);
    expect(childSelect).toHaveValue("tree");
  });

  it("reports failure and shows server-coerced value honestly when PATCH returns a different value", async () => {
    const initialCollab = {
      enabled: true,
      childPeerReach: "owner",
      crossTreeInitiator: "both",
    };
    const serverCoerced = {
      enabled: true,
      childPeerReach: "project",
      crossTreeInitiator: "both",
    };
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        return Response.json({ version: 1, settings: { session_collab: serverCoerced } });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initialCollab } },
      fetcher,
      "alice",
    );

    const app = mountSettingsApp("/settings/sessions#session-collab");
    const childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    fireEvent.change(childSelect, { target: { value: "tree" } });

    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    expect(childSelect).toHaveValue("project");
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();

    app.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    expect(await screen.findByRole("combobox", { name: "Between child sessions" })).toHaveValue(
      "project",
    );
  });

  it("uses GET /v1/me (no-store) fallback when PATCH returns a non-envelope response and reflects confirmed or rejected values", async () => {
    let confirmedReach: "owner" | "project" = "project";
    const meCalls: RequestInit[] = [];
    const routes = settingsRouteTable(BASE_ROUTES);
    const fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/me/preferences/session_collab" && init?.method === "PATCH") {
        return Response.json({ ok: true });
      }
      if (url === "/v1/me") {
        meCalls.push(init ?? {});
        return Response.json({
          user_id: "alice",
          is_admin: true,
          preferences: {
            version: 1,
            settings: {
              session_collab: {
                enabled: true,
                childPeerReach: confirmedReach,
                crossTreeInitiator: "both",
              },
            },
          },
        });
      }
      return routes.fetch(input, init);
    });
    vi.stubGlobal("fetch", fetcher);
    await initializeUserPreferencesSync(
      {
        version: 1,
        settings: {
          session_collab: {
            enabled: true,
            childPeerReach: "owner",
            crossTreeInitiator: "both",
          },
        },
      },
      fetcher,
      "alice",
    );

    const app = mountSettingsApp("/settings/sessions#session-collab");
    let childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });

    // Case (a): fallback GET /v1/me confirms "project".
    fireEvent.change(childSelect, { target: { value: "project" } });
    await waitFor(() => expect(meCalls.some((call) => call.cache === "no-store")).toBe(true));
    await waitFor(() => expect(childSelect).toBeEnabled());
    expect(childSelect).toHaveValue("project");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    app.unmount();
    mountSettingsApp("/settings/sessions#session-collab");
    childSelect = await screen.findByRole("combobox", { name: "Between child sessions" });
    expect(childSelect).toHaveValue("project");

    // Case (b): fallback GET /v1/me reports "owner" instead of requested "tree".
    confirmedReach = "owner";
    fireEvent.change(childSelect, { target: { value: "tree" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    await waitFor(() => expect(childSelect).toHaveValue("owner"));

    const summary = screen.getByText("Session collaboration", { selector: "summary" });
    fireEvent.click(summary);
    await waitFor(() =>
      expect(screen.queryByRole("combobox", { name: "Between child sessions" })).toBeNull(),
    );
    fireEvent.click(summary);
    expect(await screen.findByRole("combobox", { name: "Between child sessions" })).toHaveValue(
      "owner",
    );
  });

  it("shows a load error instead of fabricating defaults for malformed stored peer reach", async () => {
    const routes = settingsRouteTable(BASE_ROUTES);
    vi.stubGlobal("fetch", routes.fetch);
    localStorage.setItem(
      SESSION_COLLAB_STORAGE_KEY,
      JSON.stringify({ enabled: true, childPeerReach: "invalid-scope" }),
    );
    await act(async () => {
      mountSettingsApp("/settings/sessions#session-collab");
    });

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load the session messaging settings. Refresh and try again.",
    );
    expect(screen.queryByRole("combobox", { name: "Between child sessions" })).toBeNull();
  });
});
