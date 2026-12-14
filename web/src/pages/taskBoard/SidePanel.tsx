import { ArrowLeftIcon, PinIcon, XIcon } from "lucide-react";
import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { useBoardKeyboard } from "./boardKeyboard";
import { useTaskBoardLayers } from "./taskBoardLayers";
import { t } from "./taskBoardText";

export const BOARD_SIDE_PANEL_ID = "task-board-side-panel";

export function useBoardSidePanel(returnFocus?: RefObject<HTMLElement | null>, search?: string) {
  const layers = useTaskBoardLayers(search);
  const { item, openPanel, closePanel } = layers;
  const opener = useRef<HTMLElement | null>(null);
  const [pinned, setPinned] = useState(false);
  const open = (id: string, trigger?: HTMLElement) => {
    if (!item || (trigger && !pinned))
      opener.current =
        trigger ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    openPanel(id, "page");
  };
  const wasOpen = useRef(item !== null);
  useLayoutEffect(() => {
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
  }, [item, returnFocus]);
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
  popup = false,
}: {
  controller: ReturnType<typeof useBoardSidePanel>;
  title: string;
  children: ReactNode;
  onStep?: (direction: -1 | 1) => void;
  popup?: boolean;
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
      Escape: popup ? undefined : close,
      j: onStep && (() => onStep(1)),
      k: onStep && (() => onStep(-1)),
    },
    open && (top === undefined || top.kind === "panel"),
  );
  if (item === null) return null;
  if (popup) {
    return (
      <Dialog
        open
        onOpenChange={(visible) => {
          if (!visible) close();
        }}
      >
        <DialogContent
          className="tb-route-dialog flex max-h-[90dvh] flex-col gap-1 overflow-hidden p-3 sm:max-w-2xl"
          aria-describedby={undefined}
          showCloseButton={false}
          onCloseAutoFocus={(event) => event.preventDefault()}
        >
          <header className="flex items-center gap-2">
            {canStepBack && (
              <Button
                type="button"
                size="icon"
                variant="ghost"
                aria-label={t("sidePanel.back")}
                onClick={closeTop}
              >
                <ArrowLeftIcon />
              </Button>
            )}
            <DialogTitle className="flex-1">{title}</DialogTitle>
            <Button
              ref={closeButton}
              type="button"
              size="icon"
              variant="ghost"
              aria-label={t("sidePanel.close")}
              onClick={close}
            >
              <XIcon />
            </Button>
          </header>
          <div key={item} className="tb-side-panel-body">
            {children}
          </div>
        </DialogContent>
      </Dialog>
    );
  }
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
