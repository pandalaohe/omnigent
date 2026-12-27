import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ALT_KEY, ARIA_MOD_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Agent } from "@/hooks/useAgents";
import type { Conversation } from "@/hooks/useConversations";
import { copyText } from "@/lib/clipboard";
import type * as NativeBridgeModule from "@/lib/nativeBridge";
import { setOmnigentHostConfig } from "@/lib/host";
import type { SessionStartupHold, Session } from "@/lib/types";
import { writeShortcutPreference } from "@/lib/keyboardShortcutPreferences";
import type { ChildSessionLike } from "./subagentRailGroups";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import type { ServerInfo } from "@/lib/capabilities";
import { resetUiFeatureOverridesForTests, writeUiFeatureOverride } from "@/lib/uiFeatureOverrides";
import { useFeatureFlagsPickerStore } from "@/store/featureFlagsPicker";
import { ChatHeader } from "./ChatHeader";
import { claimChatPaneViewToggleHost, releaseChatPaneViewToggleHost } from "./chatPaneToolbarHost";
import {
  TerminalFirstContextProvider,
  type TerminalFirstContextValue,
} from "./TerminalFirstContext";

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [{ host_id: "h1", name: "laptop", owner: "u", status: "online" }],
  }),
}));

vi.mock("@/lib/clipboard", () => ({
  copyText: vi.fn().mockResolvedValue(undefined),
}));

const { isIOSShellMock, isAndroidShellMock, isMobileMock, isPhoneMock } = vi.hoisted(() => ({
  isIOSShellMock: vi.fn(() => false),
  isAndroidShellMock: vi.fn(() => false),
  isMobileMock: vi.fn(() => false),
  isPhoneMock: vi.fn(() => false),
}));

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => isMobileMock(),
}));

vi.mock("@/hooks/useIsPhone", () => ({
  useIsPhone: () => isPhoneMock(),
}));

vi.mock("@/lib/nativeBridge", async (importOriginal) => {
  const actual = await importOriginal<typeof NativeBridgeModule>();
  return {
    ...actual,
    isIOSShell: () => isIOSShellMock(),
    isAndroidShell: () => isAndroidShellMock(),
  };
});

// Minimal mobile-menu prop block. All gating booleans are false / counts are
// zero so the mobile FAB and three-dot menu never render — these tests only
// care about the left-slot open-sidebar toggle.
const mobileMenu = {
  fileViewerOpen: false,
  panelOpen: false,
  terminalFirst: false,
  executionLogsOpen: false,
  filesPanelOpen: false,
  archivePanelOpen: false,
  subagentsPanelOpen: false,
  shellsPanelOpen: false,
  hideTerminalsTab: false,
  showShellsTab: false,
  terminalsLength: 0,
  debugMode: false,
  changedCount: 0,
  subagentsWorking: 0,
  agentCount: 1,
  onOpenFiles: () => {},
  onOpenChanges: () => {},
  onOpenArchive: () => {},
  onOpenShells: () => {},
  onOpenSubagents: () => {},
  githubPanelOpen: false,
  onOpenGithub: () => {},
  tasksPanelOpen: false,
  showTasks: false,
  onOpenTasks: () => {},
  contentSearchPanelOpen: false,
  showContentSearch: false,
  onOpenContentSearch: () => {},
  sideChatsPanelOpen: false,
  showSideChats: false,
  onOpenSideChats: () => {},
  onOpenMainExecutionLog: () => {},
};

function renderHeader(props: {
  sidebarOpen: boolean;
  serverInfo?: ServerInfo;
  isChildSession?: boolean;
  subAgentName?: string | null;
  childSession?: ChildSessionLike | null;
  childCwd?: string | null;
  conversationId?: string;
  workingDirectory?: string;
  actionConversation?: Conversation | null;
  conversationTitle?: string | null;
  projectName?: string | null;
  titleLinkTo?: string;
  boundAgent?: Agent;
  wrapperLabel?: string | null;
  canShare?: boolean;
  canFork?: boolean;
  forkDisabledReason?: string;
  shareDisabled?: boolean;
  shareDisabledReason?: string;
  hasHeaderMenu?: boolean;
  hasAgentInfo?: boolean;
  hasRailContent?: boolean;
  rightPanelOpen?: boolean;
  rightPanelCollapsesItself?: boolean;
  showFilesPanel?: boolean;
  pending?: boolean;
  startupHold?: SessionStartupHold | null;
  mobileMenu?: typeof mobileMenu;
  onOpenSidebar?: (peek?: boolean) => void;
  onFork?: () => void;
  settingsMode?: boolean;
  queryClient?: QueryClient;
}) {
  const qc =
    props.queryClient ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <QueryClientProvider client={qc}>
        <TooltipProvider delayDuration={0}>
          <ChatHeader
            sidebarOpen={props.sidebarOpen}
            onOpenSidebar={props.onOpenSidebar ?? (() => {})}
            settingsMode={props.settingsMode}
            isChildSession={props.isChildSession ?? false}
            subAgentName={props.subAgentName ?? null}
            childSession={props.childSession}
            childCwd={props.childCwd}
            // Defaults to no active session: PresenceAvatars / AgentInfoButton /
            // right-panel toggle / rail entries all gate on conversationId and
            // stay unmounted, isolating the left-slot affordances under test.
            conversationId={props.conversationId}
            workingDirectory={props.workingDirectory}
            actionConversation={props.actionConversation}
            conversationTitle={props.conversationTitle ?? null}
            projectName={props.projectName ?? null}
            titleLinkTo={props.titleLinkTo}
            boundAgent={props.boundAgent}
            wrapperLabel={props.wrapperLabel ?? null}
            canShare={props.canShare ?? false}
            canFork={props.canFork ?? false}
            forkDisabledReason={props.forkDisabledReason}
            shareDisabled={props.shareDisabled}
            shareDisabledReason={props.shareDisabledReason}
            onShare={() => {}}
            onFork={props.onFork ?? (() => {})}
            hasAgentInfo={props.hasAgentInfo ?? false}
            onAgentInfo={() => {}}
            hasHeaderMenu={props.hasHeaderMenu ?? false}
            showFilesPanel={props.showFilesPanel ?? false}
            hasRailContent={props.hasRailContent ?? true}
            rightPanelOpen={props.rightPanelOpen ?? false}
            onToggleRightPanel={() => {}}
            rightPanelCollapsesItself={props.rightPanelCollapsesItself}
            pending={props.pending}
            startupHold={props.startupHold}
            mobileMenu={props.mobileMenu ?? mobileMenu}
          />
        </TooltipProvider>
      </QueryClientProvider>
    </MemoryRouter>,
    {
      wrapper: ({ children }) => (
        <CapabilitiesProvider info={props.serverInfo ?? "loading"}>{children}</CapabilitiesProvider>
      ),
    },
  );
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  resetUiFeatureOverridesForTests();
  useFeatureFlagsPickerStore.setState({ open: false, replaced: false });
  vi.restoreAllMocks();
  setOmnigentHostConfig({});
  isIOSShellMock.mockReturnValue(false);
  isAndroidShellMock.mockReturnValue(false);
  isMobileMock.mockReturnValue(false);
  isPhoneMock.mockReturnValue(false);
});

beforeEach(() => localStorage.clear());
describe("ChatHeader — deployed Share presentation", () => {
  it("matches the compact Vercel action", () => {
    renderHeader({ sidebarOpen: true, canShare: true });

    const share = screen.getByRole("button", { name: "Share session" });
    expect(share).toHaveClass(
      "h-6",
      "gap-1",
      "rounded-[6px]",
      "px-2",
      "text-ui",
      "share-button-glassy",
      "md:inline-flex",
    );
    expect(share).not.toHaveClass("h-8", "rounded-full", "px-6");
    expect(share.querySelector(".lucide-user-plus")).not.toBeNull();
  });

  it("keeps the compact geometry when sharing is disabled", () => {
    renderHeader({
      sidebarOpen: true,
      canShare: true,
      shareDisabled: true,
      shareDisabledReason: "Sharing is unavailable",
    });

    const share = screen.getByRole("button", { name: "Share session" });
    expect(share).toBeDisabled();
    expect(share).toHaveAttribute("title", "Sharing is unavailable");
    expect(share).toHaveClass(
      "h-6",
      "gap-1",
      "rounded-[6px]",
      "px-2",
      "text-ui",
      "share-button-glassy",
    );
    expect(share.querySelector(".lucide-user-plus")).not.toBeNull();
  });
});

