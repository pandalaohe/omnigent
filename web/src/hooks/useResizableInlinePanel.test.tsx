import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PanelKind } from "@/lib/panelKind";
import {
  readPanelKindWidth,
  readPanelSizePreference,
  resetInlinePanelWidths,
  writePanelKindWidth,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { writeWidenWorkspaceForContent } from "@/lib/workspacePanelPreferences";
import {
  type InlinePanelContent,
  RESIZE_HANDLE_TITLE,
  resetWidthStoreForTesting,
  useResizableInlinePanel,
} from "./useResizableInlinePanel";

const SESSION = "conv_test";
const originalInnerWidth = window.innerWidth;

function setInnerWidth(px: number): void {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: px });
}

function nudge(
  result: { current: ReturnType<typeof useResizableInlinePanel> },
  key: "ArrowLeft" | "ArrowRight" = "ArrowLeft",
): number {
  act(() =>
    result.current.handleProps.onKeyDown({
      key,
      preventDefault: () => {},
    } as React.KeyboardEvent),
  );
  return result.current.panelWidth;
}

function dragTo(
  result: { current: ReturnType<typeof useResizableInlinePanel> },
  clientX: number,
): void {
  act(() =>
    result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
  );
  act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX })));
  act(() => window.dispatchEvent(new MouseEvent("mouseup")));
}

function makeContent(
  kind: PanelKind | null,
  overrides: Partial<InlinePanelContent> = {},
): InlinePanelContent {
  const ownerId = overrides.ownerId ?? SESSION;
  const itemId =
    overrides.itemId !== undefined ? overrides.itemId : kind ? `${ownerId}:tab:${kind}` : null;
  const openItemIds = overrides.openItemIds ?? (itemId ? [itemId] : []);
  return {
    ownerId,
    kind,
    itemId,
    openItemIds,
    fitWidth: overrides.fitWidth ?? null,
    onRefit: overrides.onRefit,
  };
}

beforeEach(() => {
  setInnerWidth(2000);
});

afterEach(() => {
  localStorage.clear();
  resetWidthStoreForTesting();
  setInnerWidth(originalInnerWidth);
});

describe("useResizableInlinePanel no-kind / legacy fallback", () => {
  it("persists explicit keyboard resize into inlinePanelWidthPx when no kind is reported", () => {
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION));

    expect(nudge(result)).toBe(620);
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(620);

    unmount();
    resetWidthStoreForTesting();
    const restored = renderHook(() => useResizableInlinePanel(SESSION));
    expect(restored.result.current.panelWidth).toBe(620);
    restored.unmount();
  });

  it("migrates an existing per-session width into the device preference once", () => {
    writeSessionWorkspaceState(SESSION, { widthPx: 680 });
    resetWidthStoreForTesting();

    const first = renderHook(() => useResizableInlinePanel(SESSION));
    expect(first.result.current.panelWidth).toBe(680);
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(680);
    first.unmount();

    const second = renderHook(() => useResizableInlinePanel("conv_other_root"));
    expect(second.result.current.panelWidth).toBe(680);
    second.unmount();
  });

  it("re-derives on resize: clamps down on shrink, springs back on widen", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    expect(nudge(result)).toBe(620);

    setInnerWidth(700);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(212);
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(620);

    setInnerWidth(2000);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(620);
  });

  it("gives widthInWiderWindow for legacy desktop shells", () => {
    const { result } = renderHook(() => useResizableInlinePanel(SESSION));
    setInnerWidth(900);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.widthInWiderWindow()).toBe(506);

    expect(nudge(result)).toBe(412);
    setInnerWidth(1000);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.widthInWiderWindow()).toBe(412);
  });

  it("keeps Canvas floor 380 and preferredContentWidth for GridWorkspace", () => {
    setInnerWidth(1440);
    const { result, rerender } = renderHook(
      ({ reserved }) =>
        useResizableInlinePanel(
          SESSION,
          makeContent("files"),
          undefined,
          reserved,
          true,
          380,
          true,
        ),
      { initialProps: { reserved: 0 } },
    );
    // In Canvas mode CminEff = H (380), not the 600 default chat minimum.
    const preferred = nudge(result);
    rerender({ reserved: 750 });
    expect(result.current.panelWidth).toBe(302);
    expect(result.current.preferredContentWidth).toBe(preferred + 380 + 8);
    expect(readPanelKindWidth("files")).toBe(preferred);
    rerender({ reserved: 0 });
    expect(result.current.panelWidth).toBe(preferred);
  });
});

