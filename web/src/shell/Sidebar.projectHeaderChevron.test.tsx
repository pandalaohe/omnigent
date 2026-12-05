import { renderSidebar as renderSidebarAt } from "@/test/sidebarTestHelpers";
import { useLocation } from "react-router-dom";
import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { PROJECT_KANBAN_BOARD_STORAGE_KEY } from "@/lib/projectKanbanPreferences";
import { basenamedRouting } from "@/lib/routing";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
// Project names select the new-session target. A separate, always-visible
// chevron expands the project without changing that selection. The Projects
// group itself retains its existing hover-revealed trailing chevron.

import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useProjects: () => ({ data: [{ id: "p_my", name: "My Project" }] }),
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { type Conversation, useConversations } from "@/hooks/useConversations";

const useConvMock = vi.mocked(useConversations);

function mockConversations(conversations: Conversation[]) {
  const withData = conversationPage(conversations);
  useConvMock.mockImplementation(() => withData);
}

function renderSidebar(initialEntry = "/") {
  return renderSidebarAt({ route: initialEntry });
}

/** The <button> header for a section/folder, found by its accessible name. */
function headerButton(name: string): HTMLElement {
  return screen.getByRole("button", { name });
}

/** SVG elements expose `className` as an SVGAnimatedString, not a string;
 *  read the raw class attribute instead. */
function classOf(el: Element): string {
  return el.getAttribute("class") ?? "";
}

beforeEach(() => {
  localStorage.clear();
  mockConversations([]);
});

afterEach(() => {
  cleanup();
  document.querySelector("[data-native-browser-view]")?.remove();
  vi.unstubAllGlobals();
  vi.clearAllTimers();
  vi.useRealTimers();
  delete window.__OMNIGENT_BASE_PATH__;
  window.history.replaceState({}, "", "/");
});

describe("project folder header icon/chevron", () => {
  it("keeps the target's folder icon visible beside the independent toggle", () => {
    renderSidebar();
    const header = headerButton("Use My Project for new sessions");

    // Project folders are real rows, not muted section labels: use the shared
    // text-ui compact treatment with 8px insets/gap and foreground text.
    expect(header).toHaveClass(
      "sidebar-row",
      "h-auto",
      "min-h-0",
      "gap-2",
      "rounded-[var(--radius-otto-button)]",
      "pl-8",
      "py-1.5",
      "md:py-1",
      "sidebar-compact-text",
      "text-foreground",
    );
    // Project names sit heavier than the regular-weight session rows below.
    expect(within(header).getByText("My Project")).toHaveClass("font-medium");

    const folder = header.querySelector(".lucide-folder") as HTMLElement;
    expect(folder).not.toBeNull();
    expect(folder).toHaveClass("text-muted-foreground");

    // Hovering the target must not hide its icon: the chevron has its own button.
    const folderWrapper = folder.parentElement as HTMLElement;
    expect(classOf(folderWrapper)).not.toMatch(/opacity-0/);
    expect(header.querySelector(".lucide-chevron-right")).toBeNull();
    expect(header.contains(headerButton("My Project"))).toBe(false);
  });

  it("keeps the independent project chevron visible without hover", () => {
    renderSidebar();
    const header = headerButton("My Project");

    const chevrons = Array.from(header.querySelectorAll(".lucide-chevron-right"));
    expect(chevrons).toHaveLength(1);
    const trailing = chevrons.find((c) => !classOf(c).includes("absolute")) as HTMLElement;
    expect(trailing).toBeTruthy();
    expect(classOf(trailing)).not.toMatch(/hidden|opacity-0/);
    expect(classOf(trailing)).not.toMatch(/md:group-hover:opacity-100/);
  });

  it("lists a highlighted ghost row under the project for a project-scoped composer", () => {
    renderSidebar("/?project=My%20Project");

    const header = headerButton("Use My Project for new sessions");
    expect(header).toHaveAttribute("aria-pressed", "true");
    const ghost = within(header.closest("section")!).getByRole("link", { name: /^New session$/ });
    expect(ghost).toHaveAttribute("href", "/?project=My%20Project");
    expect(ghost).toHaveClass(
      "bg-[var(--sidebar-active)]",
      "text-[var(--sidebar-active-foreground)]",
    );

    const newSession = screen.getByTestId("new-chat-button");
    expect(newSession).not.toHaveClass("bg-[var(--sidebar-active)]");
    expect(newSession.querySelector("svg")).toHaveClass("text-muted-foreground");
  });

  it("shows a left-aligned empty-project message and new-session action", () => {
    renderSidebar();
    fireEvent.click(headerButton("My Project"));

    const action = screen
      .getAllByRole("link", { name: "new session" })
      .find((link) => link.getAttribute("href") === "/?project=My%20Project")!;
    const empty = action.closest(".sidebar-row")!;
    expect(empty.parentElement).toHaveClass("pl-6");
    expect(empty).toHaveClass(
      "sidebar-row",
      "sidebar-compact-text",
      "h-auto",
      "min-h-0",
      "w-full",
      "px-2",
      "py-1.5",
      "md:py-1",
      "justify-center",
      "rounded-[var(--radius-otto-button)]",
      "text-left",
      "text-muted-foreground",
    );
    expect(empty).not.toHaveClass(
      "ml-8",
      "mr-2",
      "border",
      "border-dashed",
      "items-center",
      "text-center",
      "px-0",
      "pb-2",
      "md:pb-2",
    );
    const message = empty.querySelector("p")!;
    expect(message).not.toHaveClass("text-ui");
    const body = message.querySelector("span")!;
    expect(body).not.toHaveClass("text-ui");
    expect(body).toHaveTextContent("No sessions. Start a new session.");
    expect(body).toContainElement(action);
    expect(message).toContainElement(action);
    expect(within(empty as HTMLElement).getByRole("link", { name: "new session" })).toBe(action);
    expect(action).toHaveAttribute("href", "/?project=My%20Project");
    expect(action).toHaveClass("text-primary", "hover:underline");
    expect(action).not.toHaveAttribute("data-slot", "button");
    expect(action.querySelector("svg")).toBeNull();
  });

  it("leaves iconless section headers with a hover-revealed trailing chevron and no swap", () => {
    renderSidebar();
    // The "Projects" group header carries no leading icon.
    const header = headerButton("Projects");

    // The parent section label uses the settings-scaled subtitle tier.
    expect(header).toHaveClass("gap-1", "pl-2", "text-sm", "font-normal");
    expect(header).not.toHaveClass("font-medium", "uppercase");

    expect(header.querySelector(".lucide-folder")).toBeNull();

    const chevrons = Array.from(header.querySelectorAll(".lucide-chevron-right"));
    // Exactly one chevron (no in-slot swap), and it is the classic
    // desktop-hover-revealed trailing caret — not mobile-only.
    expect(chevrons).toHaveLength(1);
    const [chevron] = chevrons;
    expect(classOf(chevron)).not.toMatch(/\babsolute\b/);
    expect(classOf(chevron)).not.toMatch(/md:hidden/);
    expect(classOf(chevron)).toMatch(/md:group-hover:opacity-100/);
  });
});

