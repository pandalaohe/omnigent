import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  readHostBadgePreferences,
  patchHostBadge,
  resetHostBadgeAndColor,
} from "@/lib/hostBadgePreferences";
import { readHostColorPreferences } from "@/lib/hostColorPreferences";
import { readSessionCollabPreferences } from "@/lib/sessionCollabPreferences";
import {
  initializeUserPreferencesSync,
  resetUserPreferencesSyncForTests,
} from "@/lib/userPreferencesSync";
import { HostColorsSettings, SessionCollabSettings } from "./SessionCollabSettings";

const ui = vi.hoisted(() => ({ language: "en" as "en" | "zh-CN" }));
vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return ui.language;
  },
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [
      { host_id: "host-1", name: "laptop", owner: "u", status: "online" },
      { host_id: "host-2", name: "server", owner: "u", status: "online" },
    ],
  }),
}));

const LABELS = [
  "Enable session collaboration",
  "Session open/unarchive restrictions",
  "Session open rate limit",
  "Relay depth limit",
  "Rate per session pair",
  "Rate per sending session",
  "Duplicate message window",
  "Undelivered message lifetime",
  "Timed flows",
];

function renderSettings() {
  return render(
    <MemoryRouter>
      <SessionCollabSettings reachReady />
    </MemoryRouter>,
  );
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  ui.language = "en";
  resetUserPreferencesSyncForTests();
});

async function initCollabSync() {
  let server: Record<string, unknown> = {};
  const fetcher = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    server = { ...server, ...JSON.parse(String(init?.body)).value };
    return Response.json({ version: 1, settings: { session_collab: server } });
  });
  await initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
}

