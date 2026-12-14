import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar as renderSidebarAt } from "@/test/sidebarTestHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));

import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";

import type { Conversation } from "@/hooks/useConversations";
import type * as IdentityModule from "@/lib/identity";
import type { SidebarLayout } from "@/lib/sidebarLayout";
import { EXPANDED_PROJECT_SECTIONS_STORAGE_KEY } from "@/shell/sidebarNav";

const mocks = vi.hoisted(() => ({
  isMobile: true,
  projects: [
    { id: "p_alpha", name: "Alpha", icon: null },
    { id: "p_beta", name: "Beta", icon: null },
  ] as { id: string | null; name: string; icon?: string | null }[],
  folderRows: new Map<string, Conversation[]>(),
  pinned: [] as Conversation[],
  order: {
    sort_mode: "manual" as "alphabetical" | "manual",
    ordered_project_ids: ["p_alpha", "p_beta"],
  },
  fetchMock: vi.fn(),
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [] }),
}));

vi.mock(import("@/hooks/useIsMobileViewport"), async (importOriginal) => ({
  ...(await importOriginal()),
  useIsMobileViewport: () => mocks.isMobile,
}));

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return { ...actual, authenticatedFetch: mocks.fetchMock };
});

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useProjects: () => ({ data: mocks.projects }),
    usePinnedConversations: () => ({
      data: { conversations: mocks.pinned, filterHonored: true },
      isSuccess: true,
    }),
    useProjectSessions: (name: string) => {
      const rows = mocks.folderRows.get(name) ?? [];
      return {
        data: {
          pages: [{ data: rows, first_id: null, last_id: null, has_more: false }],
          pageParams: [undefined],
        },
        isLoading: false,
        isError: false,
        isFetching: false,
        hasNextPage: false,
        isFetchingNextPage: false,
        fetchNextPage: vi.fn(),
        refetch: vi.fn(),
      };
    },
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { useConversations } from "@/hooks/useConversations";

const useConversationsMock = vi.mocked(useConversations);

const LAYOUT_STORAGE_KEY = "omnigent:sidebar-layout";
const SECTION_BASE = 100;
const SECTION_BAND = 200;
const HEADER_ROW = 40;

const CAPPED_LAYOUT: SidebarLayout = {
  version: 1,
  sections: [
    { id: "default-favorites", kind: "favorites", name: "Pinned", maxRows: 3, items: [] },
    { id: "default-other-projects", kind: "other_projects", name: "Projects", maxRows: 4 },
    { id: "default-other-sessions", kind: "other_sessions", name: "Sessions", maxRows: null },
  ],
};

function stubSectionRects() {
  return vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (
    this: Element,
  ) {
    if (this.tagName === "NAV") return new DOMRect(0, 0, 334, 5000);
    const sections = [...document.querySelectorAll("[data-section-id]")];
    const sectionIndex = sections.indexOf(this);
    if (sectionIndex >= 0) {
      return new DOMRect(0, SECTION_BASE + sectionIndex * SECTION_BAND, 300, SECTION_BAND - 40);
    }
    const section = this.closest("[data-section-id]");
    if (section !== null && this.matches('button[aria-roledescription="sortable"]')) {
      const sectionHeaders = [
        ...section.querySelectorAll('button[aria-roledescription="sortable"]'),
      ];
      const headerIndex = sectionHeaders.indexOf(this);
      const index = sections.indexOf(section);
      return new DOMRect(
        0,
        SECTION_BASE + index * SECTION_BAND + 10 + headerIndex * HEADER_ROW,
        280,
        HEADER_ROW - 10,
      );
    }
    return new DOMRect(0, 0, 0, 0);
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return Response.json(body, { status });
}

function headerButton(name: string): HTMLElement {
  return screen.getByRole("button", { name });
}

function centerOf(el: HTMLElement): { clientX: number; clientY: number } {
  const rect = el.getBoundingClientRect();
  return { clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2 };
}

function touchPayload(clientX: number, clientY: number) {
  const touch = { identifier: 0, clientX, clientY };
  return { touches: [touch], changedTouches: [touch] };
}

beforeEach(() => {
  localStorage.clear();
  mocks.isMobile = true;
  mocks.projects = [
    { id: "p_alpha", name: "Alpha", icon: null },
    { id: "p_beta", name: "Beta", icon: null },
  ];
  mocks.folderRows = new Map([["Beta", [conversation("b_1", { project_id: "p_beta" })]]]);
  mocks.pinned = [conversation("pin_a", { labels: { "omnigent.pinned": "1000" } })];
  mocks.fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/v1/projects/order")) return jsonResponse(mocks.order, 200);
    return jsonResponse({}, 404);
  });
  useConversationsMock.mockReturnValue(
    conversationPage([
      conversation("pin_a", { labels: { "omnigent.pinned": "1000" }, updated_at: 3 }),
      conversation("b_1", { project_id: "p_beta", updated_at: 2 }),
      conversation("plain_1", { updated_at: 1 }),
    ]),
  );
});

