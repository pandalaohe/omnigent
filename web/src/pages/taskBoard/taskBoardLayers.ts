import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
} from "react";
import { useLocation, useNavigate } from "@/lib/routing";

export const BOARD_OPEN_ITEM_PARAM = "detail";

interface Layer {
  kind: "panel" | "modal" | "sheet" | "sidebar";
  id: string;
  // Selection local to a history entry, separate from the public detail parameter.
  selection?: string;
  fromLinkedPanel?: boolean;
}
const EMPTY_LAYERS: Layer[] = [];

export function boardTabEntryKey(location: ReturnType<typeof useLocation>): string {
  const key = location.state?.taskBoardTabKey;
  return typeof key === "string" ? key : location.key;
}

export function isTaskBoardSidebarEntry(state: unknown): boolean {
  return (
    (state as { taskBoardLayers?: Layer[] } | null)?.taskBoardLayers?.at(-1)?.kind === "sidebar"
  );
}

export function taskBoardSidebarState(location: ReturnType<typeof useLocation>) {
  const existing: Layer[] = location.state?.taskBoardLayers ?? EMPTY_LAYERS;
  return {
    ...location.state,
    taskBoardLayers: [...existing, { kind: "sidebar" as const, id: "app" }],
    taskBoardTabKey: boardTabEntryKey(location),
  };
}

