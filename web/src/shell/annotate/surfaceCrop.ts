// JPEG crop of a box drawn on an image or a rendered PDF page, with the box
// stroked in, so the agent sees exactly what was marked. Mirrors the in-frame
// crop runtime's caps (long edge, JPEG quality ladder, decoded byte cap).

/** A box as fractions (0–1) of its surface. */
export interface SurfaceBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface SurfaceCrop {
  dataUrl: string;
  width: number;
  height: number;
}

const MARGIN_PX = 16;
const MAX_LONG_EDGE = 1600;
const MAX_DATA_BYTES = 2 * 1024 * 1024;
const JPEG_QUALITIES = [0.85, 0.7, 0.5];
const MARK_COLOR = "#c15f3c";
const MARK_WIDTH = 2;

/** Source-pixel clip (box plus margin, inside the source) and the box within it. */
export function surfaceCropGeometry(
  sourceWidth: number,
  sourceHeight: number,
  box: SurfaceBox,
): {
  clip: { x: number; y: number; w: number; h: number };
  mark: { x: number; y: number; w: number; h: number };
  scale: number;
} | null {
  if (!(sourceWidth > 0 && sourceHeight > 0)) return null;
  const markX = box.x * sourceWidth;
  const markY = box.y * sourceHeight;
  const markW = box.w * sourceWidth;
  const markH = box.h * sourceHeight;
  if (!(markW > 0 && markH > 0)) return null;
  const left = Math.max(0, Math.floor(markX - MARGIN_PX));
  const top = Math.max(0, Math.floor(markY - MARGIN_PX));
  const right = Math.min(sourceWidth, Math.ceil(markX + markW + MARGIN_PX));
  const bottom = Math.min(sourceHeight, Math.ceil(markY + markH + MARGIN_PX));
  const clip = { x: left, y: top, w: right - left, h: bottom - top };
  if (!(clip.w > 0 && clip.h > 0)) return null;
  const scale = Math.min(1, MAX_LONG_EDGE / Math.max(clip.w, clip.h));
  return { clip, mark: { x: markX, y: markY, w: markW, h: markH }, scale };
}

function encodeJpeg(canvas: HTMLCanvasElement): string | null {
  for (const quality of JPEG_QUALITIES) {
    const dataUrl = canvas.toDataURL("image/jpeg", quality);
    const base64 = dataUrl.slice(dataUrl.indexOf(",") + 1);
    if (Math.floor((base64.length * 3) / 4) <= MAX_DATA_BYTES) return dataUrl;
  }
  return null;
}

/** JPEG crop of `box` (+16 px margin, box stroked) from an image or canvas; null on failure. */
export function cropSurfaceRegion(
  source: CanvasImageSource,
  sourceWidth: number,
  sourceHeight: number,
  box: SurfaceBox,
): SurfaceCrop | null {
  const geometry = surfaceCropGeometry(sourceWidth, sourceHeight, box);
  if (!geometry) return null;
  const { clip, mark, scale } = geometry;
  try {
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(clip.w * scale));
    canvas.height = Math.max(1, Math.round(clip.h * scale));
    const context = canvas.getContext("2d");
    if (!context) return null;
    // JPEG has no alpha: paint white under transparent images.
    context.fillStyle = "#ffffff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(source, clip.x, clip.y, clip.w, clip.h, 0, 0, canvas.width, canvas.height);
    const x = (mark.x - clip.x) * scale;
    const y = (mark.y - clip.y) * scale;
    const w = mark.w * scale;
    const h = mark.h * scale;
    context.strokeStyle = MARK_COLOR;
    context.lineWidth = MARK_WIDTH;
    context.strokeRect(x + MARK_WIDTH / 2, y + MARK_WIDTH / 2, w - MARK_WIDTH, h - MARK_WIDTH);
    const dataUrl = encodeJpeg(canvas);
    if (!dataUrl) return null;
    return { dataUrl, width: canvas.width, height: canvas.height };
  } catch {
    // A tainted canvas or an undecodable source: save without a screenshot.
    return null;
  }
}