describe("ChatHeader — pending session presentation", () => {
  it("shows the full desktop control shell disabled while Workspace remains available", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "temp:12345678",
      conversationTitle: "Inspect the workspace",
      pending: true,
    });

    expect(screen.getByRole("button", { name: "Add to project" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Agent tools and policies" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Chat view" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Terminal view" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Conversation actions" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Share session" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Expand right panel" })).toBeEnabled();
  });

  it("collapses pending controls into one disabled mobile actions button", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: "temp:12345678",
      conversationTitle: "Inspect the workspace",
      pending: true,
    });

    expect(screen.getByRole("button", { name: "Session actions" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Share session" })).toBeNull();
  });
});

describe("ChatHeader — workspace pane alignment", () => {
  it("uses the desktop workspace offset without changing the mobile inset", () => {
    const { container } = renderHeader({ sidebarOpen: true });
    const header = container.querySelector("header");

    expect(header).not.toBeNull();
    expect(header).toHaveClass("inset-x-0", "md:right-[var(--workspace-panel-offset,0px)]");
    expect(header).toHaveClass("h-11", "px-2.5", "py-1", "md:h-12", "md:px-4", "md:py-3");
  });

  it.each([false, true])("adds the backdrop only on desktop sessions (mobile=%s)", (mobile) => {
    isMobileMock.mockReturnValue(mobile);
    const landing = renderHeader({ sidebarOpen: true });
    expect(landing.container.querySelector("header")).not.toHaveClass("session-header-glass");
    landing.unmount();

    const session = renderHeader({ sidebarOpen: true, conversationId: "conv-1" });
    expect(
      session.container.querySelector("header")!.classList.contains("session-header-glass"),
    ).toBe(!mobile);
  });

  it("lets a page's content take clicks under the header, away from its controls", () => {
    // A page scrolls under the header without a backdrop, e.g. its Back link.
    const page = renderHeader({ sidebarOpen: true });
    expect(page.container.querySelector("header")).toHaveClass(
      "pointer-events-none",
      "*:pointer-events-auto",
    );
    page.unmount();

    const session = renderHeader({ sidebarOpen: true, conversationId: "conv-1" });
    expect(session.container.querySelector("header")).not.toHaveClass("pointer-events-none");
  });
});

