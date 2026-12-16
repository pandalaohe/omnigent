// Annotate on a Browser tab's page the way a file preview is annotated: click an element
// or drag a box, write the note in the same box (Stack / Send), and keep the notes in the
// session's comments for this page. Rendered in the overlay above the native page.
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { useComments } from "@/hooks/useComments";
import { browserViewOwnerId } from "@/lib/browserTabs";
import { cn } from "@/lib/utils";
import { AnnotationComposer } from "@/shell/AnnotationComposer";
import type { ElementAnchorV1 } from "@/shell/annotationAnchor";
import { RegionSelectLayer } from "@/shell/annotate/RegionSelectLayer";
import { cropSurfaceRegion, type SurfaceBox } from "@/shell/annotate/surfaceCrop";
import {
  type AnnotationScreenshot,
  type AnnotationSubmitAction,
  useAnnotationSubmit,
} from "@/shell/annotate/useAnnotationSubmit";
import { designPlatform } from "../core/designPlatform";
import { closeTool, useTabTools, type Hit } from "../core/designToolsStore";
import { errorText, hitAt } from "../core/toolActions";
import { isSessionEnded, toolSession, type ToolSession } from "../core/toolSession";
import { ElementOutline, LAYER_Z, PickHint } from "../layerParts";
import { scrollPage, type LayerProps } from "../toolLayers";
import {
  type PageBox,
  browserAnnotationLabel,
  buildBrowserAnchor,
  viewportFraction,
} from "./browserAnchor";
import { BrowserCommentSender } from "./BrowserComments";
import { browserCommentPath } from "./commentPath";

export interface BrowserAnnotateLayerProps extends LayerProps {
  /** After a Stack save, while the pane still shows this page. */
  onStacked?: () => void;
}

/** A pick waiting for its note. */
interface PendingPick {
  anchor: ElementAnchorV1;
  screenshot: AnnotationScreenshot | null;
  label: string;
  box: PageBox;
  hit: Hit | null;
}

const NOT_A_WEB_PAGE = "Annotate keeps notes for web pages (http or https) only.";
const PICK_FAILED = "Couldn't read that part of the page. Try again.";