describe("SessionCollabSettings", () => {
  it("restores the confirmed selection on rejection and retries the requested change", async () => {
    const initial = { childPeerReach: "owner", crossTreeInitiator: "both" };
    const confirmed = { ...initial, childPeerReach: "tree" };
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ detail: "rejected" }, { status: 422 }))
      .mockResolvedValueOnce(
        Response.json({ version: 1, settings: { session_collab: confirmed } }),
      );
    await initializeUserPreferencesSync(
      { version: 1, settings: { session_collab: initial } },
      fetcher,
      "alice",
    );
    renderSettings();
    const select = screen.getByRole("combobox", { name: "Between child sessions" });
    expect(screen.getByRole("button", { name: "Restore default scope" })).toHaveAttribute(
      "data-settings-control",
      "session-peer-reach:restoreDefault",
    );
    fireEvent.change(select, { target: { value: "tree" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Save failed.");
    expect(select).toHaveValue("owner");
    const retryButton = screen.getByRole("button", { name: "Retry" });
    expect(retryButton).toHaveAttribute("data-settings-control", "session-peer-reach:retry");
    fireEvent.click(retryButton);
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(select).toBeEnabled());
    expect(select).toHaveValue("tree");
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });
  it("shows reach controls without durable-only controls for ordinary messaging", () => {
    render(
      <MemoryRouter>
        <SessionCollabSettings ordinaryOnly reachReady />
      </MemoryRouter>,
    );
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveValue("owner");
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toHaveValue("both");
    expect(screen.queryByLabelText("Relay depth limit")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Ordinary messages can start conversations. With one-way messaging, you can reply only where replies can be linked to the original message.",
      ),
    ).toBeInTheDocument();
  });
  it.each([false, undefined])("keeps old controls usable when reach readiness is %s", (ready) => {
    localStorage.setItem(
      "omnigent:session-collab",
      JSON.stringify({ childPeerReach: "tree", crossTreeInitiator: "child" }),
    );
    render(
      <MemoryRouter>
        <SessionCollabSettings reachReady={ready} />
      </MemoryRouter>,
    );
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toHaveValue("tree");
    expect(screen.getByRole("combobox", { name: "Between child sessions" })).toBeDisabled();
    expect(
      screen.getByRole("combobox", { name: "Parent and child sessions in different trees" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Restore default scope" })).toBeDisabled();
    expect(
      screen.getByText("You can change the scope once earlier messages have been processed."),
    ).toBeVisible();
    expect(screen.getByRole("switch", { name: "Enable session collaboration" })).toBeEnabled();
    expect(screen.getByLabelText("Relay depth limit")).toBeEnabled();
  });
  it("can still save the existing master switch while reach is unready", async () => {
    await initCollabSync();
    render(
      <MemoryRouter>
        <SessionCollabSettings reachReady={false} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("switch", { name: "Enable session collaboration" }));
    await waitFor(() => expect(readSessionCollabPreferences().enabled).toBe(false));
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: "Enable session collaboration" })).toBeEnabled(),
    );
  });
  it("defaults to sub-agent restrictions and saves all modes independently", async () => {
    await initCollabSync();
    renderSettings();
    const select = screen.getByRole("combobox", { name: "Session open/unarchive restrictions" });
    expect(select).toHaveValue("subagents");
    expect(
      within(select)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Off", "Sub-agent sessions", "All agent sessions"]);
    for (const mode of ["off", "all", "subagents"]) {
      fireEvent.change(select, { target: { value: mode } });
      expect(readSessionCollabPreferences().sessionRestrictions).toBe(mode);
    }
    fireEvent.click(screen.getByRole("switch", { name: "Enable session collaboration" }));
    await waitFor(() => expect(readSessionCollabPreferences().enabled).toBe(false));
    expect(select).not.toBeDisabled();
    fireEvent.change(select, { target: { value: "all" } });
    expect(readSessionCollabPreferences().sessionRestrictions).toBe("all");
    expect(readSessionCollabPreferences().enabled).toBe(false);
  });
  it("renders the setting labels", () => {
    renderSettings();

    for (const label of LABELS) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    }
  });

  it("switching row 0 off disables the rows below", async () => {
    await initCollabSync();
    renderSettings();

    fireEvent.click(screen.getByRole("switch", { name: "Enable session collaboration" }));

    await waitFor(() => expect(readSessionCollabPreferences().enabled).toBe(false));
    expect(screen.getByLabelText("Relay depth limit")).toBeDisabled();
    expect(screen.getByLabelText("Rate per session pair")).toBeDisabled();
    expect(screen.getByLabelText("Undelivered message lifetime in minutes")).toBeDisabled();
    expect(screen.getByRole("switch", { name: "Timed flows" })).toBeDisabled();
  });

  it("writes a valid relay depth while typing", () => {
    renderSettings();
    const input = screen.getByLabelText("Relay depth limit");

    fireEvent.change(input, { target: { value: "3" } });

    expect(readSessionCollabPreferences().relayDepthMax).toBe(3);
    expect(input).toHaveValue(3);
  });

  it("writes an undelivered message lifetime entered in minutes", () => {
    renderSettings();
    const input = screen.getByLabelText("Undelivered message lifetime in minutes");

    expect(input).toHaveValue(1440);

    fireEvent.change(input, { target: { value: "5" } });

    expect(readSessionCollabPreferences().undeliveredTtlSeconds).toBe(300);
    expect(input).toHaveValue(5);
  });

  it("writes nothing for invalid input and restores the previous value on blur", () => {
    renderSettings();
    const input = screen.getByLabelText("Relay depth limit");

    fireEvent.change(input, { target: { value: "abc" } });
    expect(readSessionCollabPreferences().relayDepthMax).toBe(30);
    fireEvent.blur(input);
    expect(input).toHaveValue(30);

    fireEvent.change(input, { target: { value: "0" } });
    expect(readSessionCollabPreferences().relayDepthMax).toBe(30);
    fireEvent.blur(input);
    expect(input).toHaveValue(30);
  });

  it("renders a colour row per host, automatic until a swatch is picked", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );

    const rows = screen.getAllByTestId("host-color-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("laptop");
    expect(rows[0]).toHaveTextContent("Automatic");
    // Eight palette swatches and five border-pattern buttons per host.
    expect(within(rows[0]).getAllByRole("button", { name: /colour:/i })).toHaveLength(8);
    expect(within(rows[0]).getAllByRole("button", { name: /pattern:/i })).toHaveLength(5);
    expect(screen.getByRole("textbox", { name: "laptop badge label" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reset to automatic" })).toBeNull();
  });

  it("picks one host colour, pattern, and label and resets all fields to automatic", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "laptop colour: purple" }));
    fireEvent.click(screen.getByRole("button", { name: "laptop pattern: dashed" }));
    fireEvent.change(screen.getByRole("textbox", { name: "laptop badge label" }), {
      target: { value: "LP" },
    });

    expect(readHostColorPreferences()).toEqual({ "host-1": "purple" });
    expect(readHostBadgePreferences()).toEqual({
      "host-1": { pattern: "dashed", label: "LP" },
    });
    expect(screen.getByRole("button", { name: "Reset to automatic" })).toBeInTheDocument();
    // The other host stays automatic.
    expect(screen.getAllByTestId("host-color-row")[1]).toHaveTextContent("Automatic");

    fireEvent.click(screen.getByRole("button", { name: "Reset to automatic" }));

    expect(readHostColorPreferences()).toEqual({ "host-1": "auto" });
    expect(readHostBadgePreferences()).toEqual({
      "host-1": { pattern: "auto", label: "" },
    });
    expect(screen.queryByRole("button", { name: "Reset to automatic" })).toBeNull();
    expect(screen.getAllByTestId("host-color-row")[0]).toHaveTextContent("Automatic");

    // Validation keeps invalid labels out of saved preferences.
    fireEvent.change(screen.getByRole("textbox", { name: "laptop badge label" }), {
      target: { value: "TOO-LONG" },
    });
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(readHostBadgePreferences()["host-1"]?.label).toBe("");
    patchHostBadge("host-2", { label: "S2" });
    resetHostBadgeAndColor("host-2");
    expect(readHostBadgePreferences()["host-2"]).toEqual({ pattern: "auto", label: "" });
  });

  it("wraps long host names instead of truncating them inside HostColorsSettings", () => {
    render(
      <MemoryRouter>
        <HostColorsSettings />
      </MemoryRouter>,
    );
    const firstName = within(screen.getAllByTestId("host-color-row")[0]).getByText("laptop");
    expect(firstName.className).toContain("wrap-anywhere");
    expect(firstName.className).not.toContain("truncate");
  });

  it("localizes peer reach controls and retry action in Chinese", async () => {
    ui.language = "zh-CN";
    vi.resetModules();
    const zhSync = await import("@/lib/userPreferencesSync");
    const { SESSION_PEER_REACH_ENTRY } = await import("@/pages/settings/search/catalog/general");
    const { searchSettings, settingsSearchPath, settingsSearchTargets } =
      await import("@/pages/settings/search/settingsSearchIndex");
    const { SessionCollabSettings: ZhSessionCollabSettings } =
      await import("./SessionCollabSettings");
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ detail: "rejected" }, { status: 422 }));
    await zhSync.initializeUserPreferencesSync({ version: 1, settings: {} }, fetcher, "alice");
    try {
      render(
        <MemoryRouter>
          <ZhSessionCollabSettings reachReady />
        </MemoryRouter>,
      );
      const targets = settingsSearchTargets(
        [SESSION_PEER_REACH_ENTRY],
        [{ id: "sessions", label: "Sessions" }],
        {
          globalShortcut: false,
          floatingComposerShortcut: false,
          widenWindowForRightSidebar: false,
          inAppBrowser: false,
          desktopAppHandoff: false,
          adminView: false,
          accountsEnabled: false,
          customAgentControls: false,
          archiveWorktreeCleanup: false,
          mcpServices: false,
          integrationProviders: { github: false, databricks: false },
          projectKanban: false,
          sessionTitleInstructions: false,
          floatingPanes: false,
          proactiveAgent: false,
          taskBoardAttention: false,
          workspaceTabs: false,
          blindCredentials: false,
          taskBoardTestNotices: false,
          sessionCollab: true,
        },
      );
      const zhMatch = searchSettings("不同会话树的父子会话", targets).find(
        (result) => result.target.key === "session-peer-reach:crossTreeInitiator",
      );
      expect(zhMatch).toBeDefined();
      expect(settingsSearchPath(zhMatch!.target)).toBe(
        "/settings/sessions#session-peer-reach:crossTreeInitiator",
      );
      expect(screen.getByRole("combobox", { name: "不同会话树的父子会话" })).toHaveAttribute(
        "data-settings-control",
        "session-peer-reach:crossTreeInitiator",
      );
      expect(screen.getByRole("heading", { name: "会话间消息" })).toBeVisible();
      const restore = screen.getByRole("button", { name: "恢复默认范围" });
      expect(restore).toHaveAttribute("data-settings-control", "session-peer-reach:restoreDefault");
      fireEvent.click(restore);
      expect(await screen.findByRole("alert")).toHaveTextContent("保存失败。");
      expect(screen.getByRole("button", { name: "重试" })).toHaveAttribute(
        "data-settings-control",
        "session-peer-reach:retry",
      );
    } finally {
      zhSync.resetUserPreferencesSyncForTests();
    }
  });
});
