import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as fileContentModule from "@/hooks/useFileContent";
import {
  LARGE_TEXT_MAX_RETAINED_BYTES,
  LARGE_TEXT_TAIL_BYTES,
  type LargeTextFirstScreen,
} from "./largeTextHelpers";
import { LargeTextViewer } from "./LargeTextViewer";

let stubScrollOffset = 0;

// Stub @tanstack/react-virtual so jsdom (zero-height layout) still renders
// visible virtual rows without mocking any viewer logic.
vi.mock("@tanstack/react-virtual", () => ({
  useVirtualizer: ({ count, estimateSize }: { count: number; estimateSize: () => number }) => {
    const size = estimateSize();
    const visibleCount = Math.min(count, 40);
    return {
      get scrollOffset() {
        return stubScrollOffset;
      },
      getTotalSize: () => count * size,
      getVirtualItems: () =>
        Array.from({ length: visibleCount }, (_, index) => ({
          key: index,
          index,
          start: index * size,
          size,
        })),
      scrollToIndex: vi.fn(),
      measure: vi.fn(),
      measureElement: vi.fn(),
    };
  },
}));

const fetchRangeMock = vi.fn();

vi.mock("@/hooks/useFileContent", async (importOriginal) => {
  const actual = await importOriginal<typeof fileContentModule>();
  return {
    ...actual,
    fetchLargeTextByteRange: (...args: unknown[]) => fetchRangeMock(...args),
  };
});

const enc = new TextEncoder();

function makeSource(overrides: Partial<LargeTextFirstScreen> = {}): LargeTextFirstScreen {
  const initialText = "2026-11-29 INFO boot started\n2026-11-29 ERROR worker crashed\n";
  return {
    url: "/v1/sessions/s1/resources/environments/default/filesystem/app.log?download=true&wake=false",
    totalBytes: 50 * 1024 * 1024,
    initialText,
    initialEndsWithNewline: true,
    nextByteOffset: enc.encode(initialText).byteLength,
    etag: '"etag-50m"',
    ...overrides,
  };
}

