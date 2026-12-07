// Annotate mode for an image or PDF preview: publishes the toolbar toggle,
// binds the mode shortcut and Escape, holds the box waiting for its note, and
// saves through the same core as HTML annotations.

import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Comment } from "@/hooks/useComments";
import { eventMatchesShortcutAction } from "@/lib/keyboardShortcutPreferences";
import {
  type ElementAnchorSurface,
  type ElementAnchorV1,
  clampElementAnchor,
  decodeElementAnchor,
  isElementAnchor,
} from "../annotationAnchor";
import type { ActiveSelection } from "../codeViewerHelpers";
import type { AnnotateControl } from "../HtmlCommentViewer";
import type { SurfaceBox } from "./surfaceCrop";
import { type AnnotationScreenshot, useAnnotationSubmit } from "./useAnnotationSubmit";

/** A drawn box waiting for its note. */
export interface SurfacePick {
  anchor: ElementAnchorV1;
  screenshot: AnnotationScreenshot | null;
  /** The box in the preview container's CSS px, for placing the note box. */
  rect: { x: number; y: number; w: number; h: number };
  /** The box as fractions of its surface, outlined while the note box is open. */
  box: SurfaceBox;
  surface: ElementAnchorSurface;
  label: string;
}

/** A saved surface annotation of this file, numbered in reading order. */
export interface SurfaceAnnotation {
  id: string;
  n: number;
  box: SurfaceBox;
  surface: ElementAnchorSurface;
}

export function surfaceLabel(surface: ElementAnchorSurface): string {
  return surface.type === "pdf" ? `PDF page ${surface.page} region` : "image region";
}

/** The canonical region anchor for a box on an image or PDF page; null if it does not validate. */
export function buildSurfaceAnchor(input: {
  surface: ElementAnchorSurface;
  box: SurfaceBox;
  /** The surface's own size (image natural px or PDF page CSS px). */
  width: number;
  height: number;
  /** Text inside the box (PDF text layer); empty for images. */
  text: string;
}): ElementAnchorV1 | null {
  const text = input.text.replace(/\s+/g, " ").trim().slice(0, 500);
  const anchor = clampElementAnchor({
    v: 1,
    kind: "region",
    page: {
      url: "",
      title: "",
      vw: input.width,
      vh: input.height,
      sx: 0,
      sy: 0,
      dpr: window.devicePixelRatio || 1,
    },
    target: { label: surfaceLabel(input.surface), text },
    rect: input.box,
    region: input.box,
    selectedText: text,
    console: [],
    network: [],
    screenshot: null,
    surface: input.surface,
  });
  return anchor?.surface ? anchor : null;
}

/** This path's surface annotations in reading order (page, top, left). */
export function surfaceAnnotations(comments: Comment[], path: string): SurfaceAnnotation[] {
  const entries: { id: string; start: number; box: SurfaceBox; surface: ElementAnchorSurface }[] =
    [];
  for (const c of comments) {
    if (c.path !== path || !isElementAnchor(c.anchor_content)) continue;
    const anchor = decodeElementAnchor(c.anchor_content);
    if (!anchor?.surface || !anchor.region) continue;
    entries.push({ id: c.id, start: c.start_index, box: anchor.region, surface: anchor.surface });
  }
  entries.sort((a, b) => a.start - b.start);
  return entries.map((entry, index) => ({
    id: entry.id,
    n: index + 1,
    box: entry.box,
    surface: entry.surface,
  }));
}

/** What CodeViewer hands an image or PDF viewer so it can take annotations. */
export interface SurfaceAnnotationProps {
  sessionId: string;
  canEdit: boolean;
  comments: Comment[];
  activeCommentId?: string | null;
  onSetActiveSelection: (sel: ActiveSelection | null) => void;
  onAnnotateControlChange?: (control: AnnotateControl | null) => void;
  onAnnotationStacked?: () => void;
}

/** Activate a saved annotation, as a marker click in the HTML preview does. */
export function selectSurfaceComment(
  comments: Comment[],
  commentId: string,
  onSetActiveSelection: (sel: ActiveSelection | null) => void,
): void {
  const comment = comments.find((c) => c.id === commentId);
  if (!comment) return;
  onSetActiveSelection({
    start_index: comment.start_index,
    end_index: comment.end_index,
    anchor_content: comment.anchor_content ?? "",
    comment_id: comment.id,
  });
}