describe("ChatHeader — workspace pane shortcut", () => {
  it.each([
    { rightPanelOpen: false, label: "Expand right panel" },
    { rightPanelOpen: true, label: "Collapse right panel" },
  ])("shows the shortcut when the action is '$label'", ({ rightPanelOpen, label }) => {
    vi.useFakeTimers();
    try {
      renderHeader({
        sidebarOpen: true,
        conversationId: "conv_workspace_shortcut",
        rightPanelOpen,
      });
      const trigger = screen.getByRole("button", { name: label });

      expect(trigger).toHaveAttribute("aria-keyshortcuts", `${ARIA_MOD_KEY}+Alt+]`);
      fireEvent.focus(trigger);
      act(() => vi.advanceTimersByTime(1000));

      const tooltip = screen.getByRole("tooltip");
      expect(tooltip).toHaveTextContent(label);
      expect(
        Array.from(tooltip.querySelectorAll('[data-slot="kbd"]'), (key) => key.textContent),
      ).toEqual([MOD_KEY, ALT_KEY, "]"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("follows a rebound workspace-sidebar chord", () => {
    vi.useFakeTimers();
    try {
      renderHeader({ sidebarOpen: true, conversationId: "conv_rebind", rightPanelOpen: false });
      act(() => {
        writeShortcutPreference("toggleWorkspaceSidebar", {
          common: [{ code: "KeyJ", modifiers: ["primary", "shift"] }],
        });
      });

      const trigger = screen.getByRole("button", { name: "Expand right panel" });
      expect(trigger).toHaveAttribute("aria-keyshortcuts", "Control+Shift+J");
      fireEvent.focus(trigger);
      act(() => vi.advanceTimersByTime(1000));

      const tooltip = screen.getByRole("tooltip");
      expect(
        Array.from(tooltip.querySelectorAll('[data-slot="kbd"]'), (key) => key.textContent),
      ).toEqual(["Ctrl", "⇧", "J"]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("ChatHeader — open-sidebar toggle visibility", () => {
  it("hides the toggle entirely when the sidebar is open", () => {
    renderHeader({ sidebarOpen: true });
    // With the sidebar open there is nothing to open — the toggle must not
    // render at all (its only job is to reopen a closed sidebar).
    expect(screen.queryByRole("button", { name: "Open sidebar" })).toBeNull();
  });

  it("shows the toggle when the sidebar is closed", () => {
    renderHeader({ sidebarOpen: false });
    // Closed: the toggle is the only sidebar affordance, so it must be
    // present. A regression here would hide the only way to reopen the
    // sidebar via pointer.
    const toggle = screen.getByRole("button", { name: "Open sidebar" });
    expect(toggle).toBeInTheDocument();
    expect(toggle.querySelector("svg")).toHaveClass("lucide-panel-left");
  });

  it("uses the menu icon for the mobile sidebar toggle", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({ sidebarOpen: false });

    expect(screen.getByRole("button", { name: "Open sidebar" }).querySelector("svg")).toHaveClass(
      "lucide-menu",
    );
  });

  it("uses the menu icon and faded header surface for the mobile settings menu", () => {
    const { container } = renderHeader({ sidebarOpen: false, settingsMode: true });

    const button = screen.getByRole("button", { name: "Open settings menu" });
    expect(button.querySelector("svg")).toHaveClass("lucide-menu");
    expect(container.querySelector("header")).toHaveClass("settings-mobile-header");
  });

  it("drops the settings header fade while the sidebar is open", () => {
    const { container } = renderHeader({ sidebarOpen: true, settingsMode: true });

    expect(container.querySelector("header")).not.toHaveClass("settings-mobile-header");
  });

  it("cancels the pending peek as soon as the toggle is pressed", () => {
    vi.useFakeTimers();
    const onOpenSidebar = vi.fn();
    try {
      renderHeader({ sidebarOpen: false, onOpenSidebar });
      const toggle = screen.getByRole("button", { name: "Open sidebar" });

      fireEvent.pointerEnter(toggle);
      fireEvent.pointerDown(toggle);
      act(() => vi.advanceTimersByTime(400));

      expect(onOpenSidebar).not.toHaveBeenCalledWith(true);
      fireEvent.click(toggle);
      expect(onOpenSidebar).toHaveBeenLastCalledWith(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("suppresses the hover tooltip once the dwell fires the peek", () => {
    // The peek card fades in click-through, so the pointer keeps resting on the
    // toggle past the tooltip's own delay. The peek is the intended hover
    // reveal, so its "Open sidebar" tooltip must not also pop over the card.
    vi.useFakeTimers();
    try {
      renderHeader({ sidebarOpen: false });
      const toggle = screen.getByRole("button", { name: "Open sidebar" });

      fireEvent.pointerEnter(toggle);
      // Past the 400ms peek dwell and the tooltip's 600ms hover delay.
      act(() => vi.advanceTimersByTime(1000));

      expect(screen.queryByRole("tooltip", { name: "Open sidebar" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("still shows the tooltip on keyboard focus (no peek armed)", () => {
    // Focus never arms a peek, so the tooltip stays available for a11y.
    vi.useFakeTimers();
    try {
      renderHeader({ sidebarOpen: false });
      const toggle = screen.getByRole("button", { name: "Open sidebar" });

      fireEvent.focus(toggle);
      act(() => vi.advanceTimersByTime(1000));

      expect(screen.getByRole("tooltip", { name: "Open sidebar" })).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("ChatHeader — startup hold", () => {
  it("says the session is queued while its host is over the new-session line", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      conversationTitle: "Run the suite",
      startupHold: { reason: "host_load", host_id: "h1", since: 1704067200 },
    });
    expect(screen.getByTestId("session-startup-hold")).toHaveTextContent("Queued (host load)");
  });

  it("renders nothing once the hold is gone", () => {
    renderHeader({ sidebarOpen: true, conversationId: "child-9", conversationTitle: "Run" });
    expect(screen.queryByTestId("session-startup-hold")).toBeNull();
  });
});

describe("ChatHeader — conversation breadcrumb", () => {
  it("renders nothing in the breadcrumb without a resolved title", () => {
    // Landing composer (no conversationId) / snapshot still loading.
    renderHeader({ sidebarOpen: true });
    expect(screen.queryByRole("navigation", { name: "Conversation" })).toBeNull();
  });

  it.each([false, true])("shows the top-level title only on desktop (mobile=%s)", (mobile) => {
    isMobileMock.mockReturnValue(mobile);
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv-1",
      conversationTitle: "Fix the login bug",
    });
    if (mobile) {
      expect(screen.queryByText("Fix the login bug")).toBeNull();
      expect(screen.queryByRole("navigation", { name: "Conversation" })).toBeNull();
      return;
    }
    const title = screen.getByText("Fix the login bug");
    expect(title).toBeInTheDocument();
    // Top-level has nowhere to climb, so the title is not a link.
    expect(title.closest("a")).toBeNull();
    expect(screen.queryByLabelText(/^Project:/)).toBeNull();
    // No sub-agent segment.
    expect(screen.queryByText("Sub-agent")).toBeNull();
  });

  it("prefixes a folder with the project name in its tooltip when filed", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv-1",
      conversationTitle: "Fix the login bug",
      projectName: "Payments",
    });
    expect(screen.getByLabelText("Project: Payments")).toBeInTheDocument();
    expect(screen.getByText("Fix the login bug")).toBeInTheDocument();
  });

  it.each([false, true])(
    "keeps parent navigation without mobile session titles (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      renderHeader({
        sidebarOpen: true,
        conversationId: "child-9",
        isChildSession: true,
        conversationTitle: "Fix the login bug",
        titleLinkTo: "/c/parent-123",
        boundAgent: { id: "a1", name: "check-account-eligibility" },
      });
      // The title is the way back out — it links to the parent session route.
      const back = screen.getByRole("link", { name: "Back to parent session" });
      expect(back).toHaveAttribute("href", "/c/parent-123");
      if (mobile) {
        expect(back).toHaveTextContent("Back");
        expect(screen.getByText("Fix the login bug")).toHaveAttribute("aria-hidden");
        expect(screen.queryByText("check-account-eligibility")).toBeNull();
        return;
      }
      expect(back).toHaveTextContent("Fix the login bug");
      // The sub-agent's bound-agent name is appended on the right.
      expect(screen.getByText("check-account-eligibility")).toBeInTheDocument();
    },
  );

  it("names the session's own sub-agent, not the parent bundle's agent row", () => {
    // A `sys_session_send` child is bound to its PARENT bundle's agent row,
    // so boundAgent.name is the parent's name. The session's own
    // sub_agent_name must win, or the child masquerades as its parent.
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      subAgentName: "comic_one",
      conversationTitle: "Joke night",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name: "joke_director" },
    });
    expect(screen.getByText("comic_one")).toBeInTheDocument();
    expect(screen.queryByText("joke_director")).toBeNull();
  });

  it("falls back past a blank sub_agent_name to the bound agent's name", () => {
    // An empty/whitespace sub_agent_name must not render a blank identity
    // segment — the fallback chain continues to boundAgent.name.
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      subAgentName: "  ",
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name: "check-account-eligibility" },
    });
    expect(screen.getByText("check-account-eligibility")).toBeInTheDocument();
  });

  it.each([
    ["claude-native-ui", "claude-code-native-ui", "Claude Code"],
    ["claude-native-ui", null, "Claude Code"],
    ["codex-native-ui", "codex-native-ui", "Codex"],
  ] as const)("uses the product name for %s with wrapper %s", (name, wrapperLabel, displayName) => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name },
      wrapperLabel,
    });
    expect(screen.getByText(displayName)).toBeInTheDocument();
    expect(screen.queryByText(name)).toBeNull();
  });

  it("names the product, not the internal wrapper row, on a native sub-agent", () => {
    // A Claude Code Task child is bound to its parent's `claude-native-ui`
    // agent — an Omnigent internal the server hides everywhere else
    // (`public_agent_name`). The wrapper label names the product instead.
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name: "claude-native-ui" },
      wrapperLabel: "claude-code-native-ui-subagent",
    });
    expect(screen.getByText("Claude Code")).toBeInTheDocument();
    expect(screen.queryByText("claude-native-ui")).toBeNull();
  });

  it("prefers the vendor product name over sub_agent_name on a native sub-agent", () => {
    // A native child carries BOTH a wrapper label and a sub_agent_name; the
    // product name (matching the Agents rail and composer) outranks the raw
    // sub-agent identifier.
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      subAgentName: "general-purpose",
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name: "claude-native-ui" },
      wrapperLabel: "claude-code-native-ui-subagent",
    });
    expect(screen.getByText("Claude Code")).toBeInTheDocument();
    expect(screen.queryByText("general-purpose")).toBeNull();
  });

  it.each(["/Users/<u>/projects/x", "/home/<u>/projects/x"])(
    "shows the child's name and shortened home placement without an unconfigured badge (%s)",
    async (childCwd) => {
      renderHeader({
        sidebarOpen: true,
        conversationId: "child-9",
        isChildSession: true,
        conversationTitle: "Peer relay",
        titleLinkTo: "/c/parent-123",
        childSession: {
          id: "child-9",
          title: "researcher:auth",
          agent_name: "researcher",
          host_id: "h1",
          labels: {},
        },
        childCwd,
      });

      expect(screen.getByTestId("breadcrumb-child-label")).toHaveTextContent("auth");
      const chip = screen.getByTestId("breadcrumb-child-placement");
      expect(chip).toHaveTextContent("researcher @ laptop · ~/projects/x");
      // The path lives in the chip's focusable tooltip, not a hover-only title.
      fireEvent.focus(chip);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(childCwd);
      expect(screen.queryByTestId("rail-agent-badge")).toBeNull();
    },
  );

  it("shows the child's configured agent badge", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_child: { label: "CH", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Peer relay",
      titleLinkTo: "/c/parent-123",
      childSession: {
        id: "child-9",
        title: "researcher:auth",
        agent_name: "researcher",
        agent_id: "ag_child",
        host_id: "h1",
        labels: {},
      },
    });

    expect(screen.getByTestId("rail-agent-badge")).toHaveTextContent("CH");
  });

  it("shows no badge for a harness sub-agent mirror even when its bound agent is configured", () => {
    localStorage.setItem(
      "omnigent:agent-badge-preferences",
      JSON.stringify({
        version: 1,
        enabled: true,
        entries: { ag_child: { label: "CH", borderColor: "#123456", textColor: "theme" } },
      }),
    );
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Peer relay",
      titleLinkTo: "/c/parent-123",
      childSession: {
        id: "child-9",
        title: "general-purpose:abc",
        agent_name: "claude-native-ui",
        agent_id: "ag_child",
        host_id: "h1",
        labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
      },
    });

    expect(screen.queryByTestId("rail-agent-badge")).toBeNull();
  });

  it("uses the host alias in the child placement chip", async () => {
    localStorage.setItem(
      "omnigent:task-board-preferences",
      JSON.stringify({ hostAliases: { h1: "lab" } }),
    );
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Peer relay",
      titleLinkTo: "/c/parent-123",
      childSession: {
        id: "child-9",
        title: "researcher:auth",
        agent_name: "researcher",
        host_id: "h1",
        labels: {},
      },
      childCwd: "/opt/work/project/x/y/z",
    });

    const chip = screen.getByTestId("breadcrumb-child-placement");
    expect(chip).toHaveTextContent("researcher @ lab · /opt/work/project/x/y/z");
    // The registered host name is text for assistive technology…
    expect(chip).toHaveTextContent("(host laptop)");

    // …and the chip's focus/hover tooltip shows it beside the path.
    fireEvent.focus(chip);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("/opt/work/project/x/y/z");
    expect(tooltip).toHaveTextContent("host laptop");
  });

  it("copies the full child cwd when the placement chip is clicked", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Peer relay",
      titleLinkTo: "/c/parent-123",
      childSession: {
        id: "child-9",
        title: "researcher:auth",
        agent_name: "researcher",
        host_id: "h1",
        labels: {},
      },
      childCwd: "/opt/work/project/x/y/z",
    });

    vi.mocked(copyText).mockClear();
    fireEvent.click(screen.getByTestId("breadcrumb-child-placement"));

    expect(copyText).toHaveBeenCalledWith("/opt/work/project/x/y/z");
  });

  it("falls back to a 'Sub-agent' segment before the agent snapshot loads", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
      boundAgent: undefined,
    });
    // Title link still renders (it only needs the parent route); with no agent
    // name yet, the appended segment reads a plain "Sub-agent".
    expect(screen.getByRole("link", { name: "Back to parent session" })).toHaveAttribute(
      "href",
      "/c/parent-123",
    );
    expect(screen.getByText("Sub-agent")).toBeInTheDocument();
  });

  it("renders a Back control instead of the parent title on iOS/Android native", () => {
    isIOSShellMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Fix the login bug",
      titleLinkTo: "/c/parent-123",
    });
    const back = screen.getByRole("link", { name: "Back to parent session" });
    expect(back).toHaveAttribute("href", "/c/parent-123");
    expect(back).toHaveTextContent("Back");
    expect(back).not.toHaveTextContent("Fix the login bug");
    expect(back.querySelector(".lucide-chevron-left")).not.toBeNull();
    expect(document.querySelector(".breadcrumb-native-session-title")).toHaveTextContent(
      "Fix the login bug",
    );
  });

  it("still links back to the parent when the breadcrumb title is unresolved", () => {
    // Parent outside the loaded sidebar window + snapshot title still null.
    // The climb-out must not wait on a resolved title — titleLinkTo is enough.
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: null,
      titleLinkTo: "/c/parent-123",
    });
    expect(screen.getByRole("link", { name: "Back to parent session" })).toHaveAttribute(
      "href",
      "/c/parent-123",
    );
  });
});

