// A Browser tab page's annotation as a stored element anchor, so it lists, stacks and
// sends with the file preview's annotations. Everything here comes from the page, so the
// anchor goes through the same clamp as an HTML preview's pick.
import type { DesignModeElement } from "@/lib/designModePrompt";
import { type ElementAnchorV1, clampElementAnchor } from "@/shell/annotationAnchor";
import type { SurfaceBox } from "@/shell/annotate/surfaceCrop";
import type { Hit } from "../core/designToolsStore";
import { elementTag } from "../core/toolActions";
import { browserCommentPath } from "./commentPath";

/** A box in the page's viewport, CSS px. */
export interface PageBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

const MAX_SELECTOR_CLASSES = 3;
const MAX_TEXT = 500;

/** The element's id without the shell's leading "#". */
function bareId(element: DesignModeElement): string {
  return (element.id ?? "").replace(/^#/, "");
}

/** A short selector from the element's tag, id and first classes (the shell sends "#id", ".a.b"). */
export function elementSelector(element: DesignModeElement): string {
  const tag = (element.tag || "").toLowerCase();
  const id = bareId(element) ? `#${bareId(element)}` : "";
  const classes = (element.classes ?? "")
    .split(/[\s.]+/)
    .filter(Boolean)
    .slice(0, MAX_SELECTOR_CLASSES)
    .map((name) => `.${name}`)
    .join("");
  return `${tag}${id}${classes}`;
}

/** `box` as fractions of the viewport, clamped to it; null when nothing is left. */
export function viewportFraction(
  box: PageBox,
  viewport: { width: number; height: number },
): SurfaceBox | null {
  const { width, height } = viewport;
  if (!(width > 0 && height > 0)) return null;
  const clamp = (value: number) => Math.min(1, Math.max(0, value));
  const x1 = clamp(box.x / width);
  const y1 = clamp(box.y / height);
  const x2 = clamp((box.x + box.w) / width);
  const y2 = clamp((box.y + box.h) / height);
  if (!(x2 > x1 && y2 > y1)) return null;
  return { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
}

/** The label the note box, the comments list and the chat card show. */
export function browserAnnotationLabel(kind: "element" | "region", hit: Hit | null): string {
  if (kind === "element") return hit ? elementTag(hit.element) : "element";
  return hit ? `page region near ${elementTag(hit.element)}` : "page region";
}

/**
 * The anchor for a pick on the page at `url`: an element (`hit` is the element) or a box
 * (`hit` is the element at its centre, for context). Null when the page isn't http(s)
 * or the pick doesn't validate.
 */
export function buildBrowserAnchor(input: {
  url: string;
  kind: "element" | "region";
  box: PageBox;
  hit: Hit | null;
  viewport: { width: number; height: number };
}): ElementAnchorV1 | null {
  const { kind, box, hit, viewport } = input;
  if (!browserCommentPath(input.url)) return null;
  const element = hit?.element ?? {};
  const text = (element.text ?? "").replace(/\s+/g, " ").trim().slice(0, MAX_TEXT);
  const rect = { x: box.x, y: box.y, w: box.w, h: box.h };
  return clampElementAnchor({
    v: 1,
    kind,
    page: {
      url: input.url,
      title: "",
      vw: viewport.width,
      vh: viewport.height,
      sx: 0,
      sy: 0,
      dpr: window.devicePixelRatio || 1,
    },
    target: {
      label: browserAnnotationLabel(kind, hit),
      css: hit && kind === "element" ? elementSelector(element) : "",
      tag: (element.tag ?? "").toLowerCase(),
      id: bareId(element),
      role: element.role ?? "",
      ariaLabel: element.ariaLabel ?? "",
      text,
    },
    rect,
    region: kind === "region" ? rect : null,
    selectedText: "",
    console: [],
    network: [],
    screenshot: null,
  });
}