it("opens the project home from the row and expands or collapses it only from the chevron", () => {
  localStorage.clear();
  renderSidebarAt({ features: { project_kanban: true } });
  const header = headerButton("Open My Project board");
  const chevron = headerButton("My Project");
  expect(chevron).toHaveAttribute("aria-expanded", "false");

  fireEvent.click(header);
  expect(chevron).toHaveAttribute("aria-expanded", "false");
  expect(header).toHaveAttribute("aria-current", "page");
  expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");

  fireEvent.click(chevron);
  expect(chevron).toHaveAttribute("aria-expanded", "true");
  expect(
    within(header.closest("section")!).queryByRole("link", { name: /^New session$/ }),
  ).toBeNull();
  fireEvent.click(header);
  expect(chevron).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(chevron);
  expect(chevron).toHaveAttribute("aria-expanded", "false");
  expect(header).toHaveAttribute("aria-current", "page");
});

it("keeps the project target and its collapse toggle when the board is turned off in Settings", () => {
  localStorage.clear();
  localStorage.setItem(PROJECT_KANBAN_BOARD_STORAGE_KEY, "false");
  renderSidebarAt({ features: { project_kanban: true } });
  const header = headerButton("Use My Project for new sessions");
  const chevron = headerButton("My Project");

  fireEvent.click(header);
  expect(header).toHaveAttribute("aria-pressed", "true");
  expect(header).not.toHaveAttribute("aria-current");
  expect(chevron).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(chevron);
  expect(chevron).toHaveAttribute("aria-expanded", "true");
  localStorage.clear();
});

it("opens New project without toggling the Projects header", () => {
  renderSidebar();
  const projects = headerButton("Projects");
  const expanded = projects.getAttribute("aria-expanded");
  fireEvent.click(projects);
  expect(projects.getAttribute("aria-expanded")).not.toBe(expanded);
  const afterToggle = projects.getAttribute("aria-expanded");
  fireEvent.click(screen.getByRole("button", { name: "New project" }));
  expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
  expect(projects.getAttribute("aria-expanded")).toBe(afterToggle);
});

function NavigationPath() {
  return <span data-testid="navigation-path">{useLocation().pathname}</span>;
}

function renderBrowserSidebar(path = "/c/conv_a", basePath = "", embedPath = "") {
  localStorage.clear();
  window.__OMNIGENT_BASE_PATH__ = basePath;
  window.history.replaceState({}, "", `${basePath}${embedPath}${path}`);
  mockConversations([conversation("conv_a"), conversation("conv_b")]);
  const acknowledgements: (() => void)[] = [];
  const browserSetActive = vi.fn((id: string | null) =>
    id === null
      ? new Promise((resolve) => {
          acknowledgements.push(() => resolve({ ok: true }));
        })
      : Promise.resolve({ ok: true }),
  );
  vi.stubGlobal("omnigentDesktop", { browserSetActive });
  const browserView = document.createElement("div");
  browserView.dataset.nativeBrowserView = "conv_a";
  document.body.append(browserView);
  const sidebar = renderSidebarAt({
    browserHistory: true,
    routing: embedPath ? basenamedRouting(embedPath) : undefined,
    features: { project_kanban: true },
    children: <NavigationPath />,
  });
  return { browserSetActive, acknowledgements, browserView, sidebar };
}