function makeTerminalFirstCtx(
  overrides: Partial<TerminalFirstContextValue> = {},
): TerminalFirstContextValue {
  return {
    isClaudeNative: true,
    isNativeWrapper: true,
    isTerminalFirst: true,
    isShellView: false,
    view: "chat",
    terminalViewKey: null,
    setView: () => {},
    terminalsAvailable: true,
    terminalStartingUp: false,
    ...overrides,
  };
}

/**
 * Renders the header with an active session (conversationId set) under the
 * TerminalFirstContext, so the header's Chat/Terminal switcher (ViewModeToggle)
 * mounts. QueryClientProvider covers AgentInfoButton's react-query hooks; it
 * self-hides here (no agent info), leaving the toggle as the asserted control.
 */
function renderHeaderWithSession(
  ctx: TerminalFirstContextValue | null,
  overrides: Partial<ComponentProps<typeof ChatHeader>> = {},
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const header = (
    <ChatHeader
      sidebarOpen
      onOpenSidebar={() => {}}
      isChildSession={false}
      conversationId="sess-1"
      conversationTitle={null}
      projectName={null}
      boundAgent={undefined}
      wrapperLabel={null}
      canShare={false}
      canFork={false}
      onShare={() => {}}
      onFork={() => {}}
      hasAgentInfo={false}
      onAgentInfo={() => {}}
      hasHeaderMenu={false}
      showFilesPanel={false}
      hasRailContent={false}
      rightPanelOpen={false}
      onToggleRightPanel={() => {}}
      mobileMenu={mobileMenu}
      {...overrides}
    />
  );
  return render(
    <MemoryRouter initialEntries={["/c/sess-1"]}>
      <QueryClientProvider client={qc}>
        <TooltipProvider>
          {ctx ? (
            <TerminalFirstContextProvider value={ctx}>{header}</TerminalFirstContextProvider>
          ) : (
            header
          )}
        </TooltipProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("ChatHeader — Chat/Terminal switcher wiring", () => {
  it("mounts the ViewModeToggle for a terminal-first session", () => {
    renderHeaderWithSession(makeTerminalFirstCtx());
    expect(
      screen.getByRole("radiogroup", { name: /switch between chat and terminal/i }),
    ).toBeInTheDocument();
  });

  it("omits the toggle for a non-terminal-first session", () => {
    renderHeaderWithSession(makeTerminalFirstCtx({ isTerminalFirst: false }));
    expect(screen.queryByRole("group", { name: /switch between chat and terminal/i })).toBeNull();
  });

  it("omits the toggle when there is no TerminalFirst context", () => {
    renderHeaderWithSession(null);
    expect(screen.queryByRole("group", { name: /switch between chat and terminal/i })).toBeNull();
  });
});

describe("ChatHeader — phone session chips", () => {
  it.each([
    ["chat view", makeTerminalFirstCtx({ view: "chat" }), false],
    ["terminal view", makeTerminalFirstCtx({ view: "terminal" }), true],
    ["shell view", makeTerminalFirstCtx({ isShellView: true }), true],
  ])("shows the chips in the header only when the composer is hidden (%s)", (_, ctx, shown) => {
    isMobileMock.mockReturnValue(true);
    renderHeaderWithSession(ctx);
    const chip = screen.queryByRole("button", { name: /^Standing approval:/ });
    if (shown) expect(chip).toBeInTheDocument();
    else expect(chip).toBeNull();
  });
});

describe("ChatHeader — the switch in the chat pane's strip", () => {
  it("renders the Chat/Terminal switch in the chat pane's spot while one is claimed", () => {
    const view = renderHeaderWithSession(makeTerminalFirstCtx());
    const header = view.container.querySelector("header")!;
    const switchIn = (root: ParentNode) => root.querySelector('[data-testid="view-mode-toggle"]');
    expect(switchIn(header)).toHaveAttribute("data-variant", "header");

    const spot = document.createElement("span");
    document.body.append(spot);
    act(() => claimChatPaneViewToggleHost("sess-1", spot));
    // The claim is module-wide: let it go even when an assertion below fails.
    onTestFinished(() => {
      releaseChatPaneViewToggleHost("sess-1", spot);
      spot.remove();
    });
    expect(switchIn(header)).toBeNull();
    expect(switchIn(spot)).toHaveAttribute("data-variant", "pane");
    // One switch, so its chord stays bound once.
    expect(
      screen.getAllByRole("radiogroup", { name: /switch between chat and terminal/i }),
    ).toHaveLength(1);

    act(() => releaseChatPaneViewToggleHost("sess-1", spot));
    expect(switchIn(header)).toHaveAttribute("data-variant", "header");
  });
});

describe("ChatHeader — warm header workspace ownership", () => {
  it.each(["sess-a", null])(
    "keeps the toolbar in the URL-owned spot %s while the header is B",
    (workspaceId) => {
      const spotA = document.createElement("span");
      const spotB = document.createElement("span");
      document.body.append(spotA, spotB);
      claimChatPaneViewToggleHost("sess-a", spotA);
      claimChatPaneViewToggleHost("sess-b", spotB);
      onTestFinished(() => {
        releaseChatPaneViewToggleHost("sess-a", spotA);
        releaseChatPaneViewToggleHost("sess-b", spotB);
        spotA.remove();
        spotB.remove();
      });
      const view = renderHeaderWithSession(makeTerminalFirstCtx(), {
        conversationId: "sess-b",
        workspaceConversationId: workspaceId,
      });
      const root = workspaceId ? spotA : view.container.querySelector("header")!;
      expect(
        root.querySelector('[role="radiogroup"][aria-label="Switch between chat and terminal"]'),
      ).not.toBeNull();
      expect(spotB).toBeEmptyDOMElement();
    },
  );
});

describe("ChatHeader — floating mobile controls", () => {
  it("adds glass to the mobile sidebar and shared action container", () => {
    isMobileMock.mockReturnValue(true);
    const onOpenSidebar = vi.fn();
    renderHeader({ sidebarOpen: false, conversationId: "conv-1", canShare: true, onOpenSidebar });

    const toggle = screen.getByRole("button", { name: "Open sidebar" });
    const menu = screen.getByRole("button", { name: "Session actions" });
    const cluster = screen.getByRole("button", { name: "Share session" }).parentElement;
    for (const button of [toggle, menu]) {
      const surface = (button.querySelector<HTMLElement>(".glass-surface") ??
        button
          .closest("[data-mobile-header-group]")
          ?.querySelector<HTMLElement>(".glass-surface"))!;
      expect(surface.parentElement).toHaveAttribute("aria-hidden", "true");
      expect(surface).toHaveClass("glass-surface--fallback");
      expect(surface).toHaveClass("[&>.glass-surface\\_\\_sheen]:opacity-0");
      expect(surface.querySelector(".glass-surface__sheen")).not.toBeNull();
      expect(surface.style.getPropertyValue("--glass-frost")).toBe("0");
      expect(surface.style.background).toBe("var(--omni-glass-background, hsl(0 0% 100% / 0%))");
      expect(surface.style.backdropFilter).toBe(
        "blur(var(--omni-glass-blur, 8px)) saturate(calc(var(--glass-saturation, 1) * 1.4)) brightness(var(--omni-glass-brightness, 1.04))",
      );
      expect(surface.querySelector('feDisplacementMap[result="dispRed"]')).toHaveAttribute(
        "scale",
        "-270",
      );
      expect(surface.style.boxShadow).toContain("inset 0 0 2px 1px rgba(212, 212, 216, 0.08)");
      expect(surface.style.boxShadow).toContain("0 2px 6px 1px rgba(17, 17, 26, 0.08)");
      expect(surface.querySelector('feGaussianBlur[in="output"]')).toHaveAttribute(
        "stdDeviation",
        "4.4",
      );
      // On a session the menu button shares the compact 36px title pill, so both read the group glass.
      expect(surface).toHaveStyle({ borderRadius: "18px" });
      expect(button).toHaveClass(
        "h-8!",
        "w-11!",
        "after:-inset-y-1.5",
        "after:inset-x-0",
        "rounded-full",
        "bg-transparent",
        "p-0",
        "shadow-none",
        "active:transform-none!",
        "[--icon-container-default:18px]",
      );
      expect(button).toHaveAttribute("data-size", "icon");
    }
    expect(cluster).not.toHaveClass("glass-surface");
    expect(cluster).toHaveClass("max-md:empty:hidden");
    fireEvent.click(toggle);
    expect(onOpenSidebar).toHaveBeenCalledWith(false);
  });

  it("shares the glass material across the sidebar and grouped session actions", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: false,
      conversationId: "conv-1",
      conversationTitle: "Greeting",
      actionConversation: {
        id: "conv-1",
        object: "conversation",
        title: "Greeting",
        created_at: 1,
        updated_at: 2,
        labels: {},
        permission_level: 3,
      },
    });

    const toggle = screen.getByRole("button", { name: "Open sidebar" });
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(trigger.parentElement).not.toHaveClass("max-md:px-1", "max-md:py-1");
    for (const button of [toggle, trigger]) {
      expect(button).toHaveClass(
        "h-8!",
        "w-11!",
        "after:-inset-y-1.5",
        "after:inset-x-0",
        "rounded-full",
      );
      expect(button).toHaveAttribute("data-size", "icon");
      expect(button).toHaveClass(
        "p-0",
        "shadow-none",
        "hover:bg-transparent",
        "aria-expanded:bg-transparent",
        "active:transform-none!",
      );
    }
    expect(screen.getByTestId("mobile-header-title")).toHaveTextContent("Greeting");
    expect(toggle.querySelector(".glass-surface")).toBeNull();
    const sidebarSurface = toggle
      .closest("[data-mobile-header-group]")!
      .querySelector<HTMLElement>(".glass-surface")!;
    expect(trigger.querySelector(".glass-surface")).toBeNull();
    const group = trigger.closest("[data-mobile-header-group]")!;
    const menuSurface = group.querySelector<HTMLElement>(".glass-surface")!;
    expect(group).toHaveClass("h-9", "rounded-[18px]");
    expect(group.querySelectorAll(".glass-surface")).toHaveLength(1);
    expect(menuSurface.className).toBe(sidebarSurface.className);
    for (const property of [
      "box-shadow",
      "backdrop-filter",
      "--glass-frost",
      "--glass-saturation",
    ]) {
      expect(menuSurface.style.getPropertyValue(property)).toBe(
        sidebarSurface.style.getPropertyValue(property),
      );
    }
    fireEvent.pointerDown(trigger, { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
  });

  it("keeps the desktop header free of mobile glass surfaces", () => {
    const view = renderHeader({ sidebarOpen: false, conversationId: "conv-1", canShare: true });
    expect(view.container.querySelector(".glass-surface")).toBeNull();
    expect(screen.getByRole("button", { name: "Open sidebar" })).toHaveClass("size-6");
  });

  it("switches between a 48px flat shell bar and 44px glass bubbles on phone, while keeping tablet in bubble mode", () => {
    isMobileMock.mockReturnValue(true);
    isPhoneMock.mockReturnValue(true);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const renderMode = (isShellView: boolean) => (
      <MemoryRouter initialEntries={["/c/sess-1"]}>
        <QueryClientProvider client={qc}>
          <TooltipProvider>
            <TerminalFirstContextProvider value={makeTerminalFirstCtx({ isShellView })}>
              <ChatHeader
                sidebarOpen={false}
                onOpenSidebar={() => {}}
                isChildSession={false}
                conversationId="sess-1"
                conversationTitle="Debug session"
                projectName={null}
                boundAgent={undefined}
                wrapperLabel={null}
                canShare={true}
                canFork={false}
                onShare={() => {}}
                onFork={() => {}}
                hasAgentInfo={false}
                onAgentInfo={() => {}}
                hasHeaderMenu={false}
                showFilesPanel={false}
                hasRailContent={false}
                rightPanelOpen={false}
                onToggleRightPanel={() => {}}
                mobileMenu={mobileMenu}
              />
            </TerminalFirstContextProvider>
          </TooltipProvider>
        </QueryClientProvider>
      </MemoryRouter>
    );

    const view = render(renderMode(false));
    const header = view.container.querySelector("header")!;
    expect(header).not.toHaveAttribute("data-phone-header-mode");
    expect(header).toHaveClass("h-11", "px-2.5", "py-1");
    expect(screen.getByRole("button", { name: "Open sidebar" })).toBeInTheDocument();
    expect(screen.queryByTestId("phone-shell-header-slot")).toBeNull();
    expect(view.container.querySelectorAll(".glass-surface").length).toBeGreaterThan(0);

    // Entering shell view flattens the header into one 48px bar with a portal slot on the left.
    view.rerender(renderMode(true));
    expect(header).toHaveAttribute("data-phone-header-mode", "shell");
    expect(header).toHaveClass("h-12", "border-b", "bg-background", "px-1.5", "py-0");
    expect(screen.getByTestId("phone-shell-header-slot")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open sidebar" })).toBeNull();
    expect(view.container.querySelector('[data-mobile-header-surface="flat"]')).toBeInTheDocument();
    expect(view.container.querySelector(".glass-surface")).toBeNull();

    // Returning to chat restores the 44px glass bubble header.
    view.rerender(renderMode(false));
    expect(header).not.toHaveAttribute("data-phone-header-mode");
    expect(header).toHaveClass("h-11", "px-2.5", "py-1");
    expect(screen.getByRole("button", { name: "Open sidebar" })).toBeInTheDocument();
    expect(screen.queryByTestId("phone-shell-header-slot")).toBeNull();
    expect(view.container.querySelectorAll(".glass-surface").length).toBeGreaterThan(0);

    // Tablet widths (isMobile=true, isPhone=false) keep the normal bubble header even in shell view.
    isPhoneMock.mockReturnValue(false);
    view.rerender(renderMode(true));
    expect(header).not.toHaveAttribute("data-phone-header-mode");
    expect(screen.queryByTestId("phone-shell-header-slot")).toBeNull();
    expect(screen.getByRole("button", { name: "Open sidebar" })).toBeInTheDocument();

    qc.clear();
  });

  it("folds the Chat/Terminal switch into the header kebab on mobile", () => {
    // The narrow mobile header can't carry the segmented track beside the "…"
    // menu, so the track is dropped and the switch rides inside the kebab.
    isMobileMock.mockReturnValue(true);
    renderHeaderWithSession(makeTerminalFirstCtx(), {
      // terminalFirst surfaces the fallback kebab even without other actions.
      mobileMenu: { ...mobileMenu, terminalFirst: true },
    });

    // The segmented track is gone on mobile.
    expect(screen.queryByTestId("view-mode-toggle")).toBeNull();

    // Opening the kebab reveals the Chat/Terminal entries.
    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), { button: 0 });
    fireEvent.click(screen.getByTestId("session-actions-menu"));
    expect(screen.getByTestId("view-mode-menu-chat")).toBeInTheDocument();
    expect(screen.getByTestId("view-mode-menu-terminal")).toBeInTheDocument();
  });

  it("keeps the fallback mobile kebab circular", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv-1",
      canShare: true,
      hasHeaderMenu: true,
    });

    expect(screen.getByTestId("session-actions-menu")).toHaveClass("rounded-full");
  });

  it("keeps the fallback menu legible over scrolling content", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv-1",
      workingDirectory: "/Users/ajay/projects/omni",
      canShare: true,
      hasHeaderMenu: true,
    });

    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), { button: 0 });
    expect(screen.getByRole("menu")).toHaveClass(
      "max-md:bg-background/70",
      "max-md:backdrop-blur-xl",
    );
    expect(screen.getByLabelText("Working directory: /Users/ajay/projects/omni")).toHaveTextContent(
      "omni",
    );
  });

  it("keeps the page touchable while the fallback menu is open on mobile", () => {
    // Modal mode's body-wide pointer-events:none leaves the menu as the only
    // touch target, so touch-target adjustment snaps outside taps onto it and
    // a phone can never dismiss the menu (see HeaderConversationMenu).
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv-1",
      canShare: true,
      hasHeaderMenu: true,
    });

    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), { button: 0 });
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(document.body.style.pointerEvents).not.toBe("none");
  });
});