export function useTaskBoardLayers(canonicalSearch?: string) {
  const location = useLocation();
  const navigate = useNavigate();
  const historyLayers: Layer[] = location.state?.taskBoardLayers ?? EMPTY_LAYERS;
  const activeModals = useRef(new Set<string>());
  const last = historyLayers.at(-1);
  // A retired modal still occupies a browser entry. Ignore its UI without
  // moving the browser, so Forward can reach any later destination.
  const retiredModal = last?.kind === "modal" && !activeModals.current.has(last.id);
  const layers = retiredModal ? historyLayers.slice(0, -1) : historyLayers;
  const params = new URLSearchParams(location.search);
  const currentSearch = params.toString();
  const item = params.get(BOARD_OPEN_ITEM_PARAM);
  const panelIndex = layers.findIndex(({ kind }) => kind === "panel");
  const top = layers.at(-1);
  const forgetModal = useCallback((id: string) => {
    activeModals.current.delete(id);
  }, []);
  const pending = useRef<{ from: string | null; finish: () => void } | null>(null);

  useEffect(() => {
    const transition = pending.current;
    if (transition && transition.from !== location.key) {
      pending.current = null;
      transition.finish();
      return;
    }
    if (canonicalSearch !== undefined && canonicalSearch !== currentSearch) {
      navigate(
        { pathname: location.pathname, hash: location.hash, search: canonicalSearch },
        {
          replace: true,
          state: { ...location.state, taskBoardTabKey: boardTabEntryKey(location) },
        },
      );
    }
  }, [canonicalSearch, currentSearch, location, navigate]);

  function write(
    next: Layer[],
    detail: string | null,
    replace: boolean,
    hash = location.hash,
    search = canonicalSearch ?? location.search,
    tabKey: string | null = boardTabEntryKey(location),
  ) {
    const query = new URLSearchParams(search);
    if (detail === null) query.delete(BOARD_OPEN_ITEM_PARAM);
    else query.set(BOARD_OPEN_ITEM_PARAM, detail);
    navigate(
      { pathname: location.pathname, search: query.toString(), hash },
      { replace, state: { ...location.state, taskBoardLayers: next, taskBoardTabKey: tabKey } },
    );
  }

  // Rewind first so the next push discards the dismissed layers from the forward stack.
  function rewind(count: number, finish?: () => void) {
    if (pending.current) return;
    if (count === 0) {
      finish?.();
      return;
    }
    if (finish) pending.current = { from: location.key, finish };
    navigate(-count);
  }

  function openPanel(id: string, origin: "page" | "panel" | "replace", selection?: string) {
    if (item === id && top?.kind !== "modal" && top?.selection === selection) return;
    const entry: Layer = {
      kind: "panel",
      id,
      selection,
      fromLinkedPanel: panelIndex < 0 && item !== null,
    };
    if (top?.kind === "modal") {
      write([...layers.slice(0, -1), entry], id, true);
    } else if (origin === "panel") {
      write([...layers, entry], id, retiredModal);
    } else if (
      origin === "page" &&
      panelIndex >= 0 &&
      (selection !== undefined || layers[panelIndex].selection !== undefined)
    ) {
      // Starting a different selection retires its entire predecessor, including
      // any child detail still in Forward. Replacing just the parent mixes them.
      entry.fromLinkedPanel = layers[panelIndex].fromLinkedPanel;
      rewind(historyLayers.length - panelIndex, () =>
        write([...layers.slice(0, panelIndex), entry], id, false),
      );
    } else if (panelIndex >= 0) {
      const keep = origin === "replace" ? layers.length : panelIndex + 1;
      entry.fromLinkedPanel = layers[keep - 1].fromLinkedPanel;
      rewind(historyLayers.length - keep, () =>
        write([...layers.slice(0, keep - 1), entry], id, true),
      );
    } else if (item !== null && selection === undefined) {
      write(layers, id, true);
    } else {
      write([...layers, entry], id, retiredModal);
    }
  }

  function closePanel() {
    if (panelIndex < 0) {
      rewind(Number(retiredModal), () => write(layers, null, true));
      return;
    }
    const beforePanel = layers.slice(0, panelIndex);
    const opensFromDeepLink = layers[panelIndex].fromLinkedPanel;
    rewind(
      historyLayers.length - panelIndex,
      opensFromDeepLink ? () => write(beforePanel, null, true) : undefined,
    );
  }

  function changeTab(hash: string, search = location.search, replace = false) {
    if (
      hash === location.hash &&
      search.replace(/^\?/, "") === location.search.replace(/^\?/, "") &&
      !item &&
      historyLayers.length === 0
    )
      return;
    const linked = layers[0]?.fromLinkedPanel ?? (layers.length === 0 && item !== null);
    rewind(historyLayers.length, () => {
      if (!replace && linked) {
        // A shared URL may already contain a panel, with no clean entry to rewind to.
        pending.current = { from: null, finish: () => write([], null, false, hash, search, null) };
        write([], null, true);
      } else {
        write([], null, replace, hash, search, null);
      }
    });
  }

  function openLayer(kind: "modal" | "sheet" | "sidebar", id: string) {
    if (layers.some((layer) => layer.kind === kind)) return;
    if (kind === "modal") activeModals.current.add(id);
    write(
      [...layers, { kind, id, fromLinkedPanel: layers.length === 0 && item !== null }],
      item,
      retiredModal,
    );
  }

  return {
    item,
    selection: layers.findLast((layer) => layer.kind === "panel")?.selection,
    top,
    hasSheet: layers.some((layer) => layer.kind === "sheet"),
    canStepBack:
      top?.kind === "panel" &&
      (panelIndex < layers.length - 1 ||
        top.fromLinkedPanel === true ||
        layers[panelIndex - 1]?.kind === "sheet"),
    openPanel,
    closePanel,
    closeTop: () => rewind(top ? (retiredModal ? 2 : 1) : 0),
    changeTab,
    openLayer,
    forgetModal,
  };
}

export const BoardLayers = createContext<ReturnType<typeof useTaskBoardLayers> | null>(null);

export function useBoardModal() {
  const layers = useContext(BoardLayers);
  const id = useId();
  const forgetModal = layers?.forgetModal;
  useLayoutEffect(() => () => forgetModal?.(id), [forgetModal, id]);
  const current = useRef(layers);
  useLayoutEffect(() => {
    current.current = layers;
    return () => {
      current.current = null;
    };
  }, [layers]);
  const close = useCallback(() => {
    const active = current.current;
    if (active?.top?.kind === "modal" && active.top.id === id) {
      active.forgetModal(id);
      active.closeTop();
    }
  }, [id]);
  const open = useCallback(() => current.current?.openLayer("modal", id), [id]);
  return {
    visible: layers === null || (layers.top?.kind === "modal" && layers.top.id === id),
    open,
    close,
  };
}
