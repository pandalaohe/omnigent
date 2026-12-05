import { StrictMode, useLayoutEffect } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PanelKind } from "@/lib/panelKind";
import {
  notifyRememberedPanelWidthEdit,
  readPanelKindWidth,
  readPanelSizePreference,
  resetInlinePanelWidths,
  writePanelKindWidth,
  writePanelSizePreference,
  writeWideLayoutSetting,
} from "@/lib/panelSizePreferences";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { writeWidenWorkspaceForContent } from "@/lib/workspacePanelPreferences";
import {
  type InlinePanelContent,
  RESIZE_HANDLE_TITLE,
  resetWidthStoreForTesting,
  useResizableInlinePanel,
} from "./useResizableInlinePanel";
import { resetSidebarWidthStoreForTesting, useResizableSidebar } from "./useResizableSidebar";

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

it("reconciles a late native fit target without discarding a recalled width or the subsequent chat lock", () => {
  setInnerWidth(1600);
  writeWideLayoutSetting("rememberWidePanelDrag", true);
  writePanelSizePreference("widePanelDragWidthPx", 330);
  const content = makeContent("file");
  let onTarget: ((width: number | null) => void) | undefined;
  const subscribeFitTarget = (listener: (width: number | null) => void) => {
    onTarget = listener;
    return () => {
      onTarget = undefined;
    };
  };
  const { result } = renderHook(() =>
    useResizableInlinePanel(SESSION, content, 240, 320, true, undefined, false, SESSION, {
      smartWideEpisode: true,
      subscribeFitTarget,
    }),
  );
  expect(result.current.panelWidth).toBe(330);
  act(() => {
    setInnerWidth(1700);
    window.dispatchEvent(new Event("resize"));
  });
  expect(result.current.panelWidth).toBe(430);
  act(() => onTarget?.(1700));
  expect(result.current.panelWidth).toBe(330);
  act(() => {
    setInnerWidth(1800);
    window.dispatchEvent(new Event("resize"));
  });
  expect(result.current.panelWidth).toBe(430);
});