describe("ChatHeader — title-adjacent conversation actions", () => {
  const conversation: Conversation = {
    id: "conv-1",
    object: "conversation",
    title: "A very long session title that must truncate before the overflow trigger",
    created_at: 1_700_000_000,
    updated_at: 1_700_000_100,
    labels: {},
    permission_level: 3,
  };

  it.each([
    { name: "landing", actionConversation: null },
    { name: "shared session", actionConversation: null, conversationId: "conv-1" },
    { name: "sub-agent", actionConversation: conversation, isChildSession: true },
    { name: "pending session", actionConversation: conversation, pending: true },
  ])("leaves the rename shortcut untouched on $name", (props) => {
    renderHeader({ sidebarOpen: true, conversationTitle: conversation.title, ...props });
    const pressed = new KeyboardEvent("keydown", {
      code: "KeyR",
      ctrlKey: true,
      altKey: true,
      cancelable: true,
    });
    window.dispatchEvent(pressed);
    expect(pressed.defaultPrevented).toBe(false);
    expect(screen.queryByRole("textbox", { name: "Session name" })).toBeNull();
  });

  it("keeps the overflow trigger immediately after a truncating title", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
    });

    const title = screen.getByText(conversation.title as string);
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(title).toHaveClass("min-w-0", "truncate");
    expect(title.parentElement).toBe(trigger.parentElement);
    expect(trigger.closest("nav.conversation-breadcrumb")).not.toHaveClass("group/breadcrumb");
    expect(title.compareDocumentPosition(trigger) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("moves the trigger out of the breadcrumb on mobile", () => {
    isMobileMock.mockReturnValue(true);
    isIOSShellMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
    });

    // The native shells hide the breadcrumb, so the kebab has to live in the
    // header's own control cluster to stay reachable.
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(trigger.closest("nav.conversation-breadcrumb")).toBeNull();
    // Rightmost control in the header's action cluster.
    expect(trigger.parentElement?.lastElementChild).toBe(trigger);
    expect(screen.queryByText(conversation.title as string)).toBeNull();
  });

  it("keeps the mobile Share / Agent info analytics on the owner-managed path", () => {
    // The owner-managed session hides the legacy Share · Agent info menu that
    // used to report these ids, so the kebab it yields to must report them.
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      canShare: true,
      hasHeaderMenu: true,
      hasAgentInfo: true,
    });

    const openKebab = () =>
      fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
        button: 0,
      });

    openKebab();
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    openKebab();
    fireEvent.click(screen.getByRole("menuitem", { name: "Agent info" }));

    expect(analytics.mock.calls.map(([event]) => event.componentId)).toEqual([
      "chat.header.mobile_share",
      "chat.header.mobile_agent_info",
    ]);
  });

  it("renders a single kebab on mobile, not one per menu", () => {
    // The legacy Share · Agent info menu must yield to the full session menu,
    // or a phone header ends up with two adjacent three-dot triggers.
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      canShare: true,
      hasHeaderMenu: true,
      hasAgentInfo: true,
    });

    expect(screen.getByRole("button", { name: "Conversation actions" })).toBeInTheDocument();
    expect(screen.queryByTestId("session-actions-menu")).toBeNull();
  });

  it("falls back to the Share · Agent info menu when the session isn't owner-managed", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: null,
      canShare: true,
      hasHeaderMenu: true,
      hasAgentInfo: true,
    });

    expect(screen.queryByRole("button", { name: "Conversation actions" })).toBeNull();
    expect(screen.getByTestId("session-actions-menu")).toBeInTheDocument();
  });

  it("keeps the desktop fallback menu limited to Fork and Find in chat", () => {
    const onFork = vi.fn();
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: null,
      canFork: true,
      hasAgentInfo: true,
      hasRailContent: true,
      showFilesPanel: true,
      onFork,
    });

    const trigger = screen.getByTestId("desktop-fork-actions-menu");
    fireEvent.pointerDown(trigger, { button: 0 });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent?.trim())).toEqual([
      "Fork",
      expect.stringContaining("Find in chat"),
    ]);
    expect(screen.queryByRole("menuitem", { name: "Agent info" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Files" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Fork" }));

    expect(onFork).toHaveBeenCalledOnce();
  });

  it.each([false, true])("disables the fallback Fork menu (mobile=%s)", (mobile) => {
    isMobileMock.mockReturnValue(mobile);
    const onFork = vi.fn();
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      actionConversation: null,
      canFork: true,
      forkDisabledReason: "Forking this sandbox session is not supported yet.",
      onFork,
    });
    fireEvent.pointerDown(
      screen.getByTestId(mobile ? "session-actions-menu" : "desktop-fork-actions-menu"),
      { button: 0 },
    );
    const fork = screen.getByRole("menuitem", { name: "Fork" });
    expect(fork).toHaveAttribute("aria-disabled", "true");
    // Both layouts carry the 44px floor, which applies only in native shells and
    // touch-primary browsers; mouse/keyboard browsers keep their dense rows.
    expect(fork).toHaveClass("mobile-touch-target");
    fireEvent.click(fork);
    fireEvent.keyDown(fork, { key: "Enter" });
    expect(onFork).not.toHaveBeenCalled();
  });

  it("folds the workspace-rail entries into the one mobile kebab", () => {
    // Previously a second `PanelRight` trigger sat beside the kebab; the rail
    // entries now ride in the same menu, so a phone has a single trigger.
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      showFilesPanel: true,
    });

    expect(screen.queryByRole("button", { name: "Open session menu" })).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });

    expect(screen.getAllByRole("menuitem").map((item) => item.textContent?.trim())).toEqual([
      "Pin",
      "Find in chat",
      "Export",
      "View instructions",
      "Worktree details",
      "Rename",
      "Mark as unread",
      "Add to project",
      "Files",
      "Archived sessions",
      "Changes",
      "Pull Requests",
      "Agents1",
      "Archive",
      "Delete this session",
    ]);
  });

  it("pins Shells to the top of the phone session menu and drops it from its old place", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      showFilesPanel: true,
      mobileMenu: { ...mobileMenu, showShellsTab: true },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    const labels = screen.getAllByRole("menuitem").map((item) => item.textContent?.trim());
    // Shells sits in the pinned group at the top, not only above Archive.
    expect(labels.slice(0, 2)).toEqual(["Shells", "Pin"]);
    expect(labels.filter((label) => label === "Shells")).toHaveLength(1);
    expect(screen.getByTestId("pin-menu-item-shells")).toHaveAttribute(
      "aria-label",
      "Unpin Shells",
    );
    // The toggle sits beside the row, so the row keeps its own name for the
    // existing by-name lookups: no "Shells Unpin Shells".
    expect(screen.getByRole("menuitem", { name: "Shells" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Unpin Shells" })).toBeInTheDocument();
  });

  it("routes a rail entry from the kebab to its drawer", () => {
    const onOpenFiles = vi.fn();
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      showFilesPanel: true,
      mobileMenu: { ...mobileMenu, onOpenFiles },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Files" }));
    expect(onOpenFiles).toHaveBeenCalled();
  });

  it("opens the Archive Library drawer from the mobile session menu", () => {
    const onOpenArchive = vi.fn();
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      mobileMenu: { ...mobileMenu, onOpenArchive },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Archived sessions" }));
    expect(onOpenArchive).toHaveBeenCalledOnce();
  });

  it("opens the Tasks drawer from the kebab, with no count of workers", () => {
    const onOpenTasks = vi.fn();
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      showFilesPanel: true,
      mobileMenu: { ...mobileMenu, showTasks: true, subagentsWorking: 2, onOpenTasks },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    const item = screen.getByTestId("mobile-tasks-action");
    // Busy sub-agents count on the Agents item; the Tasks item is just its label.
    expect(item.textContent?.trim()).toBe("Tasks");
    fireEvent.click(item);
    expect(onOpenTasks).toHaveBeenCalled();
  });

  it("opens the content-search drawer from the kebab when the feature is available", () => {
    const onOpenContentSearch = vi.fn();
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      showFilesPanel: true,
      mobileMenu: { ...mobileMenu, showContentSearch: true, onOpenContentSearch },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Content search" }));
    expect(onOpenContentSearch).toHaveBeenCalled();
  });

  it("opens the side-chats drawer from the kebab when the harness supports it", () => {
    const onOpenSideChats = vi.fn();
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      mobileMenu: { ...mobileMenu, showSideChats: true, onOpenSideChats },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Side chats" }));
    expect(onOpenSideChats).toHaveBeenCalled();
  });

  it("hides the side-chats entry for a harness without side chat", () => {
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      hasRailContent: true,
      mobileMenu: { ...mobileMenu, showSideChats: false },
    });

    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    expect(screen.queryByRole("menuitem", { name: "Side chats" })).toBeNull();
  });

  it("keeps the rail entries reachable when the session isn't owner-managed", () => {
    // No owner menu and nothing else to offer: the fallback kebab must still
    // render, or the drawers have no mobile entry point at all.
    isMobileMock.mockReturnValue(true);
    renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: null,
      hasHeaderMenu: false,
      hasRailContent: true,
      showFilesPanel: true,
    });

    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Files" })).toBeInTheDocument();
  });

  it.each(["filesPanelOpen", "contentSearchPanelOpen"] as const)(
    "drops the rail entries while a push panel owns the right side (%s)",
    (openPanel) => {
      isMobileMock.mockReturnValue(true);
      renderHeader({
        sidebarOpen: true,
        conversationId: conversation.id,
        conversationTitle: conversation.title,
        actionConversation: conversation,
        hasRailContent: true,
        showFilesPanel: true,
        mobileMenu: { ...mobileMenu, showContentSearch: true, [openPanel]: true },
      });

      fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
        button: 0,
      });
      expect(screen.queryByRole("menuitem", { name: "Files" })).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Content search" })).toBeNull();
      expect(screen.getByRole("menuitem", { name: "Pin" })).toBeInTheDocument();
    },
  );

  it("does not add a management menu to a sub-agent breadcrumb", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child-9",
      isChildSession: true,
      conversationTitle: "Parent session",
      titleLinkTo: "/c/parent-123",
      boundAgent: { id: "a1", name: "reviewer" },
    });

    expect(screen.queryByTestId("header-conversation-actions")).toBeNull();
    expect(screen.getByRole("link", { name: "Back to parent session" })).toBeInTheDocument();
    expect(screen.getByText("reviewer")).toBeInTheDocument();
  });

  it.each([false, true])(
    "omits launched-model and model-resolution chips from the header on every breakpoint (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      queryClient.setQueryData(["session", "conv-model-diff"], {
        id: "conv-model-diff",
        harness: "claude-native",
        requested: "opus",
        launched: "opus",
        running: "claude-sonnet-5-5",
        labels: {
          "omnigent.model_resolution": JSON.stringify([
            {
              setting: "explicit",
              saved: "old/x",
              model: "new/x",
              outcome: "renamed",
              host: "host-a",
            },
          ]),
        },
      } as unknown as Session);
      renderHeader({
        sidebarOpen: true,
        conversationId: "conv-model-diff",
        conversationTitle: "Model diff",
        queryClient,
      });

      expect(screen.queryByTestId("session-header-model")).toBeNull();
      expect(screen.queryByTestId("model-resolution-warning")).toBeNull();
      expect(screen.queryByRole("button", { name: "Model resolution warning" })).toBeNull();
    },
  );

  it.each([false, true])(
    "moves Find in chat into the conversation menu and dispatches omnigent:chat-find (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      const onFind = vi.fn();
      window.addEventListener("omnigent:chat-find", onFind);
      try {
        renderHeader({
          sidebarOpen: !mobile,
          conversationId: conversation.id,
          conversationTitle: conversation.title,
          actionConversation: conversation,
        });
        expect(screen.queryByRole("button", { name: "Find in chat" })).toBeNull();
        fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
          button: 0,
        });
        if (mobile) {
          expect(screen.getByTestId("pin-menu-item-find-in-chat")).toHaveAttribute(
            "aria-label",
            "Pin Find in chat",
          );
        } else {
          expect(screen.queryByTestId("pin-menu-item-find-in-chat")).toBeNull();
        }
        fireEvent.click(screen.getByRole("menuitem", { name: "Find in chat" }));
        expect(onFind).toHaveBeenCalledTimes(1);
      } finally {
        window.removeEventListener("omnigent:chat-find", onFind);
      }
    },
  );

  it("omits Go to file everywhere in the header and omits Find in chat on landing, in settings mode, and in terminal view", () => {
    const landing = renderHeader({ sidebarOpen: true, conversationId: undefined });
    expect(screen.queryByRole("button", { name: "Find in chat" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Go to file" })).toBeNull();
    landing.unmount();

    const settings = renderHeader({
      sidebarOpen: true,
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      showFilesPanel: true,
      settingsMode: true,
    });
    expect(screen.queryByRole("button", { name: "Find in chat" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Go to file" })).toBeNull();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    expect(screen.queryByRole("menuitem", { name: "Find in chat" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Go to file" })).toBeNull();
    settings.unmount();

    renderHeaderWithSession(makeTerminalFirstCtx({ view: "terminal" }), {
      conversationId: conversation.id,
      conversationTitle: conversation.title,
      actionConversation: conversation,
      showFilesPanel: true,
    });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
      button: 0,
    });
    expect(screen.queryByRole("menuitem", { name: "Find in chat" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Go to file" })).toBeNull();
  });

  it.each([false, true])(
    "omits Go to file from the conversation menu even when files are available (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      renderHeader({
        sidebarOpen: !mobile,
        conversationId: conversation.id,
        conversationTitle: conversation.title,
        actionConversation: conversation,
        showFilesPanel: true,
      });
      expect(screen.queryByRole("button", { name: "Go to file" })).toBeNull();
      fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
        button: 0,
      });
      expect(screen.queryByRole("menuitem", { name: "Go to file" })).toBeNull();
      expect(screen.queryByTestId("pin-menu-item-file-finder")).toBeNull();
    },
  );

  it("exposes Find in chat (and not Go to file) in the fallback mobile menu when not owner-managed", () => {
    isMobileMock.mockReturnValue(true);
    const onFind = vi.fn();
    window.addEventListener("omnigent:chat-find", onFind);
    try {
      renderHeader({
        sidebarOpen: false,
        conversationId: "conv-fallback-search",
        conversationTitle: "Shared session",
        actionConversation: null,
        hasHeaderMenu: false,
        hasRailContent: false,
        showFilesPanel: true,
      });
      expect(screen.queryByRole("button", { name: "Go to file" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Find in chat" })).toBeNull();

      const trigger = screen.getByTestId("session-actions-menu");
      fireEvent.pointerDown(trigger, { button: 0 });
      expect(screen.queryByRole("menuitem", { name: "Go to file" })).toBeNull();
      fireEvent.click(screen.getByRole("menuitem", { name: "Find in chat" }));
      expect(onFind).toHaveBeenCalledTimes(1);
      const findEvent = onFind.mock.calls[0]?.[0] as
        CustomEvent<{ returnFocusTo?: HTMLElement | null }> | undefined;
      expect(findEvent?.detail.returnFocusTo).toBe(trigger);
    } finally {
      window.removeEventListener("omnigent:chat-find", onFind);
    }
  });

  it("exposes Find in chat (and not Go to file) in the desktop fallback menu even when Fork is unavailable", () => {
    isMobileMock.mockReturnValue(false);
    isPhoneMock.mockReturnValue(false);
    const onFind = vi.fn();
    window.addEventListener("omnigent:chat-find", onFind);
    try {
      renderHeader({
        sidebarOpen: true,
        conversationId: "conv-shared-desktop",
        conversationTitle: "Shared desktop session",
        actionConversation: null,
        canFork: false,
        showFilesPanel: true,
      });
      expect(screen.queryByRole("button", { name: "Go to file" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Find in chat" })).toBeNull();

      const trigger = screen.getByTestId("desktop-fork-actions-menu");
      fireEvent.pointerDown(trigger, { button: 0 });
      expect(screen.queryByRole("menuitem", { name: "Fork" })).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Go to file" })).toBeNull();
      fireEvent.click(screen.getByRole("menuitem", { name: "Find in chat" }));
      expect(onFind).toHaveBeenCalledTimes(1);
      const findEvent = onFind.mock.calls[0]?.[0] as
        CustomEvent<{ returnFocusTo?: HTMLElement | null }> | undefined;
      expect(findEvent?.detail.returnFocusTo).toBe(trigger);
    } finally {
      window.removeEventListener("omnigent:chat-find", onFind);
    }
  });
});

describe("ChatHeader — UI feature overrides", () => {
  const serverInfo = {
    ...SERVER_INFO_OFFLINE_FALLBACK,
    features: { quick_pick_palette: true, canvas: false, session_overview: true },
  };

  it("hides the warning with no effective overrides", () => {
    renderHeader({ sidebarOpen: true, serverInfo });
    expect(screen.queryByRole("button", { name: /UI feature flags overridden/ })).toBeNull();
  });

  it.each([false, true])("names overrides and opens the picker (mobile: %s)", async (mobile) => {
    isMobileMock.mockReturnValue(mobile);
    expect(writeUiFeatureOverride("canvas", false)).toBe(true);
    expect(writeUiFeatureOverride("session_overview", false)).toBe(true);
    resetUiFeatureOverridesForTests();
    renderHeader({ sidebarOpen: true, serverInfo });
    const label = "UI feature flags overridden: Canvas Off, Session cost sidebar Off";
    const button = screen.getByRole("button", { name: label });
    expect(button).toHaveClass("text-warning");
    fireEvent.pointerMove(button, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent(label);
    fireEvent.click(button);
    expect(useFeatureFlagsPickerStore.getState().open).toBe(true);
  });

  it.each<Record<string, boolean>>([
    { quick_pick_palette: false, canvas: false },
    { quick_pick_palette: true },
  ])("hides stored decisions when the gate is disabled or flags are unreported", (features) => {
    expect(writeUiFeatureOverride("canvas", true)).toBe(true);
    resetUiFeatureOverridesForTests();
    renderHeader({
      sidebarOpen: true,
      serverInfo: { ...serverInfo, features },
    });
    expect(screen.queryByRole("button", { name: /UI feature flags overridden/ })).toBeNull();
  });
});

describe("ChatHeader — right panel toggle beside a sidebar that collapses itself", () => {
  const toggle = (name: string) => screen.queryByRole("button", { name });

  it("hides while the sidebar is open, so its own Collapse button is the only one", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv_floating",
      rightPanelOpen: true,
      rightPanelCollapsesItself: true,
    });
    expect(toggle("Collapse right panel")).toBeNull();
    expect(toggle("Expand right panel")).toBeNull();
    // Nothing sits in the corner, so the header keeps its usual end padding.
    expect(document.querySelector("header")).not.toHaveAttribute("data-corner-toggle");
  });

  it("shows Expand right panel while the sidebar is collapsed", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv_floating",
      rightPanelOpen: false,
      rightPanelCollapsesItself: true,
    });
    expect(toggle("Expand right panel")).not.toBeNull();
    // The row ends where the open sidebar's Collapse button sits, so the toggle keeps its spot.
    expect(document.querySelector("header")).toHaveAttribute("data-corner-toggle");
  });

  it("keeps Collapse right panel when the sidebar has no corner button of its own", () => {
    renderHeader({ sidebarOpen: true, conversationId: "conv_floating", rightPanelOpen: true });
    expect(toggle("Collapse right panel")).not.toBeNull();
  });
});

