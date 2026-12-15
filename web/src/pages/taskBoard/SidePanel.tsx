import { ArrowLeftIcon, PinIcon, XIcon } from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Button } from "@/components/ui/button";
import { useBoardKeyboard } from "./boardKeyboard";
import { useTaskBoardLayers } from "./taskBoardLayers";
import { t } from "./taskBoardText";

export const BOARD_SIDE_PANEL_ID = "task-board-side-panel";

export function useBoardSidePanel(returnFocus?: RefObject<HTMLElement | null>, search?: string) {
  const layers = useTaskBoardLayers(search);
  const { item, openPanel, closePanel } = layers;
  const opener = useRef<HTMLElement | null>(null);
  const openingSelection = useRef<string | undefined>(undefined);
  const [pinned, setPinned] = useState(false);
  const open = (id: string, trigger?: HTMLElement, selection?: string) => {
    openingSelection.current = selection;
    if (!item || (trigger && !pinned))
      opener.current =
        trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    openPanel(id, "page", selection);
  };
  // The narrow panel covers the entire board. Keep focus off covered controls.
  useLayoutEffect(() => {
    const board = returnFocus?.current;
    if (!board || item === null || !window.matchMedia) return;
    const screen = window.matchMedia("(max-width: 760px)");
    const sync = () => {
      board.inert = screen.matches;
    };
    sync();
    screen.addEventListener("change", sync);
    return () => {
      screen.removeEventListener("change", sync);
      board.inert = false;
    };
  }, [item, returnFocus]);
  const wasOpen = useRef(item !== null);
  useLayoutEffect(() => {
    // Replacing a child list rewinds through the map before pushing the new list.
    // Do not restore or discard its trigger during that intermediate render.
    if (openingSelection.current && !item) return;
    openingSelection.current = undefined;
    const closed = wasOpen.current && item === null;
    wasOpen.current = item !== null;
    if (!closed) return;
    setPinned(false);
    let target = opener.current;
    opener.current = null;
    const selected = target?.dataset.selectedTask;
    if (selected && !target?.isConnected) {
      const stations = document.querySelectorAll<HTMLElement>(".tb-route-map [data-route-members]");
      target =
        Array.from(stations).find((station) =>
          JSON.parse(station.dataset.routeMembers!).includes(selected),
        ) ?? null;
    }
    if (target?.isConnected && !target.closest("[hidden]")) target.focus({ preventScroll: true });
    if (document.activeElement !== target) returnFocus?.current?.focus({ preventScroll: true });
  }, [item, layers.selection, returnFocus]);
  return {
    ...layers,
    item,
    open,
    openNested: (id: string) => openPanel(id, "panel"),
    replace: (id: string) => openPanel(id, "replace"),
    close: closePanel,
    pinned,
    setPinned,
    dismissUnpinned: () => {
      if (item && !pinned) closePanel();
    },
  };
}

export function SidePanel({
  controller,
  title,
  children,
  onStep,
}: {
  controller: ReturnType<typeof useBoardSidePanel>;
  title: string;
  children: ReactNode;
  onStep?: (direction: -1 | 1) => void;
}) {
  const { item, close, pinned, setPinned, canStepBack, closeTop, top } = controller;
  const closeButton = useRef<HTMLButtonElement>(null);
  const open = item !== null;
  useLayoutEffect(() => {
    if (open) closeButton.current?.focus({ preventScroll: true });
  }, [open]);
  useLayoutEffect(() => {
    // Keyed detail content can remove the currently focused related-item control.
    if (item !== null && document.activeElement === document.body) {
      closeButton.current?.focus({ preventScroll: true });
    }
  }, [item]);
  useBoardKeyboard(
    {
      Escape: close,
      j: onStep && (() => onStep(1)),
      k: onStep && (() => onStep(-1)),
    },
    open && (top === undefined || top.kind === "panel"),
  );
  if (item === null) return null;
  return (
    <aside id={BOARD_SIDE_PANEL_ID} className="tb-side-panel" aria-label={title}>
      <header>
        {canStepBack && (
          <Button
            size="icon-sm"
            variant="ghost"
            type="button"
            aria-label={t("sidePanel.back")}
            onClick={closeTop}
          >
            <ArrowLeftIcon className="size-4" />
          </Button>
        )}
        <h2>{title}</h2>
        <Button
          size="icon-sm"
          variant="ghost"
          type="button"
          aria-label={t("sidePanel.pin")}
          aria-pressed={pinned}
          onClick={() => setPinned(!pinned)}
        >
          <PinIcon className="size-4" />
        </Button>
        <Button
          ref={closeButton}
          size="icon-sm"
          variant="ghost"
          type="button"
          aria-label={t("sidePanel.close")}
          onClick={close}
        >
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="tb-side-panel-body" key={item}>
        {children}
      </div>
    </aside>
  );
}