describe("LargeTextViewer", () => {
  beforeEach(() => {
    stubScrollOffset = 0;
    fetchRangeMock.mockReset();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("renders the first-screen lines immediately with Read-only badge, byte counts, and editor handoff", () => {
    const onOpenInEditor = vi.fn();
    render(
      <LargeTextViewer
        path="app.log"
        source={makeSource()}
        onOpenInEditor={onOpenInEditor}
        onReload={vi.fn()}
      />,
    );

    expect(screen.getByTestId("large-text-viewer")).toHaveAttribute("data-view-mode", "head");
    expect(screen.getByText("Read-only")).toBeInTheDocument();
    expect(screen.getByText(/\/ 50 MB/)).toBeInTheDocument();
    expect(screen.getByText("2026-11-29 INFO boot started")).toBeInTheDocument();
    expect(screen.getByText("2026-11-29 ERROR worker crashed")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Open in editor/i }));
    expect(onOpenInEditor).toHaveBeenCalledTimes(1);
  });

  it("shows Edit button when file is editable within the 10 MiB cap and supports Wrap toggle", () => {
    const onToggleWrap = vi.fn();
    render(
      <LargeTextViewer
        path="small-big.log"
        source={makeSource({ totalBytes: 512 * 1024 })}
        wrapLines={false}
        onToggleWrap={onToggleWrap}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: /^Edit$/ })).toBeInTheDocument();
    const wrapBtn = screen.getByRole("button", { name: /Wrap/i });
    expect(wrapBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(wrapBtn);
    expect(onToggleWrap).toHaveBeenCalledTimes(1);
  });

  it("joins a long logical line across chunks into one numbered row and matches Find across the join", async () => {
    const chunk1Text = "very-long-prefix-";
    const chunk2Bytes = enc.encode("joined-suffix\nsecond-line\n");
    fetchRangeMock.mockResolvedValueOnce({
      status: "ok",
      bytes: chunk2Bytes,
      start: chunk1Text.length,
      end: chunk1Text.length + chunk2Bytes.byteLength - 1,
      totalBytes: 1024 * 1024,
      etag: '"etag-long"',
    });

    render(
      <LargeTextViewer
        path="single-line.log"
        source={makeSource({
          totalBytes: 1024 * 1024,
          initialText: chunk1Text,
          initialEndsWithNewline: false,
          nextByteOffset: chunk1Text.length,
          etag: '"etag-long"',
        })}
        searchOpen
        setSearchOpen={vi.fn()}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Load more$/i }));
    await waitFor(() => {
      expect(screen.getByText("very-long-prefix-joined-suffix")).toBeInTheDocument();
    });
    expect(screen.getByText("second-line")).toBeInTheDocument();
    expect(screen.getByText("2 lines")).toBeInTheDocument();

    const input = screen.getByPlaceholderText("Find in loaded lines…");
    fireEvent.change(input, { target: { value: "prefix-joined" } });
    expect(screen.getByText("1 / 1")).toBeInTheDocument();
  });

  it("jumps to the tail via O(1) 64 KiB Range, retries failed Tail as Tail, and returns to Top", async () => {
    const tailBytes = enc.encode(
      "cut-line\n2026-11-29 INFO tail line A\n2026-11-29 FATAL tail end\n",
    );
    const total = 50 * 1024 * 1024;
    fetchRangeMock.mockRejectedValueOnce(new Error("502 Bad Gateway")).mockResolvedValueOnce({
      status: "ok",
      bytes: tailBytes,
      start: total - 64 * 1024,
      end: total - 1,
      totalBytes: total,
      etag: '"etag-50m"',
    });

    render(
      <LargeTextViewer
        path="app.log"
        source={makeSource({ totalBytes: total })}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Tail$/i }));
    await waitFor(() => {
      expect(screen.getByText(/502 Bad Gateway/)).toBeInTheDocument();
    });
    expect(fetchRangeMock).toHaveBeenCalledTimes(1);

    // Retry must re-run Tail (not loadMoreHead!).
    fireEvent.click(screen.getByRole("button", { name: /^Retry$/i }));
    await waitFor(() => {
      expect(screen.getByText("2026-11-29 FATAL tail end")).toBeInTheDocument();
    });
    expect(fetchRangeMock).toHaveBeenCalledTimes(2);
    expect(fetchRangeMock).toHaveBeenLastCalledWith(
      expect.any(String),
      total - 64 * 1024,
      total - 1,
      expect.objectContaining({ etag: '"etag-50m"', expectedTotalBytes: total }),
    );
    expect(screen.getByTestId("large-text-viewer")).toHaveAttribute("data-view-mode", "tail");

    fireEvent.click(screen.getByRole("button", { name: /^Top$/i }));
    expect(screen.getByTestId("large-text-viewer")).toHaveAttribute("data-view-mode", "head");
    expect(screen.getByText("2026-11-29 INFO boot started")).toBeInTheDocument();
  });

  it("keeps the stale banner active across Reload until a replacement source revision arrives", async () => {
    fetchRangeMock.mockResolvedValueOnce({ status: "stale" });
    let resolveReload!: () => void;
    const onReload = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveReload = resolve;
        }),
    );

    const { rerender } = render(
      <LargeTextViewer
        path="app.log"
        source={makeSource()}
        onOpenInEditor={vi.fn()}
        onReload={onReload}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Load more$/i }));
    await waitFor(() => {
      expect(screen.getByText("File changed on disk.")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Reload$/i }));
    expect(onReload).toHaveBeenCalledTimes(1);
    // Stale banner must remain visible while reload is pending and even if
    // reload resolves without installing a new source.
    expect(screen.getByText("File changed on disk.")).toBeInTheDocument();
    await act(async () => {
      resolveReload();
    });
    expect(screen.getByText("File changed on disk.")).toBeInTheDocument();

    // Only when a fresh revision arrives does the stale banner clear.
    rerender(
      <LargeTextViewer
        path="app.log"
        source={makeSource({ etag: '"etag-50m-v2"', initialText: "fresh line 1\n" })}
        onOpenInEditor={vi.fn()}
        onReload={onReload}
      />,
    );
    expect(screen.queryByText("File changed on disk.")).toBeNull();
    expect(screen.getByText("fresh line 1")).toBeInTheDocument();
  });

  it("enforces the strict 4 MiB combined Head+Tail retained ceiling and auto-loads on single jump to bottom", async () => {
    const headBudget = LARGE_TEXT_MAX_RETAINED_BYTES - LARGE_TEXT_TAIL_BYTES;
    const nearCap = headBudget - 100;
    const tailPiece = enc.encode("x".repeat(99) + "\n");
    fetchRangeMock.mockResolvedValueOnce({
      status: "ok",
      bytes: tailPiece,
      start: nearCap,
      end: headBudget - 1,
      totalBytes: 50 * 1024 * 1024,
      etag: '"etag-cap"',
    });

    render(
      <LargeTextViewer
        path="huge.log"
        source={makeSource({
          totalBytes: 50 * 1024 * 1024,
          nextByteOffset: nearCap,
          etag: '"etag-cap"',
        })}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );

    // Single scroll jump to the bottom triggers loadMoreHead using DOM scroll geometry.
    const scroller = screen.getByTestId("large-text-scroller");
    Object.defineProperty(scroller, "scrollHeight", { value: 2000, configurable: true });
    Object.defineProperty(scroller, "clientHeight", { value: 400, configurable: true });
    Object.defineProperty(scroller, "scrollTop", { value: 1600, configurable: true });
    fireEvent.scroll(scroller);

    await waitFor(() => {
      expect(screen.getByText(/Preview capped at 3\.9 MB/i)).toBeInTheDocument();
    });
    // Clamped to remaining 100 bytes within the combined 4 MiB Head+Tail budget.
    expect(fetchRangeMock).toHaveBeenCalledWith(
      expect.any(String),
      nearCap,
      headBudget - 1,
      expect.objectContaining({ etag: '"etag-cap"', expectedTotalBytes: 50 * 1024 * 1024 }),
    );
    expect(screen.queryByRole("button", { name: /^Load more$/i })).toBeNull();
  });

  it("navigates Find matches and clears stale query when closed externally", () => {
    const { rerender } = render(
      <LargeTextViewer
        path="app.log"
        source={makeSource({ initialText: "ERROR one\nINFO ok\nERROR two\n" })}
        searchOpen
        setSearchOpen={vi.fn()}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText("Find in loaded lines…");
    fireEvent.change(input, { target: { value: "ERROR" } });
    expect(screen.getByText("1 / 2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Next match" }));
    expect(screen.getByText("2 / 2")).toBeInTheDocument();

    // Changing the query resets the match index to 1 / N.
    fireEvent.change(input, { target: { value: "INFO" } });
    expect(screen.getByText("1 / 1")).toBeInTheDocument();

    // Closing search externally clears query highlights cleanly.
    rerender(
      <LargeTextViewer
        path="app.log"
        source={makeSource({ initialText: "ERROR one\nINFO ok\nERROR two\n" })}
        searchOpen={false}
        setSearchOpen={vi.fn()}
        onOpenInEditor={vi.fn()}
        onReload={vi.fn()}
      />,
    );
    expect(document.querySelectorAll("mark").length).toBe(0);
  });

  it("recovers scroll position after DOM reparenting resets scrollTop to 0 and syncs Top", async () => {
    const callbacks: ResizeObserverCallback[] = [];
    const OriginalResizeObserver = globalThis.ResizeObserver;
    class StubResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        callbacks.push(cb);
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    globalThis.ResizeObserver = StubResizeObserver as unknown as typeof ResizeObserver;

    const tailLines = Array.from({ length: 200 }, (_, i) => `tail-line-${i + 1}`).join("\n") + "\n";
    fetchRangeMock.mockResolvedValue({
      status: "ok",
      bytes: new TextEncoder().encode(tailLines),
      start: 1_000_000 - tailLines.length,
      end: 999_999,
      totalBytes: 1_000_000,
      etag: '"v1"',
    });

    try {
      render(
        <LargeTextViewer
          path="app.log"
          source={makeSource({
            initialText: "first-line-marker\nline 2\n",
            nextByteOffset: 25,
            totalBytes: 1_000_000,
          })}
          onOpenInEditor={vi.fn()}
          onReload={vi.fn()}
        />,
      );

      fireEvent.click(screen.getByRole("button", { name: "Tail" }));
      await waitFor(() => expect(screen.getByText(/Tail/)).toBeInTheDocument());

      const scroller = screen.getByTestId("large-text-scroller");
      Object.defineProperty(scroller, "clientHeight", { value: 400, configurable: true });
      Object.defineProperty(scroller, "scrollHeight", { value: 4000, configurable: true });
      // Simulate scrolling near the bottom of tail, then DOM reparent resetting scrollTop to 0.
      stubScrollOffset = 3200;
      scroller.scrollTop = 0;

      for (const cb of callbacks) {
        cb([], {} as ResizeObserver);
      }
      expect(scroller.scrollTop).toBe(3200);

      // Returning to Top dispatches a scroll sync even if scrollTop is already 0.
      scroller.scrollTop = 0;
      const scrollSpy = vi.fn();
      scroller.addEventListener("scroll", scrollSpy);
      fireEvent.click(screen.getByRole("button", { name: "Top" }));
      expect(scrollSpy).toHaveBeenCalled();
      await waitFor(() => expect(screen.getByText("first-line-marker")).toBeInTheDocument());
    } finally {
      globalThis.ResizeObserver = OriginalResizeObserver;
    }
  });
});