export interface UseSurfaceAnnotateArgs {
  sessionId: string;
  path: string;
  comments: Comment[];
  canEdit: boolean;
  /** The surface has rendered and can take a box. */
  ready: boolean;
  /** The preview container; the shortcut and Escape act only while it is visible. */
  containerRef: RefObject<HTMLElement | null>;
  onAnnotateControlChange?: (control: AnnotateControl | null) => void;
  onAnnotationStacked?: () => void;
}

export interface UseSurfaceAnnotateResult {
  on: boolean;
  toggle: () => void;
  pendingPick: SurfacePick | null;
  /** Hold a drawn box for its note; ignored while one is open or the mode is off. */
  pick: (pick: SurfacePick) => void;
  submit: (note: string, action: "stack" | "send") => void;
  cancel: () => void;
}

export function useSurfaceAnnotate({
  sessionId,
  path,
  comments,
  canEdit,
  ready,
  containerRef,
  onAnnotateControlChange,
  onAnnotationStacked,
}: UseSurfaceAnnotateArgs): UseSurfaceAnnotateResult {
  const [on, setOn] = useState(false);
  const [pendingPick, setPendingPick] = useState<SurfacePick | null>(null);
  const submitAnnotation = useAnnotationSubmit({
    sessionId,
    path,
    comments,
    onStacked: onAnnotationStacked,
  });

  const shown = ready && canEdit;
  const onRef = useRef(on);
  onRef.current = on;
  const pendingRef = useRef(pendingPick);
  pendingRef.current = pendingPick;
  const controlChangeRef = useRef(onAnnotateControlChange);
  controlChangeRef.current = onAnnotateControlChange;

  const setMode = useCallback((next: boolean) => {
    setOn(next);
    if (!next) setPendingPick(null);
  }, []);

  const toggle = useCallback(() => setMode(!onRef.current), [setMode]);

  // The mode and an open box belong to the file and session they started in.
  useEffect(() => {
    setMode(false);
  }, [sessionId, path, setMode]);

  useEffect(() => {
    if (!shown && onRef.current) setMode(false);
  }, [shown, setMode]);

  useEffect(() => {
    controlChangeRef.current?.(shown ? { on, toggle } : null);
  }, [shown, on, toggle]);
  useEffect(() => () => controlChangeRef.current?.(null), []);

  const visible = useCallback(
    () => (containerRef.current?.getClientRects().length ?? 0) > 0,
    [containerRef],
  );

  // Mode shortcut, as in the HTML preview.
  useEffect(() => {
    if (!shown) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || !eventMatchesShortcutAction(event, "toggleAnnotationMode")) return;
      if (!visible()) return;
      event.preventDefault();
      toggle();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [shown, toggle, visible]);

  // Escape closes the open box, else leaves the mode. Capture phase, so the
  // viewer's own Escape (close the tab) never sees it; the note box keeps its
  // own Escape.
  useEffect(() => {
    if (!on) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || !visible()) return;
      const target = event.target;
      if (target instanceof Element && target.closest('[data-testid="annotation-composer"]')) {
        return;
      }
      event.preventDefault();
      if (pendingRef.current) setPendingPick(null);
      else setMode(false);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [on, setMode, visible]);

  const pick = useCallback((next: SurfacePick) => {
    if (!onRef.current || pendingRef.current) return;
    setPendingPick(next);
  }, []);

  const submit = useCallback(
    (note: string, action: "stack" | "send") => {
      const picked = pendingRef.current;
      if (!picked) return;
      setPendingPick(null);
      submitAnnotation(picked.anchor, picked.screenshot, note, action);
    },
    [submitAnnotation],
  );

  const cancel = useCallback(() => setPendingPick(null), []);

  return useMemo(
    () => ({ on, toggle, pendingPick, pick, submit, cancel }),
    [on, toggle, pendingPick, pick, submit, cancel],
  );
}