describe("ChatHeader — web annotations moved into session actions menu", () => {
  const annotationServerInfo = {
    ...SERVER_INFO_OFFLINE_FALLBACK,
    browser_annotations_available: true,
  };
  const ownerConversation: Conversation = {
    id: "conv_ann",
    object: "conversation",
    title: "Annotation session",
    created_at: 1,
    updated_at: 1,
    status: "idle",
    labels: {},
    permission_level: 3,
    runner_id: null,
    host_id: "h1",
    workspace: "/opt/work/example",
  };

  it.each([false, true])(
    "moves Receive web annotations out of the header into the owner menu (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      renderHeader({
        sidebarOpen: true,
        serverInfo: annotationServerInfo,
        conversationId: ownerConversation.id,
        conversationTitle: ownerConversation.title,
        actionConversation: ownerConversation,
      });

      const header = document.querySelector("header")!;
      expect(header.querySelector('button[aria-label="Receive web annotations"]')).toBeNull();
      expect(header.querySelector('button[aria-label="Receiving web annotations"]')).toBeNull();

      fireEvent.pointerDown(screen.getByTestId("header-conversation-actions"), { button: 0 });
      expect(screen.getByTestId("header-receive-annotations")).toBeInTheDocument();
      expect(screen.getByTestId("receive-annotations-state")).toBeInTheDocument();
    },
  );

  it.each([false, true])(
    "exposes Receive web annotations in the non-owner fallback menu (mobile=%s)",
    (mobile) => {
      isMobileMock.mockReturnValue(mobile);
      renderHeader({
        sidebarOpen: true,
        serverInfo: annotationServerInfo,
        conversationId: ownerConversation.id,
        conversationTitle: ownerConversation.title,
        actionConversation: null,
      });

      fireEvent.pointerDown(
        screen.getByTestId(mobile ? "session-actions-menu" : "desktop-fork-actions-menu"),
        { button: 0 },
      );
      expect(screen.getByTestId("fallback-receive-annotations")).toBeInTheDocument();
    },
  );
});