async function loadImage(file: File): Promise<HTMLImageElement> {
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    return image;
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** The page alone, cropped round `box` with the box drawn in; null when it can't be taken. */
async function cropPage(tabId: string, box: SurfaceBox): Promise<AnnotationScreenshot | null> {
  try {
    const file = await designPlatform(tabId).capture.screenshot(tabId, []);
    const image = await loadImage(file);
    return cropSurfaceRegion(image, image.naturalWidth, image.naturalHeight, box);
  } catch {
    return null;
  }
}

/** The open Annotate tool's session; closes the tool, saying why, when the page can't run it. */
function useAnnotateSession(tabId: string, onNotice: (message: string) => void) {
  const { session: id } = useTabTools(tabId);
  const live = toolSession(tabId);
  const session = live?.id === id ? live : null;
  useEffect(() => {
    if (!session) return;
    session.page().catch((error: unknown) => {
      if (isSessionEnded(error)) return;
      session.close();
      onNotice(errorText(error));
    });
  }, [session, onNotice]);
  return session;
}

function StackingAnnotateLayer({
  tabId,
  url,
  rect,
  onNotice,
  onStacked,
}: BrowserAnnotateLayerProps) {
  const session = useAnnotateSession(tabId, onNotice);
  const sessionId = browserViewOwnerId(tabId);
  const path = browserCommentPath(url);
  const { data: comments = [] } = useComments(path ? sessionId : undefined, path || undefined);
  const submitAnnotation = useAnnotationSubmit({ sessionId, path, comments, onStacked });
  const layerRef = useRef<HTMLDivElement | null>(null);
  const [hover, setHover] = useState<Hit | null>(null);
  const [pending, setPending] = useState<PendingPick | null>(null);
  const [busy, setBusy] = useState(false);
  const hovering = useRef(false);
  const nextPoint = useRef<{ x: number; y: number } | null>(null);

  useEffect(() => {
    if (!path) onNotice(NOT_A_WEB_PAGE);
  }, [path, onNotice]);

  // One hit test at a time, each at the latest point the pointer moved to.
  const updateHover = async (event: ReactPointerEvent<HTMLDivElement>) => {
    if (pending || busy || !session || !rect) return;
    // While a box is being dragged the outline would only flicker under it.
    if (event.buttons !== 0) {
      nextPoint.current = null;
      setHover(null);
      return;
    }
    nextPoint.current = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    if (hovering.current) return;
    hovering.current = true;
    try {
      while (nextPoint.current && !session.isEnded) {
        const { x, y } = nextPoint.current;
        nextPoint.current = null;
        // oxlint-disable-next-line no-await-in-loop -- one hit test at a time
        const hit = await hitAt(session, x, y);
        if (!session.isEnded) setHover(hit);
      }
    } finally {
      hovering.current = false;
    }
  };

  /** Turn a pick into its anchor and crop, then open the note box for it. */
  const hold = async (
    current: ToolSession,
    kind: "element" | "region",
    box: PageBox,
    hit: Hit | null,
  ) => {
    if (!rect) return;
    const viewport = { width: rect.width, height: rect.height };
    const fraction = viewportFraction(box, viewport);
    const anchor = fraction ? buildBrowserAnchor({ url, kind, box, hit, viewport }) : null;
    if (!fraction || !anchor) {
      onNotice(path ? PICK_FAILED : NOT_A_WEB_PAGE);
      return;
    }
    const screenshot = await cropPage(current.tabId, fraction);
    if (current.isEnded) return;
    setHover(null);
    setPending({ anchor, screenshot, label: browserAnnotationLabel(kind, hit), box, hit });
  };

  const run = (work: (current: ToolSession) => Promise<void>) => {
    if (!session || pending || busy) return;
    setBusy(true);
    void work(session).finally(() => {
      if (!session.isEnded) setBusy(false);
    });
  };

  const pickElement = (point: { x: number; y: number }) =>
    run(async (current) => {
      const hit = await hitAt(current, point.x, point.y);
      if (current.isEnded) return;
      if (!hit) {
        onNotice(PICK_FAILED);
        return;
      }
      const box = { x: hit.rect.x, y: hit.rect.y, w: hit.rect.width, h: hit.rect.height };
      await hold(current, "element", box, hit);
    });

  const pickRegion = (fraction: SurfaceBox) =>
    run(async (current) => {
      if (!rect) return;
      const box = {
        x: fraction.x * rect.width,
        y: fraction.y * rect.height,
        w: fraction.w * rect.width,
        h: fraction.h * rect.height,
      };
      // The element at the box's centre names what the box is on.
      const hit = await hitAt(current, box.x + box.w / 2, box.y + box.h / 2);
      if (current.isEnded) return;
      await hold(current, "region", box, hit);
    });

  const submit = (note: string, action: AnnotationSubmitAction) => {
    const picked = pending;
    if (!picked) return;
    setPending(null);
    submitAnnotation(picked.anchor, picked.screenshot, note, action);
  };

  if (!rect) return null;
  const pendingFraction = pending
    ? viewportFraction(pending.box, { width: rect.width, height: rect.height })
    : null;
  return (
    <>
      <div
        ref={layerRef}
        data-testid="annotate-layer"
        data-stack="true"
        className={cn(LAYER_Z, "fixed", busy ? "cursor-wait" : "cursor-crosshair")}
        style={{ left: rect.left, top: rect.top, width: rect.width, height: rect.height }}
        onPointerMove={(event) => void updateHover(event)}
        onPointerLeave={() => {
          if (!pending) setHover(null);
        }}
        onWheel={(event) => {
          // Not while a pick is being read: its crop must show what was picked.
          if (!pending && !busy && session) scrollPage(session, event, rect);
        }}
      >
        <RegionSelectLayer
          active={!!path && !!session && !pending && !busy}
          saved={[]}
          pending={pending?.anchor.kind === "region" ? pendingFraction : null}
          onBox={(box) => pickRegion(box)}
          onTap={(point) => pickElement(point)}
          onSelectSaved={() => undefined}
        />
        {pending?.anchor.kind === "element" ? (
          <ElementOutline
            hit={{
              element: pending.hit?.element ?? {},
              rect: {
                x: pending.box.x,
                y: pending.box.y,
                width: pending.box.w,
                height: pending.box.h,
              },
            }}
            picked
          />
        ) : (
          !pending && hover && <ElementOutline hit={hover} picked={false} />
        )}
        {pending && (
          <AnnotationComposer
            key={`${pending.box.x},${pending.box.y},${pending.box.w},${pending.box.h}`}
            label={pending.label}
            viewportRect={pending.box}
            previewRef={layerRef}
            iframe={null}
            onSubmit={submit}
            onCancel={() => setPending(null)}
          />
        )}
      </div>
      {!pending && (
        <PickHint
          rect={rect}
          text="Click an element or drag a box"
          onClose={() => closeTool(tabId)}
        />
      )}
    </>
  );
}

/** Annotate's stacking layer, with the session's comment sender bound for its Send. */
export function BrowserAnnotateLayer(props: BrowserAnnotateLayerProps) {
  return (
    <BrowserCommentSender sessionId={browserViewOwnerId(props.tabId)}>
      <StackingAnnotateLayer {...props} />
    </BrowserCommentSender>
  );
}