afterEach(() => {
  localStorage.clear();
  resetWidthStoreForTesting();
  resetSidebarWidthStoreForTesting();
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

  it("resizes the incoming session even before its width-store effect runs", () => {
    const from = "conv_width_from";
    const to = "conv_width_to";
    writeSessionWorkspaceState(from, { widthPx: 320 });
    writeSessionWorkspaceState(to, { widthPx: 420 });
    const { rerender } = renderHook(
      ({ sessionId }) => {
        const panel = useResizableInlinePanel(sessionId);
        useLayoutEffect(() => {
          if (sessionId === to) {
            panel.handleProps.onKeyDown({
              key: "ArrowLeft",
              preventDefault: () => {},
            } as React.KeyboardEvent);
          }
        }, [sessionId]); // eslint-disable-line react-hooks/exhaustive-deps
        return panel;
      },
      { initialProps: { sessionId: from } },
    );

    rerender({ sessionId: to });

    expect(readSessionWorkspaceState(from).widthPx).toBe(320);
    // MOD-rpb012 seeds the device-global preference once from `from` (320) and leaves `to`'s legacy state untouched.
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(340);
    expect(readSessionWorkspaceState(to).widthPx).toBe(420);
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
    setInnerWidth(2300);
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
    dragTo(result, 2300 - 700);
    expect(result.current.panelWidth).toBe(700);
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(readPanelKindWidth("files")).toBeNull();
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBe(500);

    // Switch to Files: still gets fallback 500, then drag to 800.
    rerender({ content: makeContent("files") });
    expect(result.current.panelWidth).toBe(500);
    dragTo(result, 2300 - 800);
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
    setInnerWidth(2100);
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
    dragTo(result, 2100 - 1000);
    expect(result.current.panelWidth).toBe(1000);
    expect(readPanelKindWidth("pdf")).toBeNull();

    // Switch to pdfB (unfitted, fitWidth null): uses fallback (890 at 2100px), NOT 1000.
    rerender({
      content: makeContent("pdf", {
        itemId: pdfB,
        openItemIds: [pdfA, pdfB],
        fitWidth: null,
        onRefit,
      }),
    });
    expect(result.current.panelWidth).toBe(890);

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
    // At 2000px with 320px sidebar and 875px default chat min, available - Cmin = 797,
    // so conv_b's 1096 fit clamps to 797.
    rerender({
      sessionId: "conv_b",
      content: makeContent("html", {
        ownerId: "conv_b",
        itemId: itemB,
        openItemIds: [itemB],
        fitWidth: 1096,
      }),
    });
    expect(result.current.panelWidth).toBe(797);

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

    // Close itemA (missing from openItemIds for conv_a), then reopen it: starts auto (capped at 797) again.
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
    expect(result.current.panelWidth).toBe(797);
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

  it("ignores drag input while persistence is disabled for a tentative key", () => {
    const sessionId = "conv_tentative";
    const { result, unmount } = renderHook(() =>
      useResizableInlinePanel(sessionId, undefined, undefined, 0, false),
    );
    const initialWidth = result.current.panelWidth;
    expect(result.current.handleProps["aria-disabled"]).toBe(true);
    expect(result.current.handleProps.tabIndex).toBe(-1);

    act(() =>
      result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
    );
    expect(overlaySelector()).toBeNull();

    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 100 }));
      window.dispatchEvent(new MouseEvent("mouseup"));
    });
    expect(result.current.panelWidth).toBe(initialWidth);
    expect(readSessionWorkspaceState(sessionId).widthPx).toBeUndefined();
    unmount();
  });

  it.each([
    [false, true],
    [true, true],
    [false, false],
  ])(
    "does not carry a drag across a session switch (same root: %s, pending: %s)",
    async (sameRoot, pending) => {
      const from = "conv_drag_from";
      const to = sameRoot ? from : "conv_drag_to";
      writeSessionWorkspaceState(from, { widthPx: 320 });
      if (!sameRoot) writeSessionWorkspaceState(to, { widthPx: 420 });
      const { result, rerender } = renderHook(
        ({ sessionId, persistEnabled }) =>
          useResizableInlinePanel(sessionId, undefined, undefined, 0, persistEnabled),
        { initialProps: { sessionId: from, persistEnabled: true } },
      );
      act(() =>
        result.current.handleProps.onMouseDown({ preventDefault: () => {} } as React.MouseEvent),
      );
      act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 })));
      await waitFor(() => expect(result.current.panelWidth).toBe(800));
      if (pending) rerender({ sessionId: to, persistEnabled: false });
      rerender({ sessionId: to, persistEnabled: true });
      // MOD-rpb012 keeps the device-global width (320 seeded from `from`) rather than switching to `to`'s legacy 420.
      expect(result.current.panelWidth).toBe(320);
      act(() => {
        window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1300 }));
        window.dispatchEvent(new MouseEvent("mouseup"));
      });
      expect(readSessionWorkspaceState(from).widthPx).toBe(320);
      expect(readSessionWorkspaceState(to).widthPx).toBe(sameRoot ? 320 : 420);
      expect(result.current.isDragging).toBe(false);
      expect(overlaySelector()).toBeNull();
    },
  );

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

function resizeWindow(px: number): void {
  act(() => {
    setInnerWidth(px);
    window.dispatchEvent(new Event("resize"));
  });
}

function middleWidth(viewport: number, reserved: number, panelWidth: number): number {
  return viewport - reserved - 8 - panelWidth;
}