afterEach(async () => {
  fireEvent.mouseUp(document);
  fireEvent.touchEnd(document);
  cleanup();
  if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(60);
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("Sidebar mobile density, unified scroll, and touch drag", () => {
  it("drops maxRows section scroll clipping on mobile while preserving it on desktop", () => {
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(CAPPED_LAYOUT));

    mocks.isMobile = true;
    const { unmount } = renderSidebarAt({ route: "/" });
    const mobileBodies = screen.getAllByTestId("sidebar-section-body");
    expect(mobileBodies.length).toBeGreaterThan(0);
    for (const body of mobileBodies) {
      expect(body).not.toHaveClass("overflow-y-auto");
      expect(body.style.maxHeight).toBe("");
    }
    unmount();

    mocks.isMobile = false;
    renderSidebarAt({ route: "/" });
    const projectsBody = screen
      .getByText("Projects")
      .closest("[data-section-id]")!
      .querySelector<HTMLElement>('[data-testid="sidebar-section-body"]')!;
    expect(projectsBody).toHaveClass("overflow-y-auto");
    expect(projectsBody.style.maxHeight).toBe(`${4 * 29}px`);
  });

  it("keeps an expanded empty project to one compact row on mobile and exposes new-session action", () => {
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Alpha", "Beta"]));
    mocks.isMobile = true;
    renderSidebarAt({ route: "/" });

    const alphaSection = screen.getByText("Alpha").closest("section")!;
    const alphaBody = alphaSection.querySelector<HTMLElement>(
      '[data-testid="sidebar-section-body"]',
    )!;
    expect(alphaBody).toHaveClass("max-md:hidden");

    const alphaChevron = screen.getByRole("button", { name: "Alpha" });
    expect(alphaChevron).toHaveClass("max-md:hidden");

    const alphaNewSession = alphaSection.querySelector<HTMLElement>(
      '[data-testid="project-new-session"]',
    )!;
    expect(alphaNewSession).toHaveClass("flex");
    expect(alphaNewSession).not.toHaveClass("hidden");

    const betaSection = screen.getByText("Beta").closest("section")!;
    const betaBody = betaSection.querySelector<HTMLElement>(
      '[data-testid="sidebar-section-body"]',
    )!;
    expect(betaBody).not.toHaveClass("max-md:hidden");
    expect(screen.getByRole("button", { name: "Beta" })).not.toHaveClass("max-md:hidden");
  });

  it("does not start a section drag on a quick touch swipe", async () => {
    vi.useFakeTimers();
    stubSectionRects();
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(CAPPED_LAYOUT));
    renderSidebarAt({ route: "/" });

    const projectsHeader = headerButton("Projects");
    const start = centerOf(projectsHeader);
    fireEvent.touchStart(projectsHeader, touchPayload(start.clientX, start.clientY));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(40);
      fireEvent.touchMove(projectsHeader, touchPayload(start.clientX, start.clientY - 24));
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(screen.queryByTestId("section-order-insertion")).toBeNull();
    expect(document.body.querySelector('[class*="max-w-[16rem]"]')).toBeNull();
    fireEvent.touchEnd(projectsHeader, touchPayload(start.clientX, start.clientY - 24));

    const layout = JSON.parse(localStorage.getItem(LAYOUT_STORAGE_KEY)!) as SidebarLayout;
    expect(layout.sections.map((s) => s.id)).toEqual([
      "default-favorites",
      "default-other-projects",
      "default-other-sessions",
    ]);
  });

  it("drags the whole section on touch hold with vertical-only transform when moved horizontally", async () => {
    vi.useFakeTimers();
    stubSectionRects();
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(CAPPED_LAYOUT));
    renderSidebarAt({ route: "/" });

    const projectsHeader = headerButton("Projects");
    const start = centerOf(projectsHeader);
    const pinnedWrapper = document.querySelector<HTMLElement>(
      '[data-section-id="default-favorites"]',
    )!;
    const pinnedBodyPoint = centerOf(pinnedWrapper);

    fireEvent.touchStart(projectsHeader, touchPayload(start.clientX, start.clientY));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(280);
    });
    await act(async () => {
      fireEvent.touchMove(
        projectsHeader,
        touchPayload(start.clientX + 80, pinnedBodyPoint.clientY),
      );
    });

    const overlayCard = document.body.querySelector<HTMLElement>('[class*="max-w-[16rem]"]');
    expect(overlayCard).not.toBeNull();
    expect(overlayCard).toHaveTextContent("Projects");
    // Vertical axis modifier locks horizontal movement to x = 0px even with dx = +80px.
    const overlayWrapper = overlayCard!.parentElement!;
    expect(overlayWrapper.style.transform).toMatch(
      /^translate3d\(0px,\s*-?\d+(?:\.\d+)?px,\s*0(?:px)?\)/,
    );
    expect(overlayWrapper.style.transform).not.toMatch(/^translate3d\(0px,\s*0px,/);
    expect(screen.queryByTestId("section-order-insertion")).not.toBeNull();

    await act(async () => {
      fireEvent.touchEnd(projectsHeader, touchPayload(start.clientX + 80, pinnedBodyPoint.clientY));
    });

    const layout = JSON.parse(localStorage.getItem(LAYOUT_STORAGE_KEY)!) as SidebarLayout;
    expect(layout.sections.map((s) => s.id)).toEqual([
      "default-other-projects",
      "default-favorites",
      "default-other-sessions",
    ]);
  });

  it("hides Max height menu on mobile while keeping it on desktop", async () => {
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(CAPPED_LAYOUT));

    mocks.isMobile = true;
    const { unmount } = renderSidebarAt({ route: "/" });
    const mobileSection = document.querySelector<HTMLElement>(
      '[data-section-id="default-other-projects"]',
    )!;
    fireEvent.pointerDown(within(mobileSection).getByTestId("section-options"), { button: 0 });
    expect(await screen.findByText("Projects section options")).toBeInTheDocument();
    expect(screen.queryByTestId("section-max-height")).toBeNull();
    unmount();

    mocks.isMobile = false;
    renderSidebarAt({ route: "/" });
    const desktopSection = document.querySelector<HTMLElement>(
      '[data-section-id="default-other-projects"]',
    )!;
    fireEvent.pointerDown(within(desktopSection).getByTestId("section-options"), { button: 0 });
    expect(await screen.findByText("Projects section options")).toBeInTheDocument();
    expect(screen.getByTestId("section-max-height")).toBeInTheDocument();
  });

  it("bubbles touchstart to document from session rows and section headers", () => {
    renderSidebarAt({ route: "/" });
    const spy = vi.fn();
    document.addEventListener("touchstart", spy);
    try {
      const sessionRow = document.querySelector<HTMLElement>("li[data-sidebar-session-id]")!;
      expect(sessionRow).not.toBeNull();
      const rowPoint = centerOf(sessionRow);
      fireEvent.touchStart(sessionRow, touchPayload(rowPoint.clientX, rowPoint.clientY));

      const projectsHeader = headerButton("Projects");
      const headerPoint = centerOf(projectsHeader);
      fireEvent.touchStart(projectsHeader, touchPayload(headerPoint.clientX, headerPoint.clientY));

      expect(spy).toHaveBeenCalledTimes(2);
    } finally {
      document.removeEventListener("touchstart", spy);
    }
  });

  it("preserves horizontal drag transform on desktop", async () => {
    mocks.isMobile = false;
    stubSectionRects();
    localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(CAPPED_LAYOUT));
    renderSidebarAt({ route: "/" });

    const projectsHeader = headerButton("Projects");
    const start = centerOf(projectsHeader);
    await act(async () => {
      fireEvent.mouseDown(projectsHeader, {
        button: 0,
        clientX: start.clientX,
        clientY: start.clientY,
      });
      fireEvent.mouseMove(document, {
        clientX: start.clientX,
        clientY: start.clientY - 10,
      });
    });
    await act(async () => {
      fireEvent.mouseMove(document, {
        clientX: start.clientX + 80,
        clientY: start.clientY - 40,
      });
    });

    const overlayCard = document.body.querySelector<HTMLElement>('[class*="max-w-[16rem]"]');
    expect(overlayCard).not.toBeNull();
    const overlayWrapper = overlayCard!.parentElement!;
    expect(overlayWrapper.style.transform).toMatch(
      /^translate3d\([1-9]\d*(?:\.\d+)?px,\s*-\d+(?:\.\d+)?px,\s*0(?:px)?\)/,
    );

    await act(async () => {
      fireEvent.mouseUp(document);
    });
  });
});