describe("useResizableInlinePanel per-kind widths and D4 state machine", () => {
  it("remembers each kind independently and falls back to legacy family keys", () => {
    writePanelSizePreference("inlinePanelWidthPx", 500);
    writePanelSizePreference("inlinePanelWideWidthPx", 820);
    writePanelSizePreference("inlinePanelBrowserWidthPx", 1040);
    resetWidthStoreForTesting();

    const { result, rerender } = renderHook(
      ({ content }) => useResizableInlinePanel(SESSION, content, undefined, 320),
      { initialProps: { content: makeContent("subagents") } },
    );

    // Falls back to inlinePanelWidthPx (500).
    expect(result.current.panelWidth).toBe(500);
    // Drag Agents to 700: writes only subagents kind width.
    dragTo(result, 2000 - 700);
    expect(result.current.panelWidth).toBe(700);
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(readPanelKindWidth("files")).toBeNull();
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(500);

    // Switch to Files: still gets fallback 500, then drag to 800.
    rerender({ content: makeContent("files") });
    expect(result.current.panelWidth).toBe(500);
    dragTo(result, 2000 - 800);
    expect(result.current.panelWidth).toBe(800);
    expect(readPanelKindWidth("files")).toBe(800);
    expect(readPanelKindWidth("subagents")).toBe(700);

    // Document family falls back to inlinePanelWideWidthPx (820); browser to inlinePanelBrowserWidthPx (1040).
    rerender({ content: makeContent("file", { itemId: `${SESSION}:file:README.md` }) });
    expect(result.current.panelWidth).toBe(820);
    rerender({ content: makeContent("browser", { itemId: "browser-tab:conv_test:b1" }) });
    expect(result.current.panelWidth).toBe(1040);

    // Return to Agents -> 700; Files -> 800.
    rerender({ content: makeContent("subagents") });
    expect(result.current.panelWidth).toBe(700);
    rerender({ content: makeContent("files") });
    expect(result.current.panelWidth).toBe(800);
  });

  it("enforces Cmin on automatic sizing, lets manual drags reach H, and never inverts when A < H", () => {
    setInnerWidth(1600);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 800);
    writePanelKindWidth("files", 900);
    resetWidthStoreForTesting();

    // A = 1600 - 320 - 8 = 1272. A - Cmin = 472. Auto clamps desired 900 -> 472.
    const { result, rerender } = renderHook(
      ({ content, minWidth }) => useResizableInlinePanel(SESSION, content, minWidth, 320),
      {
        initialProps: { content: makeContent("files"), minWidth: undefined as number | undefined },
      },
    );
    expect(result.current.panelWidth).toBe(472);

    // Manual drag can push past Cmin down to H (480): maxManual = 1272 - 480 = 792.
    dragTo(result, 0);
    expect(result.current.panelWidth).toBe(792);

    // Double-click returns to auto (472, respecting Cmin).
    act(() => result.current.handleProps.onDoubleClick());
    expect(result.current.panelWidth).toBe(472);

    // Comments floor (720) beats smaller desired width (500) in auto mode.
    setInnerWidth(2000);
    act(() => window.dispatchEvent(new Event("resize")));
    writePanelKindWidth("file", 500);
    rerender({
      content: makeContent("file", { itemId: `${SESSION}:file:a.ts` }),
      minWidth: 720,
    });
    expect(result.current.panelWidth).toBe(720);

    // When A < H (viewport 700, sidebar 320 -> A = 372 < 480), panel yields to 0 without inverting.
    setInnerWidth(700);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(0);
  });

  it("recomputes auto widths on window resize and only re-clamps manual widths", () => {
    setInnerWidth(1440);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 600);
    writePanelKindWidth("subagents", 700);
    resetWidthStoreForTesting();

    // A = 1440 - 320 - 8 = 1112; A - Cmin = 512 < 700 -> auto clamps to 512.
    const { result } = renderHook(() =>
      useResizableInlinePanel(SESSION, makeContent("subagents"), undefined, 320),
    );
    expect(result.current.panelWidth).toBe(512);

    // Growing window to 1800 lets auto expand back to 700.
    setInnerWidth(1800);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(700);

    // Drag to 900 (manual). Shrink to 1440 -> clamps to A - H = 632 (not A - Cmin = 512).
    dragTo(result, 1800 - 900);
    expect(result.current.panelWidth).toBe(900);
    setInnerWidth(1440);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(632);

    // Grow back to 1800 -> manual restores 900.
    setInnerWidth(1800);
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current.panelWidth).toBe(900);
  });

  it("holds drags on fitted items for that open item only without writing the kind, and double-click re-fits", () => {
    const onRefit = vi.fn();
    const pdfA = `${SESSION}:file:a.pdf`;
    const pdfB = `${SESSION}:file:b.pdf`;
    const { result, rerender } = renderHook(
      ({ content }) => useResizableInlinePanel(SESSION, content, undefined, 320),
      {
        initialProps: {
          content: makeContent("pdf", {
            itemId: pdfA,
            openItemIds: [pdfA, pdfB],
            fitWidth: 841,
            onRefit,
          }),
        },
      },
    );

    expect(result.current.panelWidth).toBe(841);
    expect(result.current.handleProps.title).toBe(RESIZE_HANDLE_TITLE);

    // Drag fitted PDF to 1000: holds for pdfA, does NOT persist pdf kind width.
    dragTo(result, 2000 - 1000);
    expect(result.current.panelWidth).toBe(1000);
    expect(readPanelKindWidth("pdf")).toBeNull();

    // Switch to pdfB (unfitted, fitWidth null): uses fallback, NOT 1000.
    rerender({
      content: makeContent("pdf", {
        itemId: pdfB,
        openItemIds: [pdfA, pdfB],
        fitWidth: null,
        onRefit,
      }),
    });
    expect(result.current.panelWidth).toBe(840);

    // Switch back to pdfA (still open): restores manual 1000.
    rerender({
      content: makeContent("pdf", {
        itemId: pdfA,
        openItemIds: [pdfA, pdfB],
        fitWidth: 841,
        onRefit,
      }),
    });
    expect(result.current.panelWidth).toBe(1000);

    // Double-click returns pdfA to auto (841) and calls onRefit.
    act(() => result.current.handleProps.onDoubleClick());
    expect(result.current.panelWidth).toBe(841);
    expect(onRefit).toHaveBeenCalledTimes(1);
  });

  it("prunes closed items only for the active owner so session switches keep other sessions' items", () => {
    const itemA = "conv_a:file:report.html";
    const itemB = "conv_b:file:other.html";
    const { result, rerender } = renderHook(
      ({ sessionId, content }) => useResizableInlinePanel(sessionId, content, undefined, 320),
      {
        initialProps: {
          sessionId: "conv_a",
          content: makeContent("html", {
            ownerId: "conv_a",
            itemId: itemA,
            openItemIds: [itemA],
            fitWidth: 960,
          }),
        },
      },
    );

    dragTo(result, 2000 - 700);
    expect(result.current.panelWidth).toBe(700);

    // Switch to conv_b: conv_a's open item must NOT be pruned.
    // At 2000px with 320px sidebar and 600px chat min, available - Cmin = 1072,
    // so conv_b's 1096 fit clamps to 1072.
    rerender({
      sessionId: "conv_b",
      content: makeContent("html", {
        ownerId: "conv_b",
        itemId: itemB,
        openItemIds: [itemB],
        fitWidth: 1096,
      }),
    });
    expect(result.current.panelWidth).toBe(1072);

    // Switch back to conv_a: manual 700 is preserved.
    rerender({
      sessionId: "conv_a",
      content: makeContent("html", {
        ownerId: "conv_a",
        itemId: itemA,
        openItemIds: [itemA],
        fitWidth: 960,
      }),
    });
    expect(result.current.panelWidth).toBe(700);

    // Close itemA (missing from openItemIds for conv_a), then reopen it: starts auto (960) again.
    rerender({
      sessionId: "conv_a",
      content: makeContent("files", {
        ownerId: "conv_a",
        itemId: "conv_a:tab:files",
        openItemIds: ["conv_a:tab:files"],
      }),
    });
    rerender({
      sessionId: "conv_a",
      content: makeContent("html", {
        ownerId: "conv_a",
        itemId: itemA,
        openItemIds: [itemA],
        fitWidth: 960,
      }),
    });
    expect(result.current.panelWidth).toBe(960);
  });

  it("computes windowNeed as R + G + Cpref + max(desired, Pmin) and falls back when widen is off", () => {
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 900);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    writePanelKindWidth("subagents", 700);
    resetWidthStoreForTesting();

    const { result, rerender } = renderHook(
      ({ content, minWidth }) => useResizableInlinePanel(SESSION, content, minWidth, 320),
      {
        initialProps: {
          content: makeContent("subagents"),
          minWidth: undefined as number | undefined,
        },
      },
    );
    // 320 + 8 + 1200 + max(700, 240) = 2228
    expect(result.current.windowNeed).toBe(2228);

    // Comments open (Pmin = 720 > 700): 320 + 8 + 1200 + 720 = 2248
    rerender({ content: makeContent("subagents"), minWidth: 720 });
    expect(result.current.windowNeed).toBe(2248);

    // Turning widen off falls back to single normal width (inlinePanelWidthPx) and writes it on drag.
    act(() => writeWidenWorkspaceForContent(false));
    rerender({ content: makeContent("subagents"), minWidth: undefined });
    expect(result.current.panelWidth).toBe(600);
    dragTo(result, 2000 - 650);
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(650);
    expect(readPanelKindWidth("subagents")).toBe(700);

    // Resetting inline widths clears manual overrides and kind widths immediately.
    act(() => writeWidenWorkspaceForContent(true));
    act(() => resetInlinePanelWidths());
    expect(readPanelKindWidth("subagents")).toBeNull();
    expect(result.current.panelWidth).toBe(600);
  });
});

