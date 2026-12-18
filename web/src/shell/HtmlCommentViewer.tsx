// Comment-enabled HTML preview: renders agent-generated HTML in the same
// sandboxed iframe as the read-only preview, but injects a bridge script so
// users can select rendered text and attach review comments — parity with the
// Markdown (TipTap) and code (Monaco/Shiki) comment surfaces.
//
// The iframe stays sandboxed WITHOUT `allow-same-origin` (see
// HTML_PANEL_SANDBOX / HTML_PREVIEW_SANDBOX), so the parent can't touch its DOM
// directly. All selection capture and highlight painting happens inside the
// iframe via the injected bridge, relayed over a private MessageChannel. See
// htmlCommentBridge.ts for the protocol and trust model.
//
// In standalone panel previews the artifact response supplies the frame and
// comment source. Its artifact URL remains the base for relative links.
// Embed mode uses the client-injected srcdoc from workspace content.
// Embedded hosts may supply their own isolated frame.

import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { AddCommentShortcutKeys } from "./CommentSelectionActions";
import { isVisibleCommentSurface, suppressAddCommentRepeats } from "./useAddCommentShortcut";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { MessageSquarePlusIcon } from "lucide-react";
import type { Comment } from "@/hooks/useComments";
import { useCanEdit } from "@/hooks/usePermissions";
import {
  artifactErrorMessage,
  type ArtifactEntry,
  fetchArtifactEntry,
  fetchArtifactSource,
  useArtifactEntry,
} from "@/hooks/useArtifactLink";
import { resolveChatFilePath } from "@/hooks/useWorkspaceChangedFiles";
import { useIsEmbedded } from "@/lib/embedded";
import { getEmbedRoot, getOmnigentHtmlPreviewFrame, hasOmnigentHostFetcher } from "@/lib/host";
import { withBasePath } from "@/lib/basePath";
import { randomUUID } from "@/lib/randomUUID";
import { showToast } from "@/components/ui/toast";
import { useShortcutHint } from "@/components/KeyboardShortcut";
import { isFocusInDialogOrMenu, isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import {
  KEYBOARD_SHORTCUTS_CHANGED_EVENT,
  isShortcutRecordingActive,
  resolvedShortcutChords,
} from "@/lib/keyboardShortcutPreferences";
import {
  type ActiveSelection,
  HTML_PANEL_SANDBOX,
  HTML_PREVIEW_SANDBOX,
  prepareArtifactSrcdoc,
} from "./codeViewerHelpers";
import { useFileViewer, useWorkspacePaths } from "./FileViewerContext";
import {
  anchorOccurrence,
  BRIDGE_MSG,
  BRIDGE_SOURCE,
  injectCommentBridge,
  parseBridgeMessage,
} from "./htmlCommentBridge";
import { AnnotationComposer } from "./AnnotationComposer";
import {
  formatHtmlPreviewZoom,
  htmlPreviewZoomStyle,
  nextHtmlPreviewZoom,
} from "./htmlPreviewZoom";
import { TruncatedBanner } from "./TruncatedBanner";
import { useHtmlAnnotate } from "./useHtmlAnnotate";
import { isElementAnchor } from "./annotationAnchor";
import { isPdfAnchor } from "./pdfCommentHelpers";
import {
  decodeRenderedTextAnchor,
  encodeRenderedTextAnchor,
  isRenderedTextAnchor,
} from "./renderedTextAnchor";
import { SCROLL_RESTORE_BUDGET_MS, getSavedScrollTop, saveScrollTop } from "./useScrollRestore";

// Force a file asset: a data: URL would be blocked by the embed's script-src CSP.
const HTML_COMMENT_BRIDGE_RUNTIME_URL = new URL(
  "../../public/omni-html-bridge.js?no-inline",
  import.meta.url,
).href;
const BRIDGE_READY_TIMEOUT_MS = 5_000;
const ZOOM_BADGE_MS = 1_500;

interface HtmlCommentViewerProps {
  conversationId: string;
  /** Opened file's path: workspace-relative, or host-absolute with a leading "/". */
  path: string;
  /** Raw HTML source — the embed (srcdoc) fallback's document and comment source. */
  /** Explicit scroll identity; otherwise derives from the conversation and path. */
  scrollKey?: string | null;
  content: string;
  truncated: boolean;
  comments: Comment[];
  activeSelection: ActiveSelection | null;
  onSetActiveSelection: (sel: ActiveSelection | null) => void;
  /** Lifts the page the frame currently displays (null once it unmounts). */
  onFrameChange?: (frame: { path: string; source: string } | null) => void;
  /** Reports the ids of rendered text or element comments that no longer resolve. */
  onAnnotationOrphansChange?: (ids: ReadonlySet<string>) => void;
  /** Lifts the annotate toggle for the panel toolbar; null when annotation is
   * unavailable or the user cannot edit. */
  onAnnotateControlChange?: (control: AnnotateControl | null) => void;
  /** Called after an annotation is stacked while this preview still shows it. */
  onAnnotationStacked?: () => void;
  /** Reports the frame's measured preferred content width once on initial ready. */
  onContentFitWidth?: (width: number | null) => void;
  /** Extra undocked width (e.g. a docked file tree) added to iframe overflow checks. */
  contentFitBaselineOffsetPx?: number;
  /** Optional caller-narrowed edit permission (falls back to session permission when omitted). */
  canEdit?: boolean;
}

/** Annotation mode state and toggle, rendered by the file panel toolbar. */
export interface AnnotateControl {
  on: boolean;
  toggle: () => void;
}

/** Floating "Add comment" button position + the resolved selection it commits. */
interface FloatingAnchor {
  x: number;
  y: number;
  start_index: number;
  end_index: number;
  anchor_content: string;
  /** Hidden until the frame re-reports the selection after a zoom reflow. */
  awaitingReflow: boolean;
}

function genNonce(): string {
  return randomUUID();
}

/** Typed comments carry their rendered quote and context back into the frame.
 * Historical source-offset comments use their old occurrence hint only when
 * the stored source slice still equals the quote. */
function commentPayload(source: string, c: Comment) {
  const anchor = c.anchor_content ?? "";
  if (!anchor || isElementAnchor(anchor) || isPdfAnchor(anchor)) return null;
  if (isRenderedTextAnchor(anchor)) {
    const rendered = decodeRenderedTextAnchor(anchor);
    return {
      id: c.id,
      anchor_content: rendered?.text ?? "",
      anchor: rendered?.kind === "html" ? rendered : null,
    };
  }
  if (c.start_index === 0 && c.end_index === 0) return { id: c.id, anchor_content: "", occ: -1 };
  if (source.slice(c.start_index, c.end_index) !== anchor)
    return { id: c.id, anchor_content: "", occ: -1 };
  return {
    id: c.id,
    anchor_content: anchor,
    occ: anchorOccurrence(source, anchor, c.start_index),
  };
}

/** Bridge payload for the active selection, or null. */
function activePayload(source: string, sel: ActiveSelection | null) {
  if (!sel) return null;
  if (!sel.anchor_content || isElementAnchor(sel.anchor_content) || isPdfAnchor(sel.anchor_content))
    return null;
  if (isRenderedTextAnchor(sel.anchor_content)) {
    const anchor = decodeRenderedTextAnchor(sel.anchor_content);
    return anchor?.kind === "html"
      ? { anchor_content: anchor.text, anchor, comment_id: sel.comment_id }
      : null;
  }
  if (sel.start_index === 0 && sel.end_index === 0) return null;
  return {
    anchor_content: sel.anchor_content,
    occ: anchorOccurrence(source, sel.anchor_content, sel.start_index),
    comment_id: sel.comment_id,
  };
}

// The bridge reports its `location.pathname`; this pulls out the path inside
// the bundle (the last segment of the route is the token).
const ARTIFACT_TAIL_RE = /\/v1\/artifacts\/[^/]+\/(.*)$/;

/** Re-mint a panel token this long before its expiry. */
const PANEL_REFRESH_LEAD_MS = 5 * 60 * 1000;

/** Largest delay `setTimeout` accepts (32-bit signed milliseconds). */
const MAX_TIMEOUT_MS = 2 ** 31 - 1;

/** Directory of the entry (posix); "/" for a root-level absolute entry. */
function bundleRoot(entryPath: string): string {
  const slash = entryPath.lastIndexOf("/");
  if (slash === -1) return "";
  if (slash === 0) return "/";
  return entryPath.slice(0, slash);
}

function joinBundlePath(root: string, rel: string): string {
  if (!root) return rel;
  if (root === "/") return `/${rel}`;
  return `${root}/${rel}`;
}

/** The page the frame is showing, derived from the bridge's `ready.pathname`. */
interface FramePage {
  /** Workspace path of the page, for comments. */
  pagePath: string;
  /** Still-encoded path within the bundle, for the source fetch URL. */
  tail: string;
}

function framePageFor(pathname: string | undefined, entryPath: string): FramePage | null {
  if (!pathname) return null;
  const match = ARTIFACT_TAIL_RE.exec(pathname);
  if (!match) return null;
  const tail = match[1];
  let decoded = tail;
  try {
    decoded = decodeURIComponent(tail);
  } catch {
    // Malformed escape — keep the raw form rather than dropping navigation.
  }
  return { pagePath: joinBundlePath(bundleRoot(entryPath), decoded), tail };
}

/** `/v1/artifacts/<token>/` prefix of a minted URL, for sibling page fetches. */
function artifactUrlPrefix(url: string): string | null {
  const match = /^(\/v1\/artifacts\/[^/]+\/)/.exec(url);
  return match ? match[1] : null;
}

/** Still-encoded bundle-relative path inside a minted artifact URL. */
function artifactTail(url: string): string | null {
  const match = ARTIFACT_TAIL_RE.exec(url);
  return match ? match[1] : null;
}

/** Decoded copy of `value`, or the raw string when its escapes are malformed. */
function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

/** Scheme name of a URL-shaped string, e.g. `file` or `http`, else null. */
function urlScheme(value: string): string | null {
  const match = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(value);
  return match ? match[1].toLowerCase() : null;
}

/**
 * Path part of a decoded absolute URL string. The string is already decoded,
 * and `URL.pathname` would re-encode literal spaces/escapes, so the path is
 * sliced out by hand instead.
 */
function absoluteUrlPath(value: string): string {
  const rest = value.slice(urlScheme(value)!.length + 1);
  if (!rest.startsWith("//")) return rest.startsWith("/") ? rest : `/${rest}`;
  const slash = rest.indexOf("/", 2);
  return slash === -1 ? "/" : rest.slice(slash);
}

/** Whether two absolute URLs share a protocol and host (ports included). */
function sameOrigin(value: string, base: string): boolean {
  try {
    const a = new URL(value);
    const b = new URL(base);
    return a.protocol === b.protocol && a.host === b.host;
  } catch {
    return false;
  }
}

/** Directory part of a posix path; a trailing slash names a directory already. */
function posixDir(path: string): string {
  if (path.endsWith("/")) return path;
  return path.slice(0, path.lastIndexOf("/") + 1);
}

/** Join a posix directory with a relative path, without resolving `..`. */
function posixJoin(dir: string, relative: string): string {
  if (!dir) return relative;
  return dir.endsWith("/") ? dir + relative : `${dir}/${relative}`;
}

/**
 * Normalise `.`/`..` segments by hand. `URL` would clamp a `..` above the root
 * in place, hiding the escape this helper must report.
 */
function normalizePosixPath(path: string): string {
  const absolute = path.startsWith("/");
  const out: string[] = [];
  for (const segment of path.split("/")) {
    if (segment === "" || segment === ".") continue;
    if (segment === "..") {
      if (out.length > 0 && out[out.length - 1] !== "..") out.pop();
      else if (!absolute) out.push("..");
      continue;
    }
    out.push(segment);
  }
  return (absolute ? "/" : "") + out.join("/");
}

/**
 * Resolve a link the preview bridge reported to a path the file viewer can
 * open, or null.
 *
 * `href` is the anchor's raw attribute (URL resolution would clamp a `..`
 * above the artifact token segment) and `base` its `document.baseURI`, so a
 * `<base href>` and an in-frame navigation both resolve against the page the
 * frame is actually showing. A relative link is resolved by hand against the
 * base's workspace directory — never `URL`, which clamps the escape — and the
 * candidate is then handed to {@link resolveChatFilePath} so an absolute path
 * under the workspace collapses to workspace-relative and the canonical-form
 * checks are shared.
 */
export function resolveFrameLinkPath(
  href: string,
  base: string,
  entryPath: string,
  root: string | null,
  home: string | null,
): string | null {
  // A fragment or query never names a different file. Decode so the candidate
  // matches the workspace path the rest of the app speaks; a malformed escape
  // keeps the raw form rather than dropping the link.
  const target = safeDecode(href.split("#")[0].split("?")[0]);
  if (!target) return null;

  const scheme = urlScheme(target);
  let candidate: string;
  if (scheme === "file") {
    candidate = absoluteUrlPath(target);
  } else if (scheme === "http" || scheme === "https") {
    // Only a same-origin URL can name a file this session can open.
    if (!sameOrigin(target, base)) return null;
    candidate = absoluteUrlPath(target);
  } else if (scheme) {
    return null;
  } else if (target.startsWith("/")) {
    candidate = target;
  } else {
    let basePath: string | null;
    try {
      basePath = new URL(base).pathname;
    } catch {
      basePath = null;
    }
    if (basePath === null) return null;
    const tail = ARTIFACT_TAIL_RE.exec(basePath);
    // Inside the artifact route the base names a workspace page, so the href
    // joins its directory there. A base outside the route contributes only its
    // own host-absolute directory.
    const pagePath = tail
      ? joinBundlePath(bundleRoot(entryPath), safeDecode(tail[1]))
      : safeDecode(basePath);
    candidate = posixJoin(posixDir(pagePath), target);
  }

  const normalized = normalizePosixPath(candidate);
  // A relative escape that climbs above its base would leave the workspace.
  if (normalized === ".." || normalized.startsWith("../")) return null;
  return resolveChatFilePath(normalized, root, home)?.path ?? null;
}

export function HtmlCommentViewer({
  conversationId,
  path,
  scrollKey = `html-preview:${conversationId}:${path}`,
  content,
  truncated,
  comments,
  activeSelection,
  onSetActiveSelection,
  onFrameChange,
  onAnnotationOrphansChange,
  onAnnotateControlChange,
  onAnnotationStacked,
  onContentFitWidth,
  contentFitBaselineOffsetPx = 0,
  canEdit: canEditProp,
}: HtmlCommentViewerProps) {
  const hookCanEdit = useCanEdit(conversationId);
  const canEdit = canEditProp ?? hookCanEdit;
  const addCommentShortcut = useShortcutHint("addComment");
  const canEditRef = useRef(canEdit);
  canEditRef.current = canEdit;
  const isEmbed = hasOmnigentHostFetcher();
  const HtmlPreviewFrame = isEmbed ? getOmnigentHtmlPreviewFrame() : null;
  const openFile = useFileViewer();
  const { root: workspaceRoot, home: workspaceHome } = useWorkspacePaths();
  const loadBridgeExternally = useIsEmbedded() && !HtmlPreviewFrame;

  // Embed mode cannot carry an iframe `src` through the host fetcher: it keeps
  // the client-injected srcdoc (bridge + fresh nonce per content load, which
  // also re-establishes the channel and clears stale highlights).
  const embedDoc = useMemo(() => {
    if (!isEmbed) return null;
    const n = genNonce();
    return {
      nonce: n,
      srcDoc: injectCommentBridge(
        content,
        n,
        loadBridgeExternally ? HTML_COMMENT_BRIDGE_RUNTIME_URL : undefined,
        scrollKey ? (getSavedScrollTop(scrollKey) ?? 0) : 0,
      ),
    };
  }, [isEmbed, content, loadBridgeExternally, scrollKey]);

  const load = useArtifactEntry(conversationId, path, !isEmbed);
  // A re-minted entry for the same file, swapped in when the panel token nears
  // expiry; null while the hook's own entry stands. Both outcomes are keyed
  // like the hook's load so a settlement that raced a file switch is ignored.
  const loadKey = `${conversationId}\u0000${path}`;
  const [refreshed, setRefreshed] = useState<{ key: string; entry: ArtifactEntry } | null>(null);
  const [refreshError, setRefreshError] = useState<{ key: string; message: string } | null>(null);
  const refreshedEntry = refreshed?.key === loadKey ? refreshed.entry : null;
  const entry = refreshedEntry ?? (load?.status === "ready" ? load.entry : null);
  const entrySrcdoc = useMemo(
    () =>
      entry?.document
        ? prepareArtifactSrcdoc(
            entry.document,
            entry.source,
            entry.nonce,
            new URL(withBasePath(entry.url), window.location.origin).href,
          )
        : null,
    [entry],
  );
  const refreshErrorMessage = refreshError?.key === loadKey ? refreshError.message : null;
  const errorMessage = refreshErrorMessage ?? (load?.status === "error" ? load.message : null);
  const nonce = embedDoc?.nonce ?? entry?.nonce ?? null;
  // The preview renders an iframe only in these states; the bridge effect below
  // takes this as a lifetime input so its channel and ready timer cannot
  // outlive a frame removed by a refresh failure.
  const frameVisible = embedDoc !== null || (entry !== null && refreshErrorMessage === null);

  // The page the frame currently displays: the entry once loaded, then whatever
  // the bridge reports after in-frame navigation. A navigation starts a fresh
  // source fetch, and until it lands `page` still shows the previous page, so
  // `sourcePending` blocks selection handling against those stale bytes.
  const [page, setPage] = useState<{ path: string; source: string } | null>(null);
  // The path the frame's latest `ready` named, set before its source fetch
  // lands: picks during that interval must already save under that page.
  const [framePath, setFramePath] = useState<string | null>(null);
  const sourcePendingRef = useRef(false);
  // Bumped on every navigation and input change; a source response whose
  // generation is stale must not overwrite fresher state.
  const navGenRef = useRef(0);
  // Path last reported for display, mirrored by showPage so a `ready` can tell
  // a replaced document from the entry's own first handshake.
  const displayedPathRef = useRef<string | null>(null);
  // Bundle-relative path (`ready` tail) of the page last reported by the
  // bridge, so a pre-expiry re-mint can reload the frame where it stands.
  const frameTailRef = useRef<string | null>(null);
  // A mount's first frame document is the entry; a later `load` replaces it.
  const entryDocumentLoadedRef = useRef(false);
  const [bridgeMissing, setBridgeMissing] = useState(false);
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const readyPortRef = useRef<MessagePort | null>(null);
  const shortcutRevisionRef = useRef(0);
  const postAddCommentShortcut = useCallback(() => {
    const port = readyPortRef.current;
    if (!port || !nonce) return;
    port.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setAddCommentShortcut,
      revision: ++shortcutRevisionRef.current,
      bindings: canEditRef.current ? resolvedShortcutChords("addComment") : [],
    });
  }, [nonce]);
  useEffect(() => {
    postAddCommentShortcut();
    window.addEventListener(KEYBOARD_SHORTCUTS_CHANGED_EVENT, postAddCommentShortcut);
    window.addEventListener("storage", postAddCommentShortcut);
    return () => {
      window.removeEventListener(KEYBOARD_SHORTCUTS_CHANGED_EVENT, postAddCommentShortcut);
      window.removeEventListener("storage", postAddCommentShortcut);
    };
  }, [canEdit, postAddCommentShortcut]);
  // Preview-only zoom; it survives content reloads, which remount just the frame.
  const [zoom, setZoom] = useState(1);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const [zoomBadgeVisible, setZoomBadgeVisible] = useState(false);
  const zoomBadgeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (zoomBadgeTimerRef.current !== null) clearTimeout(zoomBadgeTimerRef.current);
    },
    [],
  );

  // The composer is positioned relative to this container, which also holds
  // the iframe, so a position is iframe offset + viewport rect.
  const previewContainerRef = useRef<HTMLDivElement>(null);
  // State mirror of the frame element: the annotation hook takes the element
  // (not the ref) and must re-run when the frame commits.
  const [iframeEl, setIframeEl] = useState<HTMLIFrameElement | null>(null);
  const setIframeNode = useCallback((el: HTMLIFrameElement | null) => {
    iframeRef.current = el;
    setIframeEl(el);
  }, []);
  const loadHandlerRef = useRef<(() => void) | null>(null);
  const handlePreviewLoad = useCallback(() => {
    if (!iframeRef.current) {
      console.warn(
        "HTML comment bridge cannot connect: preview frame did not expose its content window.",
      );
      return;
    }
    loadHandlerRef.current?.();
  }, []);
  const portRef = useRef<MessagePort | null>(null);
  const [floating, setFloating] = useState<FloatingAnchor | null>(null);
  const floatingButtonRef = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const button = floatingButtonRef.current;
    const frame = iframeRef.current;
    if (!floating || !button || !frame) return;
    const bounds = button.getBoundingClientRect();
    const preview = frame.getBoundingClientRect();
    button.style.left = `${Math.max(
      Math.max(8, preview.left),
      Math.min(floating.x, Math.min(window.innerWidth, preview.right) - bounds.width - 8),
    )}px`;
    button.style.top = `${Math.max(bounds.height + 8, floating.y)}px`;
  }, [floating, canEdit, addCommentShortcut.aria]);
  const [renderedOrphans, setRenderedOrphans] = useState<ReadonlySet<string>>(new Set());

  // Single writer for the displayed page: keeps displayedPathRef in lockstep
  // with the state the `ready` handler compares against.
  const showPage = useCallback((next: { path: string; source: string } | null) => {
    displayedPathRef.current = next?.path ?? null;
    setPage(next);
  }, []);

  // Latest values for the port message handler without re-establishing the channel.
  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const activeSource = page?.source ?? content;
  const sourceRef = useRef(activeSource);
  sourceRef.current = activeSource;
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  onSetActiveSelectionRef.current = onSetActiveSelection;
  const activeSelectionRef = useRef(activeSelection);
  activeSelectionRef.current = activeSelection;
  const onFrameChangeRef = useRef(onFrameChange);
  onFrameChangeRef.current = onFrameChange;
  const onAnnotationOrphansChangeRef = useRef(onAnnotationOrphansChange);
  onAnnotationOrphansChangeRef.current = onAnnotationOrphansChange;
  const onAnnotateControlChangeRef = useRef(onAnnotateControlChange);
  onAnnotateControlChangeRef.current = onAnnotateControlChange;
  const onContentFitWidthRef = useRef(onContentFitWidth);
  onContentFitWidthRef.current = onContentFitWidth;
  // One fit per item visit so in-frame navigation does not jump the rail width.
  const reportedFitRef = useRef(false);
  const fitKey = `${conversationId}\0${path}\0${isEmbed ? 1 : 0}`;
  const [settledFitKey, setSettledFitKey] = useState<string | null>(null);
  const initialFitSettled = settledFitKey === fitKey;
  const openFileRef = useRef(openFile);
  openFileRef.current = openFile;
  // The workspace root/home can arrive after the channel effect has run, so the
  // message handler reads the latest pair instead of a stale closure.
  const workspacePathsRef = useRef({ root: workspaceRoot, home: workspaceHome });
  workspacePathsRef.current = { root: workspaceRoot, home: workspaceHome };

  // Reset per-file page state; FileViewer resets its own frame on path change.
  // The generation bump drops source fetches started for the previous inputs.
  useEffect(() => {
    navGenRef.current += 1;
    sourcePendingRef.current = false;
    entryDocumentLoadedRef.current = false;
    frameTailRef.current = null;
    setRefreshed(null);
    setRefreshError(null);
    setFramePath(null);
    showPage(null);
    setBridgeMissing(false);
    setRenderedOrphans(new Set());
    reportedFitRef.current = false;
  }, [conversationId, path, isEmbed, showPage]);

  // The entry's source is known as soon as its fetch lands. A refresh replaces
  // the entry while the frame may stand on a linked page: that page's own
  // source stays authoritative until its reload reports and refetches.
  useEffect(() => {
    if (!entry) return;
    if (displayedPathRef.current !== null && displayedPathRef.current !== path) return;
    sourcePendingRef.current = false;
    showPage({ path, source: entry.source });
  }, [entry, path, showPage]);

  // Panel tokens die 12 h after their mint; re-mint shortly before that and let
  // the iframe reload at the page it currently shows. A failed re-mint surfaces
  // the panel's error state — no silent retry loop.
  useEffect(() => {
    if (isEmbed || !entry || entry.expires_at === null) return;
    let cancelled = false;
    const delay = Math.max(
      0,
      Math.min(entry.expires_at * 1000 - Date.now() - PANEL_REFRESH_LEAD_MS, MAX_TIMEOUT_MS),
    );
    const timer = window.setTimeout(() => {
      fetchArtifactEntry(conversationId, path).then(
        (fresh) => {
          if (cancelled) return;
          const tail = frameTailRef.current ?? artifactTail(entry.url);
          const prefix = artifactUrlPrefix(fresh.url);
          setRefreshed({
            key: loadKey,
            entry:
              prefix && tail && tail !== artifactTail(fresh.url)
                ? { ...fresh, url: prefix + tail, document: null }
                : fresh,
          });
        },
        (err: unknown) => {
          if (cancelled) return;
          setRefreshError({ key: loadKey, message: artifactErrorMessage(err) });
        },
      );
    }, delay);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [conversationId, path, isEmbed, entry, loadKey]);

  // Lift the displayed page so comments are read/written under its path; the
  // frame going away falls comments back to the viewer's own file.
  useEffect(() => {
    if (page) onFrameChangeRef.current?.({ path: page.path, source: page.source });
  }, [page]);
  useEffect(() => () => onFrameChangeRef.current?.(null), []);

  // Establish the MessageChannel once the iframe document has loaded. Parent-
  // initiated handshake (post init on load) avoids a ready/listen race.
  // `frameVisible` is only a lifetime input: when it flips false the cleanup
  // below must close the channel and drop a pending ready timer.
  useEffect(() => {
    const iframe = iframeRef.current;
    if (!iframe || !nonce) return;
    let channel: MessageChannel | null = null;
    let readyTimer: number | null = null;
    let activeScrollKey = scrollKey;

    const clearReadyTimer = () => {
      if (readyTimer !== null) {
        window.clearTimeout(readyTimer);
        readyTimer = null;
      }
    };

    // A `ready` names the page the frame is showing. Pages other than the entry
    // need their own source (the server injects the bridge into every panel
    // page), fetched fresh on every visit: the file may have changed since the
    // previous visit, so a cached source would anchor comments against old
    // bytes. The entry's source stays the one this mount's hook fetched.
    const handleFrameReady = (pathname: string | undefined) => {
      // A new document answered, so any source response still in flight for
      // the previous one is obsolete — even if it carries the same path.
      navGenRef.current += 1;
      const framePage = framePageFor(pathname, path);
      if (!framePage || !entry) return;
      const { pagePath } = framePage;
      activeScrollKey =
        pagePath === path ? scrollKey : `html-preview:${conversationId}:${pagePath}`;
      const top = activeScrollKey ? getSavedScrollTop(activeScrollKey) : undefined;
      if (top !== undefined && top > 0) {
        portRef.current?.postMessage({
          type: BRIDGE_MSG.restoreScroll,
          restoreScroll: { top, budgetMs: SCROLL_RESTORE_BUDGET_MS },
        });
      }
      setFramePath(pagePath);
      frameTailRef.current = framePage.tail;
      // A ready naming another page means the frame replaced its document:
      // drop the previous page's selection and floating composer. The entry's
      // first handshake names the page shown, keeping a parent-applied one.
      if (displayedPathRef.current !== null && displayedPathRef.current !== pagePath) {
        setFloating(null);
        onSetActiveSelectionRef.current(null);
      }
      if (pagePath === path) {
        sourcePendingRef.current = false;
        showPage({ path, source: entry.source });
        return;
      }
      sourcePendingRef.current = true;
      const gen = navGenRef.current;
      const prefix = artifactUrlPrefix(entry.url);
      if (!prefix) {
        // No minted prefix to build a sibling URL from: keep the page path so
        // comments still save under it, but anchor nothing.
        sourcePendingRef.current = false;
        showPage({ path: pagePath, source: "" });
        return;
      }
      fetchArtifactSource(prefix + framePage.tail, entry.nonce).then(
        (source) => {
          if (navGenRef.current !== gen) return; // the frame moved on
          sourcePendingRef.current = false;
          showPage({ path: pagePath, source });
        },
        () => {
          if (navGenRef.current !== gen) return;
          sourcePendingRef.current = false;
          // The frame shows the server's error page for this file; keep the
          // page path so comments still save under it, but anchor nothing.
          showPage({ path: pagePath, source: "" });
        },
      );
    };

    const commentsForFrame = () =>
      commentsRef.current.filter((comment) => comment.path === (displayedPathRef.current ?? path));

    const handleInbound = (raw: unknown, port: MessagePort) => {
      if (port !== portRef.current) return;
      const msg = parseBridgeMessage(raw, nonce);
      if (!msg) return;
      if (msg.type === BRIDGE_MSG.ready) {
        clearReadyTimer();
        setBridgeMissing(false);
        if (!reportedFitRef.current) {
          reportedFitRef.current = true;
          onContentFitWidthRef.current?.(msg.contentWidth ?? null);
          setSettledFitKey(fitKey);
        }
        if (!isEmbed) handleFrameReady(msg.pathname);
        readyPortRef.current = port;
        postAddCommentShortcut();
        postState();
      } else if (msg.type === BRIDGE_MSG.selection) {
        // The displayed page's own source has not arrived yet: anchoring now
        // would compute offsets against the previous page's bytes.
        if (sourcePendingRef.current) return;
        const shortcut = msg.shortcut;
        // Page scripts share the frame's realm, but cannot grant the parent user activation.
        if (
          shortcut &&
          (port !== readyPortRef.current ||
            shortcut.revision !== shortcutRevisionRef.current ||
            !canEditRef.current ||
            isShortcutRecordingActive() ||
            !resolvedShortcutChords("addComment").some(
              ({ code }) =>
                code === shortcut.code || (code === "Digit*" && /^Digit[0-9]$/.test(shortcut.code)),
            ) ||
            navigator.userActivation?.isActive !== true ||
            document.activeElement !== iframe ||
            !isVisibleCommentSurface(iframe) ||
            isFocusInDialogOrMenu() ||
            isKeyOwningOverlayOpen(iframe))
        )
          return;
        const anchorContent = encodeRenderedTextAnchor({
          v: 1,
          kind: "html",
          text: msg.text,
          occ: msg.occ,
          prefix: msg.prefix,
          suffix: msg.suffix,
          ...(msg.selector ? { selector: msg.selector } : {}),
        });
        if (!anchorContent) return;
        // Selecting a range that already has a comment activates it (which
        // scrolls the panel to its card) rather than offering to add a new one.
        const existing =
          !msg.reflow &&
          commentsForFrame().find(
            (c) => c.status === "draft" && c.anchor_content === anchorContent,
          );
        if (existing) {
          onSetActiveSelectionRef.current({
            start_index: existing.start_index,
            end_index: existing.end_index,
            anchor_content: existing.anchor_content ?? "",
            comment_id: existing.id,
          });
          setFloating(null);
          return;
        }
        if (shortcut) {
          suppressAddCommentRepeats(shortcut.code);
          onSetActiveSelectionRef.current({
            start_index: 0,
            end_index: 0,
            anchor_content: anchorContent,
          });
          setFloating(null);
          return;
        }
        const rect = iframe.getBoundingClientRect();
        const scale = zoomRef.current;
        const anchor: FloatingAnchor = {
          x: rect.left + msg.rect.left * scale,
          y: rect.top + msg.rect.top * scale - 6,
          start_index: 0,
          end_index: 0,
          anchor_content: anchorContent,
          awaitingReflow: false,
        };
        setFloating((current) => (msg.reflow && !current ? null : anchor));
      } else if (msg.type === BRIDGE_MSG.commentClick) {
        if (sourcePendingRef.current) return;
        const c = commentsForFrame().find((x) => x.id === msg.id);
        if (c) {
          onSetActiveSelectionRef.current({
            start_index: c.start_index,
            end_index: c.end_index,
            anchor_content: c.anchor_content ?? "",
            comment_id: c.id,
          });
        }
        setFloating(null);
      } else if (msg.type === BRIDGE_MSG.selectionCleared) {
        onSetActiveSelectionRef.current(null);
        setFloating(null);
      } else if (msg.type === BRIDGE_MSG.zoom) {
        const next = nextHtmlPreviewZoom(zoomRef.current, msg.action);
        if (next !== zoomRef.current) {
          zoomRef.current = next;
          setZoom(next);
          setFloating((current) => current && { ...current, awaitingReflow: true });
        }
        setZoomBadgeVisible(true);
        if (zoomBadgeTimerRef.current !== null) clearTimeout(zoomBadgeTimerRef.current);
        zoomBadgeTimerRef.current = setTimeout(() => setZoomBadgeVisible(false), ZOOM_BADGE_MS);
      } else if (msg.type === BRIDGE_MSG.scroll) {
        if (activeScrollKey) saveScrollTop(activeScrollKey, msg.top);
      } else if (msg.type === BRIDGE_MSG.openPath) {
        // The desktop and mobile layouts both mount a viewer; a page script can
        // click a link in the hidden copy. Only a rendered frame may open files.
        if (!iframe.getClientRects().length) return;
        const { root, home } = workspacePathsRef.current;
        const resolved = resolveFrameLinkPath(msg.href, msg.base, path, root, home);
        if (resolved) openFileRef.current?.(resolved);
        else showToast(`Can't open ${msg.href}`);
      } else if (msg.type === BRIDGE_MSG.orphans) {
        const textIds = new Set(
          commentsForFrame()
            .filter((c) => commentPayload(sourceRef.current, c))
            .map((c) => c.id),
        );
        setRenderedOrphans(new Set(msg.ids.filter((id) => textIds.has(id))));
      }
    };

    const postState = () => {
      const port = portRef.current;
      // While a linked page's source is pending, the previous page's anchors
      // would paint highlights on unrelated text in the new document.
      if (!port || sourcePendingRef.current) return;
      port.postMessage({
        source: BRIDGE_SOURCE,
        nonce,
        type: BRIDGE_MSG.setComments,
        comments: commentsForFrame()
          .map((c) => commentPayload(sourceRef.current, c))
          .filter((c) => c !== null),
      });
      port.postMessage({
        source: BRIDGE_SOURCE,
        nonce,
        type: BRIDGE_MSG.setActive,
        active: activePayload(sourceRef.current, activeSelectionRef.current),
      });
    };

    const onLoad = () => {
      setRenderedOrphans(new Set());
      // A different document is loading: source fetches for the old one are
      // obsolete even before its `ready` arrives.
      navGenRef.current += 1;
      if (!isEmbed) {
        if (entryDocumentLoadedRef.current) {
          // A later `load` replaced the entry document: the previous page's
          // selection and composer no longer apply, and nothing may anchor
          // until this page's `ready` and source arrive.
          setFloating(null);
          onSetActiveSelectionRef.current(null);
          sourcePendingRef.current = true;
        }
        entryDocumentLoadedRef.current = true;
      }
      const win = iframe.contentWindow;
      if (!win) {
        console.warn(
          "HTML comment bridge cannot connect: preview frame did not expose its content window.",
        );
        return;
      }
      channel?.port1.close();
      readyPortRef.current = null;
      channel = new MessageChannel();
      const port = channel.port1;
      port.onmessage = (ev) => handleInbound(ev.data, port);
      portRef.current = port;
      // targetOrigin "*" is required: the sandboxed frame has an opaque ("null")
      // origin, so we cannot name a concrete origin. The transferred port + the
      // nonce are the trust mechanism, not the origin.
      win.postMessage(
        {
          source: BRIDGE_SOURCE,
          nonce,
          type: BRIDGE_MSG.init,
          restoreScroll:
            isEmbed && scrollKey
              ? { top: getSavedScrollTop(scrollKey) ?? 0, budgetMs: SCROLL_RESTORE_BUDGET_MS }
              : null,
        },
        "*",
        [channel.port2],
      );
      // The bridge is inlined by the server; when the asset is missing from the
      // deployment, nothing answers and comments are impossible on this page.
      clearReadyTimer();
      readyTimer = window.setTimeout(() => {
        console.warn("HTML comment bridge did not become ready; comments are unavailable.");
        setBridgeMissing(true);
      }, BRIDGE_READY_TIMEOUT_MS);
    };

    loadHandlerRef.current = onLoad;
    return () => {
      navGenRef.current += 1;
      loadHandlerRef.current = null;
      clearReadyTimer();
      channel?.port1.close();
      portRef.current = null;
      readyPortRef.current = null;
    };
  }, [
    nonce,
    isEmbed,
    path,
    entry,
    showPage,
    frameVisible,
    iframeEl,
    scrollKey,
    conversationId,
    fitKey,
    postAddCommentShortcut,
  ]);

  // Push comment-list changes into the frame.
  useEffect(() => {
    portRef.current?.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setComments,
      comments: comments
        .filter((comment) => comment.path === (page?.path ?? path))
        .map((c) => commentPayload(activeSource, c))
        .filter((c) => c !== null),
    });
  }, [comments, activeSource, nonce, page?.path, path]);

  // Push active-selection changes into the frame (drives the active highlight).
  useEffect(() => {
    portRef.current?.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setActive,
      active: activePayload(activeSource, activeSelection),
    });
  }, [activeSelection, activeSource, nonce]);

  // Dismiss the floating button on any mousedown in the parent outside of it.
  // (Clicks inside the iframe are relayed as selection/clear messages instead.)
  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest("[data-add-comment-btn]")) setFloating(null);
    };
    document.addEventListener("mousedown", onMouseDown);
    return () => document.removeEventListener("mousedown", onMouseDown);
  }, []);

  // A marker click in the frame selects the same way the bridge's commentClick
  // does; the refs keep the callback stable across renders.
  const handleSelectAnnotationComment = useCallback((commentId: string) => {
    const c = commentsRef.current.find((x) => x.id === commentId);
    if (!c) return;
    onSetActiveSelectionRef.current({
      start_index: c.start_index,
      end_index: c.end_index,
      anchor_content: c.anchor_content ?? "",
      comment_id: c.id,
    });
    setFloating(null);
  }, []);

  const annotate = useHtmlAnnotate({
    iframe: iframeEl,
    nonce,
    // The frame may stand on a linked bundle page; annotations belong to that
    // page's path, exactly as FileViewer keys the `comments` prop. `framePath`
    // lands with the bridge `ready`, before the page's source fetch resolves.
    path: framePath ?? page?.path ?? path,
    sessionId: conversationId,
    comments,
    onSelectComment: handleSelectAnnotationComment,
    onAnnotationStacked,
  });

  // Lift the orphan set so the comments panel can label those cards; the ref
  // keeps a fresh handler without re-running on every parent render.
  useEffect(() => {
    onAnnotationOrphansChangeRef.current?.(new Set([...annotate.orphanIds, ...renderedOrphans]));
  }, [annotate.orphanIds, renderedOrphans]);

  // The toggle lives in the panel toolbar so nothing floats over the page.
  // Turning the mode on from there hands keys to the frame, so Escape reaches
  // the picker; turning it off leaves focus where the user had it.
  const annotateShown = annotate.available && canEdit;
  const toggleAnnotate = annotate.toggle;
  const annotateOnRef = useRef(annotate.on);
  annotateOnRef.current = annotate.on;
  const toggleFromToolbar = useCallback(() => {
    const turningOn = !annotateOnRef.current;
    toggleAnnotate();
    if (!turningOn) return;
    iframeRef.current?.focus();
    iframeRef.current?.contentWindow?.focus();
  }, [toggleAnnotate]);
  useEffect(() => {
    onAnnotateControlChangeRef.current?.(
      annotateShown ? { on: annotate.on, toggle: toggleFromToolbar } : null,
    );
  }, [annotateShown, annotate.on, toggleFromToolbar]);
  useEffect(() => () => onAnnotateControlChangeRef.current?.(null), []);

  // When the composer closes (submit, cancel, mode off), focus returns to the
  // frame so the mode's shortcut and Escape work without a click.
  const hadPendingPickRef = useRef(false);
  useEffect(() => {
    if (hadPendingPickRef.current && !annotate.pendingPick) {
      const frame = iframeRef.current;
      frame?.focus();
      frame?.contentWindow?.focus();
    }
    hadPendingPickRef.current = annotate.pendingPick !== null;
  }, [annotate.pendingPick]);

  const preview =
    entry && !refreshError ? (
      <iframe
        ref={setIframeNode}
        onLoad={handlePreviewLoad}
        src={entrySrcdoc === null ? withBasePath(entry.url) : undefined}
        srcDoc={entrySrcdoc ?? undefined}
        referrerPolicy="no-referrer"
        sandbox={HTML_PANEL_SANDBOX}
        title="HTML preview"
        className="w-full h-full border-0"
      />
    ) : embedDoc && HtmlPreviewFrame ? (
      <HtmlPreviewFrame
        key={embedDoc.nonce}
        htmlContent={embedDoc.srcDoc}
        iframeRef={setIframeNode}
        onLoad={handlePreviewLoad}
      />
    ) : embedDoc ? (
      <iframe
        key={embedDoc.nonce}
        ref={setIframeNode}
        onLoad={handlePreviewLoad}
        srcDoc={embedDoc.srcDoc}
        sandbox={HTML_PREVIEW_SANDBOX}
        title="HTML preview"
        className="w-full h-full border-0"
      />
    ) : errorMessage ? (
      <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
        {errorMessage}
      </div>
    ) : (
      <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
        Loading…
      </div>
    );

  // Measure initial fit at the undocked rail width so docked trees never change CSS media-query
  // or overflow fit reports, then snap back to the docked slot once the bridge reports ready.
  const undockedMeasureOffset =
    !initialFitSettled &&
    !bridgeMissing &&
    onContentFitWidth !== undefined &&
    contentFitBaselineOffsetPx > 0
      ? contentFitBaselineOffsetPx
      : 0;

  return (
    <div className="flex h-full flex-col">
      {isEmbed && truncated && <TruncatedBanner />}
      {bridgeMissing && (
        <div className="shrink-0 border-b border-border bg-muted/40 px-4 py-1.5 text-sm text-muted-foreground">
          Comments are unavailable for this preview
        </div>
      )}
      <div ref={previewContainerRef} className="relative min-h-0 flex-1 overflow-hidden">
        <div
          data-testid="html-preview-measure-frame"
          className="h-full"
          style={
            undockedMeasureOffset > 0
              ? { width: `calc(100% + ${undockedMeasureOffset}px)` }
              : { width: "100%" }
          }
        >
          <div className="h-full w-full" style={htmlPreviewZoomStyle(zoom)}>
            {preview}
          </div>
        </div>
        <div
          role="status"
          data-testid="html-preview-zoom"
          className={
            zoomBadgeVisible
              ? "pointer-events-none absolute right-3 top-3 rounded-md border border-border bg-card-solid px-2 py-1 text-xs font-medium tabular-nums text-popover-foreground shadow-md"
              : "sr-only"
          }
        >
          {zoomBadgeVisible && (
            <>
              <span className="sr-only">Preview zoom </span>
              {formatHtmlPreviewZoom(zoom)}
            </>
          )}
        </div>
        {annotate.pendingPick && canEdit && (
          <AnnotationComposer
            label={annotate.pendingPick.label}
            viewportRect={{
              x: annotate.pendingPick.viewportRect.x * zoom,
              y: annotate.pendingPick.viewportRect.y * zoom,
              w: annotate.pendingPick.viewportRect.w * zoom,
              h: annotate.pendingPick.viewportRect.h * zoom,
            }}
            previewRef={previewContainerRef}
            iframe={iframeEl}
            onSubmit={annotate.submitPick}
            onCancel={annotate.cancelPick}
          />
        )}
      </div>
      {floating &&
        !floating.awaitingReflow &&
        canEdit &&
        createPortal(
          <button
            ref={floatingButtonRef}
            data-add-comment-btn
            type="button"
            aria-keyshortcuts={addCommentShortcut.aria}
            className={`fixed z-50 ${ADD_COMMENT_BUTTON_CLASS_NAME}`}
            style={{ left: floating.x, top: floating.y, transform: "translateY(-100%)" }}
            onClick={() => {
              onSetActiveSelection({
                start_index: floating.start_index,
                end_index: floating.end_index,
                anchor_content: floating.anchor_content,
              });
              setFloating(null);
            }}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
            <AddCommentShortcutKeys keys={addCommentShortcut.keys} />
          </button>,
          getEmbedRoot() ?? document.body,
        )}
    </div>
  );
}