describe("useResizableInlinePanel wide-content Cmin 875 and window resize lock", () => {
  it("defaults chat reserve minimum to 875 and continues respecting user overrides", () => {
    setInnerWidth(2000);
    const { result, rerender } = renderHook(
      ({ content }) => useResizableInlinePanel(SESSION, content, undefined, 320),
      {
        initialProps: {
          content: makeContent("html", { fitWidth: 1096 }),
        },
      },
    );
    // A = 2000 - 320 - 8 = 1672; A - Cmin(875) = 797.
    expect(result.current.panelWidth).toBe(797);
    expect(middleWidth(2000, 320, result.current.panelWidth)).toBe(875);

    act(() => writePanelSizePreference("inlinePanelChatReserveWidthPx", 1000));
    rerender({ content: makeContent("html", { fitWidth: 1096 }) });
    expect(result.current.panelWidth).toBe(672);
    expect(middleWidth(2000, 320, result.current.panelWidth)).toBe(1000);

    act(() => writePanelSizePreference("inlinePanelChatReserveWidthPx", null));
    rerender({ content: makeContent("html", { fitWidth: 1096 }) });
    expect(result.current.panelWidth).toBe(797);
  });

  it("moves only the right panel on window resize with wide content, yielding Pmin -> H -> PminEff on narrow windows", () => {
    setInnerWidth(2400);
    const { result } = renderHook(
      ({ content, minWidth }) => useResizableInlinePanel(SESSION, content, minWidth, 320),
      {
        initialProps: {
          content: makeContent("html", { fitWidth: 960 }),
          minWidth: 240 as number | undefined,
        },
      },
    );
    // Initial A = 2072; html desired 960 -> middle = 1112.
    expect(result.current.panelWidth).toBe(960);
    expect(middleWidth(2400, 320, result.current.panelWidth)).toBe(1112);

    // Growing window moves ONLY right panel; middle remains locked at 1112.
    resizeWindow(2700);
    expect(result.current.panelWidth).toBe(1260);
    expect(middleWidth(2700, 320, result.current.panelWidth)).toBe(1112);

    // Shrinking window moves ONLY right panel down while panel >= Pmin (240).
    resizeWindow(1800);
    expect(result.current.panelWidth).toBe(360);
    expect(middleWidth(1800, 320, result.current.panelWidth)).toBe(1112);

    // Further shrink hits Pmin (240), then middle yields toward H = 480.
    resizeWindow(1500); // A = 1172 -> A - 1112 = 60 < 240 -> P stops at 240, M = 932
    expect(result.current.panelWidth).toBe(240);
    expect(middleWidth(1500, 320, result.current.panelWidth)).toBe(932);

    resizeWindow(1000); // A = 672 -> PminEff = min(240, 672 - 480) = 192, M = 480
    expect(result.current.panelWidth).toBe(192);
    expect(middleWidth(1000, 320, result.current.panelWidth)).toBe(480);

    // Widening back restores M -> 1112 cleanly and then grows right panel.
    resizeWindow(2400);
    expect(result.current.panelWidth).toBe(960);
    expect(middleWidth(2400, 320, result.current.panelWidth)).toBe(1112);
  });

  it("stops at comments Pmin (720) before yielding middle on shrink, and prevents unremembered files from splitting window resize", () => {
    setInnerWidth(2000);
    const { result, rerender } = renderHook(
      ({ content, minWidth }) => useResizableInlinePanel(SESSION, content, minWidth, 320),
      {
        initialProps: {
          content: makeContent("file"),
          minWidth: 240,
        },
      },
    );
    // Unremembered file starts at wideDefault clamped by Cmin = 875: P = 797, M = 875.
    expect(result.current.panelWidth).toBe(797);
    expect(middleWidth(2000, 320, result.current.panelWidth)).toBe(875);

    // Window growth goes 100% to right panel (never 50/50 split).
    resizeWindow(2400);
    expect(result.current.panelWidth).toBe(1197);
    expect(middleWidth(2400, 320, result.current.panelWidth)).toBe(875);

    // Comments open (Pmin = 720): re-anchors cleanly, then shrink stops at 720 and yields middle.
    rerender({ content: makeContent("file"), minWidth: 720 });
    expect(result.current.panelWidth).toBe(1197);
    resizeWindow(1800); // A = 1472 -> A - 875 = 597 < 720 -> P stops at 720, M = 752
    expect(result.current.panelWidth).toBe(720);
    expect(middleWidth(1800, 320, result.current.panelWidth)).toBe(752);
  });

  it("locks manual middle width on wide content during window resize and restores remembered narrow width on close", () => {
    setInnerWidth(2200);
    writePanelKindWidth("subagents", 520);
    resetWidthStoreForTesting();

    const { result, rerender } = renderHook(
      ({ content }) => useResizableInlinePanel(SESSION, content, undefined, 320),
      {
        initialProps: {
          content: makeContent("subagents"),
        },
      },
    );
    expect(result.current.panelWidth).toBe(520);

    // Open HTML and manually drag handle so middle is 772 (< 875).
    rerender({ content: makeContent("html", { fitWidth: 960 }) });
    dragTo(result, 2200 - 1100);
    expect(result.current.panelWidth).toBe(1100);
    expect(middleWidth(2200, 320, result.current.panelWidth)).toBe(772);

    // Resizing window wider and narrower preserves manual middle width 772.
    resizeWindow(2400);
    expect(result.current.panelWidth).toBe(1300);
    expect(middleWidth(2400, 320, result.current.panelWidth)).toBe(772);

    resizeWindow(1700);
    expect(result.current.panelWidth).toBe(600);
    expect(middleWidth(1700, 320, result.current.panelWidth)).toBe(772);

    // Closing wide HTML back to Agents at 1700px respects Cmin=875 (497px); widening to 1800px restores full 520px while middle fills remaining space.
    rerender({ content: makeContent("subagents") });
    expect(result.current.panelWidth).toBe(497);
    expect(middleWidth(1700, 320, result.current.panelWidth)).toBe(875);
    resizeWindow(1800);
    expect(result.current.panelWidth).toBe(520);
    expect(middleWidth(1800, 320, result.current.panelWidth)).toBe(952);
  });

  it("distinguishes programmatic Electron fit resizes from user window resizes and refits on double-click", () => {
    setInnerWidth(1400);
    let emitFitTarget: ((targetInnerWidth: number) => void) | null = null;
    const subscribeFitTarget = (cb: (targetInnerWidth: number) => void) => {
      emitFitTarget = cb;
      return () => {
        emitFitTarget = null;
      };
    };

    const onRefit = vi.fn();
    const { result } = renderHook(
      ({ content }) =>
        useResizableInlinePanel(SESSION, content, undefined, 320, true, undefined, false, SESSION, {
          subscribeFitTarget,
        }),
      {
        wrapper: StrictMode,
        initialProps: {
          content: makeContent("html", { fitWidth: 1096, onRefit }),
        },
      },
    );

    // Initially at 1400px: A = 1072, P = 240, M = 832.
    expect(result.current.panelWidth).toBe(240);

    // Programmatic Electron fit to Cpref (900) + desired (1096): 320 + 8 + 900 + 1096 = 2324.
    act(() => {
      emitFitTarget?.(2324);
    });
    resizeWindow(1800);
    resizeWindow(2324);
    expect(result.current.panelWidth).toBe(1096);
    expect(middleWidth(2324, 320, result.current.panelWidth)).toBe(900);

    // Subsequent user window resize locks middle at 900 and grows only the right panel.
    resizeWindow(2524);
    expect(result.current.panelWidth).toBe(1296);
    expect(middleWidth(2524, 320, result.current.panelWidth)).toBe(900);

    // Double-clicking the handle re-anchors back to desired fitWidth (1096).
    act(() => {
      result.current.handleProps.onDoubleClick();
    });
    expect(onRefit).toHaveBeenCalledTimes(1);
    expect(result.current.panelWidth).toBe(1096);
  });

  it("reconciles a late fit target arriving after resize completes and anchors undersized openings accurately", () => {
    setInnerWidth(1400);
    let emitFitTarget: ((targetInnerWidth: number) => void) | null = null;
    const subscribeFitTarget = (cb: (targetInnerWidth: number) => void) => {
      emitFitTarget = cb;
      return () => {
        emitFitTarget = null;
      };
    };

    const { result } = renderHook(
      ({ content }) =>
        useResizableInlinePanel(SESSION, content, undefined, 320, true, undefined, false, SESSION, {
          subscribeFitTarget,
        }),
      {
        wrapper: StrictMode,
        initialProps: { content: makeContent("html", { fitWidth: 1096 }) },
      },
    );
    // Undersized open at 1400px displays P=240, M=832: user resize must lock M=832 cleanly.
    expect(result.current.panelWidth).toBe(240);
    resizeWindow(1600);
    expect(result.current.panelWidth).toBe(440);
    expect(middleWidth(1600, 320, result.current.panelWidth)).toBe(832);

    // Late fit target arriving AFTER resize to 2324 still restores Cpref=900 / P=1096 split.
    resizeWindow(2324);
    expect(result.current.panelWidth).toBe(1164);
    act(() => {
      emitFitTarget?.(2324);
    });
    expect(result.current.panelWidth).toBe(1096);
    expect(middleWidth(2324, 320, result.current.panelWidth)).toBe(900);
  });

  it("preserves the middle lock when viewport resize clamps left sidebar, and ignores blocked inputs", () => {
    setInnerWidth(3000);
    const { result, rerender } = renderHook(
      ({ reserved }) =>
        useResizableInlinePanel(
          SESSION,
          makeContent("html", { fitWidth: 850 }),
          undefined,
          reserved,
        ),
      { initialProps: { reserved: 1200 } },
    );
    // 3000 - 1200 - 8 - 850 = 942 middle.
    expect(result.current.panelWidth).toBe(850);
    expect(middleWidth(3000, 1200, result.current.panelWidth)).toBe(942);

    // Viewport shrink from 3000 -> 2380 clamps left sidebar 1200 -> 1190 in the same pass: middle keeps 942.
    setInnerWidth(2380);
    rerender({ reserved: 1190 });
    expect(result.current.panelWidth).toBe(240);
    expect(middleWidth(2380, 1190, result.current.panelWidth)).toBe(942);

    // Blocked ArrowRight and rightward drag at Pmin (240) must NOT alter eventual layout on widen back.
    expect(nudge(result, "ArrowRight")).toBe(240);
    dragTo(result, 2380 - 200);
    expect(result.current.panelWidth).toBe(240);
    setInnerWidth(3000);
    rerender({ reserved: 1200 });
    expect(result.current.panelWidth).toBe(850);
    expect(middleWidth(3000, 1200, result.current.panelWidth)).toBe(942);
  });

  it("batches real useResizableSidebar clamping with useResizableInlinePanel on window resize without losing middle lock", () => {
    setInnerWidth(3000);
    writePanelSizePreference("sidebarWidthPx", 1200);
    resetSidebarWidthStoreForTesting();

    const { result } = renderHook(() => {
      const sidebar = useResizableSidebar();
      const inlinePanel = useResizableInlinePanel(
        SESSION,
        makeContent("file"),
        undefined,
        sidebar.width,
      );
      return { sidebar, inlinePanel };
    });

    // At 3000px with 1200px left sidebar and wide default (900px), middle = 3000 - 1200 - 8 - 900 = 892.
    expect(result.current.sidebar.width).toBe(1200);
    expect(result.current.inlinePanel.panelWidth).toBe(900);
    expect(
      middleWidth(3000, result.current.sidebar.width, result.current.inlinePanel.panelWidth),
    ).toBe(892);

    // Dispatching window resize shrinks 3000 -> 2280 and clamps sidebar 1200 -> 1140 in one commit.
    resizeWindow(2280);
    expect(result.current.sidebar.width).toBe(1140);
    expect(result.current.inlinePanel.panelWidth).toBe(240);
    expect(
      middleWidth(2280, result.current.sidebar.width, result.current.inlinePanel.panelWidth),
    ).toBe(892);

    // Blocked ArrowRight on non-fit wide file must not write a pinned kind width into preferences.
    act(() => {
      result.current.inlinePanel.handleProps.onKeyDown({
        key: "ArrowRight",
        preventDefault: () => {},
      } as React.KeyboardEvent);
    });
    expect(readPanelKindWidth("file")).toBeNull();

    // Widening back restores sidebar 1200 and wide panel 900 while keeping middle at 892.
    resizeWindow(3000);
    expect(result.current.sidebar.width).toBe(1200);
    expect(result.current.inlinePanel.panelWidth).toBe(900);
    expect(
      middleWidth(3000, result.current.sidebar.width, result.current.inlinePanel.panelWidth),
    ).toBe(892);
  });

  it("ignores blocked drags when viewport shrinks mid-drag to Pmin on both fitted and non-fit wide content", () => {
    setInnerWidth(2250);
    const { result } = renderHook(() =>
      useResizableInlinePanel(SESSION, makeContent("html", { fitWidth: 1040 }), undefined, 320),
    );
    expect(result.current.panelWidth).toBe(1040);
    expect(middleWidth(2250, 320, result.current.panelWidth)).toBe(882);

    // Start dragging from 1040, then shrink viewport to 1400 mid-drag so displayed width becomes 240.
    act(() =>
      result.current.handleProps.onMouseDown({
        clientX: 2250 - 1040,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    resizeWindow(1400);
    expect(result.current.panelWidth).toBe(240);

    // Blocked rightward move at 240 (1400 - 1200 = 200 -> clamped to displayed 240) must not save 240.
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1200 }));
    });
    expect(result.current.panelWidth).toBe(240);

    // Widening back must restore 1040 (not 1090 from an overwritten item anchor).
    resizeWindow(2250);
    expect(result.current.panelWidth).toBe(1040);
    expect(middleWidth(2250, 320, result.current.panelWidth)).toBe(882);

    // Repeat with non-fit wide file: blocked mid-drag shrink move must not write panelKindWidthsPx.
    setInnerWidth(2250);
    const nonFit = renderHook(() =>
      useResizableInlinePanel("conv_file", makeContent("file"), undefined, 320),
    );
    const initialFileWidth = nonFit.result.current.panelWidth;
    act(() =>
      nonFit.result.current.handleProps.onMouseDown({
        clientX: 2250 - initialFileWidth,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    resizeWindow(1400);
    expect(nonFit.result.current.panelWidth).toBe(240);
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1200 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1200 }));
    });
    expect(readPanelKindWidth("file")).toBeNull();
    resizeWindow(2250);
    expect(nonFit.result.current.panelWidth).toBe(initialFileWidth);
  });

  it("clears programmatic fit target if a user reverses resize direction mid-flight", () => {
    setInnerWidth(1400);
    writePanelSizePreference("chatPreferredWidthPx", 1200);
    resetWidthStoreForTesting();
    let emitFitTarget: ((targetInnerWidth: number) => void) | null = null;
    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("html", { fitWidth: 1096 }),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        {
          subscribeFitTarget: (cb) => {
            emitFitTarget = cb;
            return () => {
              emitFitTarget = null;
            };
          },
        },
      ),
    );
    expect(result.current.panelWidth).toBe(240);

    act(() => {
      emitFitTarget?.(2624);
    });
    // Mid-flight step toward 2624 treats resize as programmatic fit (auto split: P=797, M=875).
    resizeWindow(2000);
    expect(result.current.panelWidth).toBe(797);
    expect(middleWidth(2000, 320, result.current.panelWidth)).toBe(875);

    // User reverses direction back down (2000 -> 1700): cancels programmatic target and locks M=875.
    resizeWindow(1700);
    expect(result.current.panelWidth).toBe(497);
    expect(middleWidth(1700, 320, result.current.panelWidth)).toBe(875);

    // Even widening back past 2000 must now keep M=875 locked instead of re-entering canceled fit.
    resizeWindow(2400);
    expect(result.current.panelWidth).toBe(1197);
    expect(middleWidth(2400, 320, result.current.panelWidth)).toBe(875);
  });

  it("restores startPx across two animation frames when returning to startClientX and freezes mid-drag content target", async () => {
    setInnerWidth(2000);
    writePanelKindWidth("subagents", 600);
    resetWidthStoreForTesting();
    const { result } = renderHook(() => useResizableInlinePanel(SESSION, makeContent("subagents")));
    expect(result.current.panelWidth).toBe(600);

    // Frame 1: drag 600 -> 700 and let rAF flush.
    act(() =>
      result.current.handleProps.onMouseDown({
        clientX: 1400,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    act(() => window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1300 })));
    await waitFor(() => expect(result.current.panelWidth).toBe(700));

    // Frame 2: return to exact startClientX (1400) -> restores and persists 600.
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1400 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1400 }));
    });
    expect(result.current.panelWidth).toBe(600);
    expect(readPanelKindWidth("subagents")).toBe(600);

    // Mid-drag content switch: drag started on 500px itemA, switched to 700px itemB, dragged to 700px -> saves 700px on itemA.
    const items = renderHook(
      ({ itemId, fitWidth }) =>
        useResizableInlinePanel(
          SESSION,
          {
            ownerId: SESSION,
            kind: "html",
            itemId,
            openItemIds: ["item_a", "item_b"],
            fitWidth,
          },
          undefined,
          0,
        ),
      { initialProps: { itemId: "item_a", fitWidth: 500 } },
    );
    expect(items.result.current.panelWidth).toBe(500);
    act(() =>
      items.result.current.handleProps.onMouseDown({
        clientX: 1500,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    items.rerender({ itemId: "item_b", fitWidth: 700 });
    expect(items.result.current.panelWidth).toBe(700);
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1300 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1300 }));
    });
    items.rerender({ itemId: "item_a", fitWidth: 500 });
    expect(items.result.current.panelWidth).toBe(700);

    // Dragging frozen item A after switching to item B + widening (600 -> 700) must not snap visible B back to 600.
    setInnerWidth(1803);
    const snap = renderHook(
      ({ itemId, fitWidth }) =>
        useResizableInlinePanel(
          SESSION,
          {
            ownerId: SESSION,
            kind: "html",
            itemId,
            openItemIds: ["snap_a", "snap_b"],
            fitWidth,
          },
          undefined,
          320,
        ),
      { initialProps: { itemId: "snap_a", fitWidth: 500 } },
    );
    expect(snap.result.current.panelWidth).toBe(500);
    act(() =>
      snap.result.current.handleProps.onMouseDown({
        clientX: 1803 - 500,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    snap.rerender({ itemId: "snap_b", fitWidth: 700 });
    expect(snap.result.current.panelWidth).toBe(600);
    resizeWindow(1903);
    expect(snap.result.current.panelWidth).toBe(700);
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 1903 - 700 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 1903 - 700 }));
    });
    // Visible item B stays at 700 instead of snapping back to 600; item A keeps its saved 700.
    expect(snap.result.current.panelWidth).toBe(700);
    snap.rerender({ itemId: "snap_a", fitWidth: 500 });
    expect(snap.result.current.panelWidth).toBe(700);
  });

  it("updates an open normal panel live when a remembered kind width is edited or cleared externally after a drag", () => {
    setInnerWidth(2000);
    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("subagents"),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        {
          smartWideEpisode: false,
        },
      ),
    );

    dragTo(result, 2000 - 651);
    expect(result.current.panelWidth).toBe(651);
    expect(readPanelKindWidth("subagents")).toBe(651);

    act(() => {
      writePanelKindWidth("subagents", 520);
      notifyRememberedPanelWidthEdit("subagents");
    });
    expect(result.current.panelWidth).toBe(520);

    act(() => {
      writePanelKindWidth("subagents", null);
      notifyRememberedPanelWidthEdit("subagents");
    });
    expect(result.current.panelWidth).toBe(600);
  });

  it("updates an open wide episode live when widePanelDragWidthPx is edited or cleared from Settings", () => {
    setInnerWidth(2000);
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    writePanelSizePreference("widePanelDragWidthPx", 700);
    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("file"),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        {
          smartWideEpisode: true,
        },
      ),
    );
    expect(result.current.panelWidth).toBe(700);

    act(() => {
      writePanelSizePreference("widePanelDragWidthPx", 780);
      notifyRememberedPanelWidthEdit("widePanelDragWidthPx");
    });
    expect(result.current.panelWidth).toBe(780);

    act(() => {
      writePanelSizePreference("widePanelDragWidthPx", null);
      notifyRememberedPanelWidthEdit("widePanelDragWidthPx");
    });
    expect(result.current.panelWidth).toBe(797);
  });

  it("preserves a manual wide width when widePanelDragWidthPx changes with Remember my drag off", () => {
    setInnerWidth(2400);
    writeWideLayoutSetting("rememberWidePanelDrag", false);
    writePanelSizePreference("widePanelDragWidthPx", 700);
    resetWidthStoreForTesting();

    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("file"),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        { smartWideEpisode: true },
      ),
    );
    // Drag manually to 900 px while Remember my drag is off.
    dragTo(result, 2400 - 900);
    expect(result.current.panelWidth).toBe(900);

    act(() => {
      writePanelSizePreference("widePanelDragWidthPx", 760);
      notifyRememberedPanelWidthEdit("widePanelDragWidthPx");
    });
    expect(result.current.panelWidth).toBe(900);
  });

  it("applies a Settings edit back to the starting wide width after a zero-net drag", () => {
    setInnerWidth(2000);
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    writePanelSizePreference("widePanelDragWidthPx", 700);
    resetWidthStoreForTesting();

    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("file"),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        { smartWideEpisode: true },
      ),
    );
    expect(result.current.panelWidth).toBe(700);

    // Drag away to 760 and back to 700 in one gesture before releasing.
    act(() =>
      result.current.handleProps.onMouseDown({
        clientX: 2000 - 700,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2000 - 760 }));
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2000 - 700 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 2000 - 700 }));
    });
    expect(result.current.panelWidth).toBe(700);

    act(() => {
      writePanelSizePreference("widePanelDragWidthPx", 780);
      notifyRememberedPanelWidthEdit("widePanelDragWidthPx");
    });
    expect(result.current.panelWidth).toBe(780);

    act(() => {
      writePanelSizePreference("widePanelDragWidthPx", 700);
      notifyRememberedPanelWidthEdit("widePanelDragWidthPx");
    });
    expect(result.current.panelWidth).toBe(700);
  });

  it("preserves session A manual kind width when session B drags the same kind or another tab writes storage", () => {
    setInnerWidth(2000);
    const { result, rerender } = renderHook(
      ({ session, openItemIds }) =>
        useResizableInlinePanel(
          session,
          {
            ownerId: session,
            kind: "subagents",
            itemId: `${session}:tab:subagents`,
            openItemIds,
          },
          undefined,
          320,
          true,
          undefined,
          false,
          session,
          { smartWideEpisode: false },
        ),
      {
        initialProps: {
          session: "conv_a",
          openItemIds: ["conv_a:tab:subagents"],
        },
      },
    );

    // Drag Agents in session A to 900 px (clientX = 2000 - 900 = 1100).
    dragTo(result, 1100);
    expect(result.current.panelWidth).toBe(900);
    expect(readPanelKindWidth("subagents")).toBe(900);

    // Switch to session B and drag Agents to 1000 px (clientX = 2000 - 1000 = 1000).
    rerender({
      session: "conv_b",
      openItemIds: ["conv_a:tab:subagents", "conv_b:tab:subagents"],
    });
    dragTo(result, 1000);
    expect(result.current.panelWidth).toBe(1000);
    expect(readPanelKindWidth("subagents")).toBe(1000);

    // Returning to session A must keep session A's manual width (900 px), not 797 px.
    rerender({
      session: "conv_a",
      openItemIds: ["conv_a:tab:subagents", "conv_b:tab:subagents"],
    });
    expect(result.current.panelWidth).toBe(900);

    // Cross-tab storage write must also leave session A's manual width untouched.
    act(() => {
      const next = JSON.parse(
        window.localStorage.getItem("omnigent:panel-size-preferences") ?? "{}",
      );
      next.inlinePanelKindWidthsPx = { ...(next.inlinePanelKindWidthsPx ?? {}), subagents: 1100 };
      window.localStorage.setItem("omnigent:panel-size-preferences", JSON.stringify(next));
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:panel-size-preferences" }));
    });
    expect(result.current.panelWidth).toBe(900);
  });

  it("does not cancel an active wide drag when another tab writes widePanelDragWidthPx", async () => {
    setInnerWidth(2400);
    writeWideLayoutSetting("rememberWidePanelDrag", true);
    writePanelSizePreference("widePanelDragWidthPx", 700);
    resetWidthStoreForTesting();

    const { result } = renderHook(() =>
      useResizableInlinePanel(
        SESSION,
        makeContent("file"),
        undefined,
        320,
        true,
        undefined,
        false,
        SESSION,
        { smartWideEpisode: true },
      ),
    );
    expect(result.current.panelWidth).toBe(700);

    // Begin dragging the wide divider in tab A.
    act(() =>
      result.current.handleProps.onMouseDown({
        clientX: 2400 - 700,
        preventDefault: () => {},
      } as React.MouseEvent),
    );
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2400 - 800 }));
    });
    await waitFor(() => {
      expect(result.current.panelWidth).toBe(800);
    });

    // Cross-tab storage update arrives mid-drag with 760 px.
    act(() => {
      const next = JSON.parse(
        window.localStorage.getItem("omnigent:panel-size-preferences") ?? "{}",
      );
      next.widePanelDragWidthPx = 760;
      window.localStorage.setItem("omnigent:panel-size-preferences", JSON.stringify(next));
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:panel-size-preferences" }));
    });

    // Finishing the drag at 900 px must persist 900 px rather than snapping back to 760 px.
    act(() => {
      window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2400 - 900 }));
      window.dispatchEvent(new MouseEvent("mouseup", { clientX: 2400 - 900 }));
    });
    expect(result.current.panelWidth).toBe(900);
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBe(900);
  });
});