it.each([
  ["session", () => screen.getByText("conv_b"), "/c/conv_b"],
  ["project", () => headerButton("Open My Project board"), "/projects/My%20Project"],
  ["nav", () => screen.getByRole("link", { name: "Inbox" }), "/inbox"],
  ["removed", () => screen.getByText("conv_b"), null],
] as const)(
  "defers the sidebar %s click until native detach acknowledges",
  async (kind, getTarget, expectedPath) => {
    const { browserSetActive, acknowledgements } = renderBrowserSidebar();
    const target = getTarget();
    const clicked = vi.fn();
    target.addEventListener("click", clicked);
    await act(async () => fireEvent.click(target, { detail: 1 }));
    expect(browserSetActive).toHaveBeenCalledWith(null);
    expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
    expect(target.closest("a,button")).toHaveAttribute("data-browser-pending");
    if (kind === "removed") target.remove();
    await act(async () => acknowledgements[0]());
    if (kind === "removed") {
      expect(clicked).not.toHaveBeenCalled();
      expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
      expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
      return;
    }
    expect(clicked).toHaveBeenCalledOnce();
    expect(clicked.mock.calls[0][0].target).toBe(target);
    expect(clicked.mock.calls[0][0].detail).toBe(1);
    expect(browserSetActive).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("navigation-path")).toHaveTextContent(expectedPath!);
  },
);

it("restores a canceled source click, ignores superseded clicks, and caps the latest wait", async () => {
  const { browserSetActive, acknowledgements } = renderBrowserSidebar();
  vi.useFakeTimers();
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  await act(async () => fireEvent.click(screen.getByText("conv_a")));
  expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  await act(async () => fireEvent.click(screen.getByRole("link", { name: "Inbox" })));
  await act(async () => {
    acknowledgements[0]();
    acknowledgements[1]();
  });
  await act(async () => vi.advanceTimersByTimeAsync(1999));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/inbox");
});

it("restores the browser when a replayed project header does not navigate", async () => {
  const { browserSetActive, acknowledgements } = renderBrowserSidebar("/projects/My%20Project/");
  await act(async () => fireEvent.click(headerButton("Open My Project board")));
  expect(browserSetActive).toHaveBeenCalledWith(null);
  await act(async () => acknowledgements[0]());
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/projects/My%20Project/");
  expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
});

it("restores the browser when a replayed session click is prevented", async () => {
  const { browserSetActive, acknowledgements } = renderBrowserSidebar();
  const target = screen.getByText("conv_b");
  target.addEventListener("click", (event) => event.preventDefault());
  await act(async () => fireEvent.click(target));
  await act(async () => acknowledgements[0]());
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
  expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
});

it.each([
  ["/canvas/c/conv_a", true],
  ["/c/conv_b", false],
])("restores only the owning browser when the path changes to %s", async (path, restores) => {
  const { browserSetActive, acknowledgements } = renderBrowserSidebar();
  const target = screen.getByText("conv_b");
  const clicked = vi.fn();
  target.addEventListener("click", clicked);
  await act(async () => fireEvent.click(target));
  window.history.replaceState({}, "", path);
  await act(async () => acknowledgements[0]());
  expect(clicked).not.toHaveBeenCalled();
  expect(browserSetActive).toHaveBeenCalledTimes(restores ? 2 : 1);
  if (restores) expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
});

it("restores the still-mounted browser when the sidebar unmounts during a pending click", async () => {
  const { browserSetActive, acknowledgements, sidebar } = renderBrowserSidebar();
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  sidebar.unmount();
  await act(async () => acknowledgements[0]());
  expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
});

it("does not restore a browser that unmounted during a pending click", async () => {
  const { browserSetActive, acknowledgements, browserView } = renderBrowserSidebar();
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  browserView.remove();
  await act(async () => acknowledgements[0]());
  expect(browserSetActive).toHaveBeenCalledTimes(1);
});

it.each([
  ["/proxy", ""],
  ["", "/mount"],
  ["/proxy", "/mount"],
])("recognizes same-path project headers and anchors under %s%s", async (basePath, embedPath) => {
  const { browserSetActive } = renderBrowserSidebar("/projects/My%20Project", basePath, embedPath);
  await act(async () => fireEvent.click(headerButton("My Project")));
  expect(browserSetActive).not.toHaveBeenCalled();
  window.history.replaceState({}, "", `${basePath}${embedPath}/c/conv_a`);
  await act(async () => fireEvent.click(screen.getByText("conv_a")));
  expect(browserSetActive).not.toHaveBeenCalled();
});

it("leaves web navigation synchronous without the native bridge", () => {
  const { browserSetActive } = renderBrowserSidebar();
  vi.stubGlobal("omnigentDesktop", undefined);
  fireEvent.click(screen.getByRole("link", { name: "Inbox" }));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/inbox");
  expect(browserSetActive).not.toHaveBeenCalled();
});