describe("ChatHeader — single-row header container rules", () => {
  it("keeps the header and breadcrumb strictly single-row with priority compression", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "conv_single",
      conversationTitle: "Very long session title that must truncate instead of wrapping",
      projectName: "Payments",
      canShare: true,
    });

    const header = document.querySelector("header")!;
    expect(header.className).toContain("@container/chat-header");
    expect(header.className).toContain("flex-nowrap");

    const nav = screen.getByRole("navigation", { name: "Conversation" });
    expect(nav.className).toContain("flex-nowrap");
    expect(nav.className).not.toContain("flex-wrap");

    const leftSlot = nav.parentElement!;
    expect(leftSlot.className).toContain("flex-1");
    expect(leftSlot.className).toContain("@container/header-left");

    const shareButton = screen.getByRole("button", { name: "Share session" });
    expect(shareButton).toHaveAttribute("title", "Share session");
    expect(shareButton.textContent).toBe("Share");
    const shareLabel = screen.getByText("Share");
    expect(shareLabel.className).toContain("@max-[560px]/chat-header:hidden!");
  });

  it("keeps child placement chips inline without forcing a second row on narrow layouts", () => {
    renderHeader({
      sidebarOpen: true,
      conversationId: "child_single",
      isChildSession: true,
      conversationTitle: "Parent session title",
      titleLinkTo: "/c/parent_single",
      childSession: {
        id: "child_single",
        title: "worker:single",
        agent_name: "researcher",
        host_id: "h1",
        labels: {},
      },
      childCwd: "/opt/work/example/project",
    });

    const nav = screen.getByRole("navigation", { name: "Conversation" });
    expect(nav.className).toContain("flex-nowrap");
    expect(nav.className).not.toContain("flex-wrap");

    const chip = screen.getByTestId("breadcrumb-child-placement");
    expect(chip.className).not.toContain("max-md:basis-full");
    expect(chip.className).not.toContain("md:ml-auto");
    expect(chip.className).toContain("@max-[380px]/header-left:hidden!");
  });
});
