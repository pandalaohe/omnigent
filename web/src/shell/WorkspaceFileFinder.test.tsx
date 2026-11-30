import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { requestFileFinder, requestTextSearch } from "@/store/fileFinder";
import { WorkspaceFileFinder } from "./WorkspaceFileFinder";

const { isMobileMock, authenticatedFetchMock } = vi.hoisted(() => ({
  isMobileMock: vi.fn(() => false),
  authenticatedFetchMock: vi.fn(),
}));

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => isMobileMock(),
}));

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => true,
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => authenticatedFetchMock(...args),
}));

function makeIndexResponse(
  paths: string[],
  extra: { total?: number; has_more?: boolean; truncated?: boolean } = {},
) {
  return new Response(
    JSON.stringify({
      object: "list",
      data: paths.map((path) => ({ path })),
      total: extra.total ?? paths.length,
      has_more: extra.has_more ?? false,
      truncated: extra.truncated ?? false,
      source: "rg",
    }),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );
}

function renderFinder(props: Partial<React.ComponentProps<typeof WorkspaceFileFinder>> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const openFile = props.openFile ?? vi.fn();
  const result = render(
    <QueryClientProvider client={queryClient}>
      <WorkspaceFileFinder
        sessionId="conv_test"
        available={true}
        openFile={openFile}
        isMac={true}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { ...result, openFile };
}

beforeEach(() => {
  isMobileMock.mockReturnValue(false);
  window.sessionStorage.clear();
  authenticatedFetchMock.mockReset();
  authenticatedFetchMock.mockImplementation(() =>
    Promise.resolve(
      makeIndexResponse([
        "README.md",
        "web/src/components/chat/ChatFindBar.tsx",
        "web/src/shell/AppShell.tsx",
        "omnigent/workspace_file_index.py",
      ]),
    ),
  );
});

afterEach(() => {
  cleanup();
});

describe("WorkspaceFileFinder", () => {
  it("opens on Cmd+P (preventing print dialog), fuzzy-matches, and opens with path:line jump", async () => {
    const { openFile } = renderFinder({ isMac: true });

    const keyEvent = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      cancelable: true,
      bubbles: true,
    });
    act(() => {
      window.dispatchEvent(keyEvent);
    });
    expect(keyEvent.defaultPrevented).toBe(true);

    const input = await screen.findByTestId("file-finder-input");
    await waitFor(() => {
      expect(screen.getByText("ChatFindBar.tsx")).toBeInTheDocument();
    });

    fireEvent.change(input, { target: { value: "cfbar:123" } });
    expect(screen.getByTestId("file-finder-line-badge")).toHaveTextContent("Line 123");

    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => {
      expect(openFile).toHaveBeenCalledWith("web/src/components/chat/ChatFindBar.tsx", {
        line: 123,
      });
    });
  });

  it("opens on Ctrl+P on Windows/Linux and yields to focused xterm terminals", async () => {
    renderFinder({ isMac: false });

    // Inside a focused xterm terminal, Ctrl+P stays with PTY history.
    const xterm = document.createElement("div");
    xterm.className = "xterm";
    const termInput = document.createElement("textarea");
    xterm.appendChild(termInput);
    document.body.appendChild(xterm);
    termInput.focus();

    const termEvent = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      ctrlKey: true,
      cancelable: true,
      bubbles: true,
    });
    act(() => {
      window.dispatchEvent(termEvent);
    });
    expect(termEvent.defaultPrevented).toBe(false);
    expect(screen.queryByTestId("file-finder-input")).not.toBeInTheDocument();

    // Outside xterm, Ctrl+P opens the finder and prevents browser Print.
    termInput.blur();
    xterm.remove();
    const appEvent = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      ctrlKey: true,
      cancelable: true,
      bubbles: true,
    });
    act(() => {
      window.dispatchEvent(appEvent);
    });
    expect(appEvent.defaultPrevented).toBe(true);
    expect(await screen.findByTestId("file-finder-input")).toBeInTheDocument();
  });

  it("does not intercept Cmd+F (preserves 26FND-003 find-in-chat) or Cmd+Alt+P (Pin)", () => {
    renderFinder({ isMac: true });

    const cmdF = new KeyboardEvent("keydown", {
      key: "f",
      code: "KeyF",
      metaKey: true,
      cancelable: true,
      bubbles: true,
    });
    const cmdAltP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      altKey: true,
      cancelable: true,
      bubbles: true,
    });
    act(() => {
      window.dispatchEvent(cmdF);
      window.dispatchEvent(cmdAltP);
    });
    expect(cmdF.defaultPrevented).toBe(false);
    expect(cmdAltP.defaultPrevented).toBe(false);
    expect(screen.queryByTestId("file-finder-input")).not.toBeInTheDocument();
  });

  it("renders a mobile search sheet with explicit Close button when opened via requestFileFinder", async () => {
    isMobileMock.mockReturnValue(true);
    renderFinder({ isMac: true });

    act(() => {
      expect(requestFileFinder("conv_test")).toBe(true);
    });

    expect(await screen.findByTestId("file-finder-input")).toBeInTheDocument();
    const closeButton = screen.getByRole("button", { name: "Close file finder" });
    expect(closeButton).toBeInTheDocument();

    fireEvent.click(closeButton);
    await waitFor(() => {
      expect(screen.queryByTestId("file-finder-input")).not.toBeInTheDocument();
    });
  });

  it("prevents browser Print on Cmd+P even outside a session with files", () => {
    renderFinder({ sessionId: null, available: false, isMac: true });
    const event = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      cancelable: true,
      bubbles: true,
    });
    act(() => {
      window.dispatchEvent(event);
    });
    expect(event.defaultPrevented).toBe(true);
    expect(screen.queryByTestId("file-finder-input")).not.toBeInTheDocument();
  });

  it("supports :line jump in the currently selected file", async () => {
    const { openFile } = renderFinder({
      selectedFilePath: "web/src/shell/AppShell.tsx",
    });

    act(() => {
      requestFileFinder("conv_test");
    });

    const input = await screen.findByTestId("file-finder-input");
    fireEvent.change(input, { target: { value: ":42" } });
    expect(screen.getByText(/Go to line 42 in AppShell\.tsx/i)).toBeInTheDocument();

    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => {
      expect(openFile).toHaveBeenCalledWith("web/src/shell/AppShell.tsx", { line: 42 });
    });
  });

  it("routes requestTextSearch to onTextSearch instead of dropping it", () => {
    const onTextSearch = vi.fn();
    renderFinder({ onTextSearch });

    act(() => {
      expect(requestTextSearch("conv_test")).toBe(true);
    });
    expect(onTextSearch).toHaveBeenCalledTimes(1);
  });

  it("surfaces a typed error banner when /files-index returns malformed JSON", async () => {
    authenticatedFetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ object: "list", data: [{ path: 123 }] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    renderFinder();

    act(() => {
      requestFileFinder("conv_test");
    });
    expect(await screen.findByText("Failed to load workspace file index.")).toBeInTheDocument();
  });

  it("restores focus to returnFocusTo when dismissed after opening from a menu", async () => {
    renderFinder();
    const trigger = document.createElement("button");
    trigger.textContent = "Conversation actions";
    document.body.appendChild(trigger);
    try {
      act(() => {
        requestFileFinder("conv_test", { returnFocusTo: trigger });
      });

      const input = await screen.findByTestId("file-finder-input");
      expect(input).toHaveFocus();

      fireEvent.keyDown(input, { key: "Escape" });
      await waitFor(() => {
        expect(screen.queryByTestId("file-finder-input")).not.toBeInTheDocument();
      });
      expect(trigger).toHaveFocus();
    } finally {
      trigger.remove();
    }
  });
});
