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
  fromLinkedPanel?: boolean;
}
const EMPTY_LAYERS: Layer[] = [];

export function isTaskBoardSidebarEntry(state: unknown): boolean {
  return (
    (state as { taskBoardLayers?: Layer[] } | null)?.taskBoardLayers?.at(-1)?.kind === "sidebar"
  );
}

export function useTaskBoardLayers() {
  const location = useLocation();
  const navigate = useNavigate();
  const layers: Layer[] = location.state?.taskBoardLayers ?? EMPTY_LAYERS;
  const params = new URLSearchParams(location.search);
  const item = params.get(BOARD_OPEN_ITEM_PARAM);
  const panelIndex = layers.findIndex(({ kind }) => kind === "panel");
  const top = layers.at(-1);
  const pending = useRef<{ from: string | null; finish: () => void } | null>(null);

  useEffect(() => {
    const transition = pending.current;
    if (transition && transition.from !== location.key) {
      pending.current = null;
      transition.finish();
    }
  }, [location.key]);

  function write(
    next: Layer[],
    detail: string | null,
    replace: boolean,
    hash = location.hash,
    search = location.search,
  ) {
    const query = new URLSearchParams(search);
    if (detail === null) query.delete(BOARD_OPEN_ITEM_PARAM);
    else query.set(BOARD_OPEN_ITEM_PARAM, detail);
    navigate(
      { pathname: location.pathname, search: query.toString(), hash },
      { replace, state: { ...location.state, taskBoardLayers: next } },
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

  function openPanel(id: string, origin: "page" | "panel" | "replace") {
    if (item === id && top?.kind !== "modal") return;
    const entry: Layer = { kind: "panel", id, fromLinkedPanel: panelIndex < 0 && item !== null };
    if (top?.kind === "modal") {
      write([...layers.slice(0, -1), entry], id, true);
    } else if (origin === "panel") {
      write([...layers, entry], id, false);
    } else if (panelIndex >= 0) {
      const keep = origin === "replace" ? layers.length : panelIndex + 1;
      entry.fromLinkedPanel = layers[keep - 1].fromLinkedPanel;
      rewind(layers.length - keep, () => write([...layers.slice(0, keep - 1), entry], id, true));
    } else if (item !== null) {
      write(layers, id, true);
    } else {
      write([...layers, entry], id, false);
    }
  }

  function closePanel() {
    if (panelIndex < 0) {
      write(layers, null, true);
      return;
    }
    const beforePanel = layers.slice(0, panelIndex);
    const opensFromDeepLink = layers[panelIndex].fromLinkedPanel;
    rewind(
      layers.length - panelIndex,
      opensFromDeepLink ? () => write(beforePanel, null, true) : undefined,
    );
  }

  function changeTab(hash: string, search = location.search, replace = false) {
    if (
      hash === location.hash &&
      search.replace(/^\?/, "") === location.search.replace(/^\?/, "") &&
      !item &&
      layers.length === 0
    )
      return;
    const linked = layers[0]?.fromLinkedPanel ?? (layers.length === 0 && item !== null);
    rewind(layers.length, () => {
      if (!replace && linked) {
        // A shared URL may already contain a panel, with no clean entry to rewind to.
        pending.current = { from: null, finish: () => write([], null, false, hash, search) };
        write([], null, true);
      } else {
        write([], null, replace, hash, search);
      }
    });
  }

  function openLayer(kind: "modal" | "sheet" | "sidebar", id: string) {
    if (layers.some((layer) => layer.kind === kind)) return;
    write(
      [...layers, { kind, id, fromLinkedPanel: layers.length === 0 && item !== null }],
      item,
      false,
    );
  }

  return {
    item,
    top,
    canStepBack:
      top?.kind === "panel" && (panelIndex < layers.length - 1 || top.fromLinkedPanel === true),
    openPanel,
    closePanel,
    closeTop: () => rewind(layers.length ? 1 : 0),
    changeTab,
    openLayer,
  };
}

export const BoardLayers = createContext<ReturnType<typeof useTaskBoardLayers> | null>(null);

export function useBoardModal() {
  const layers = useContext(BoardLayers);
  const id = useId();
  const current = useRef(layers);
  useLayoutEffect(() => {
    current.current = layers;
    return () => {
      current.current = null;
    };
  }, [layers]);
  const close = useCallback(() => {
    const active = current.current;
    if (active?.top?.kind === "modal" && active.top.id === id) active.closeTop();
  }, [id]);
  const open = useCallback(() => current.current?.openLayer("modal", id), [id]);
  return {
    visible: layers === null || (layers.top?.kind === "modal" && layers.top.id === id),
    open,
    close,
  };
}