describe("useResizableInlinePanel drag overlay and #15249 guard", () => {
  const overlaySelector = () =>
    [...document.body.children].find(
      (c): c is HTMLElement =>
        c instanceof HTMLElement && c.style.position === "fixed" && c.style.zIndex === "2147483647",
    ) ?? null;

  it("ends and reverts a drag when sessionId changes or persistEnabled turns false", async () => {
    const { result, rerender, unmount } = renderHook(
      ({ sessionId, persistEnabled }) =>
        useResizableInlinePanel(
          sessionId,
          makeContent("subagents", { ownerId: sessionId }),
          undefined,
          0,
          persistEnabled,
        ),
      { initialProps: { sessionId: "conv_from", persistEnabled: true } },
    );

    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(800));
    expect(overlaySelector()).not.toBeNull();

    // Session switch ends the drag immediately and drops the uncommitted 800.
    rerender({ sessionId: "conv_to", persistEnabled: true });
    expect(result.current.isDragging).toBe(false);
    expect(overlaySelector()).toBeNull();
    expect(result.current.panelWidth).toBe(600);
    expect(readPanelKindWidth("subagents")).toBeNull();

    // Drag again, then persistEnabled -> false reverts and never persists.
    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1100 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(900));

    rerender({ sessionId: "conv_to", persistEnabled: false });
    expect(result.current.isDragging).toBe(false);
    expect(result.current.panelWidth).toBe(600);
    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(readPanelKindWidth("subagents")).toBeNull();
    unmount();
  });

  it("mounts and cleans up the full-window drag overlay on unmount", () => {
    const { result, unmount } = renderHook(() => useResizableInlinePanel(SESSION));
    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    expect(overlaySelector()).not.toBeNull();
    unmount();
    expect(overlaySelector()).toBeNull();
  });

  it("cancels an active drag on sibling session switch (same rootSessionId, different dragScopeKey)", async () => {
    const { result, rerender, unmount } = renderHook(
      ({ dragScopeKey }) =>
        useResizableInlinePanel(
          "conv_root",
          makeContent("subagents", { ownerId: dragScopeKey }),
          undefined,
          0,
          true,
          undefined,
          false,
          dragScopeKey,
        ),
      { initialProps: { dragScopeKey: "conv_child_a" } },
    );

    act(() =>
      result.current.handleProps.onMouseDown({
        preventDefault: () => {},
        clientX: 1400,
      } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1150 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(850));
    expect(overlaySelector()).not.toBeNull();

    // Switching to a sibling under the same root cancels the drag without persisting.
    rerender({ dragScopeKey: "conv_child_b" });
    expect(result.current.isDragging).toBe(false);
    expect(overlaySelector()).toBeNull();
    expect(readPanelKindWidth("subagents")).toBeNull();
    unmount();
  });

  it("does not clobber a remembered kind width on a zero-movement click when clamped", () => {
    setInnerWidth(1400);
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 600);
    writePanelKindWidth("subagents", 900);
    resetWidthStoreForTesting();

    const { result } = renderHook(() =>
      useResizableInlinePanel(SESSION, makeContent("subagents"), undefined, 320),
    );
    // A = 1400 - 320 - 8 = 1072; A - Cmin(600) = 472.
    expect(result.current.panelWidth).toBe(472);

    // Click without dragging must not replace remembered 900 with clamped 472.
    act(() =>
      result.current.handleProps.onMouseDown({
        preventDefault: () => {},
        clientX: 928,
      } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mouseup")));
    expect(readPanelKindWidth("subagents")).toBe(900);
  });

  it("captures the latest pointer position when moving away and back to startClientX in one frame", () => {
    setInnerWidth(2000);
    writePanelKindWidth("subagents", 600);
    resetWidthStoreForTesting();
    const { result } = renderHook(() => useResizableInlinePanel(SESSION, makeContent("subagents")));
    expect(result.current.panelWidth).toBe(600);
    act(() =>
      result.current.handleProps.onMouseDown({
        clientX: 1400,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1300 }));
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1400 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1400 }));
    });
    expect(readPanelKindWidth("subagents")).toBe(600);
  });
});
