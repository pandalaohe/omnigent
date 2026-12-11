// IPC surface for the embedded browser pane, extracted out of main.js. main.js
// wires the per-window registry + trust gate and calls `registerBrowserIpc(...)`.
//
// Every handler is gated on `isPinnedOriginSender` and
// resolves the sender window's own registry, so one window can never drive
// another's panes. Do NOT drop the gate from any handler (toolbar ones included).

"use strict";

const { hasHostLocalAccess } = require("./hostIdentity");

const crypto = require("node:crypto");
const { once } = require("node:events");
const { aborted } = require("node:util");
const { captureCredentialSafePage } = require("./browserCredentialWatch");
const { buildBrowserActionScriptForExecution } = require("./browserActionScript.mjs");
const { EXTRA_BROWSER_ACTIONS, performExtraBrowserAction } = require("./browserExtraActions");
const chromeCookieStoreModule = require("./chromeCookieStore");
const { decodeLegacyBrowserAction } = require("./browserLegacyAction");
const { agentInputInFlight, watchDocumentChange } = require("./browserInput");
const { checkAgentPage, performAgentBrowserAction, viewTitle } = require("./agentBrowserActions");
const {
  beforeAgentDeadline,
  PAGE_TIMEOUT_ERROR,
  pastAgentDeadline,
  takeAgentDeadline,
} = require("./agentDeadline");
const { routedGate, viewElsewhere } = require("./browserTabs");
const { buildDesignModeScript } = require("./designModeScript");
const { isBrowserViewFocused, registerDesignToolsIpc } = require("./designTools");

const {
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  TRUSTED_REMOTE_PREVIEW_PROTOCOL,
} = require("./hostIdentity");

// Max age of a real native input event for a design-mode submit marker to be
// honored (see the gesture gate below). Covers click/Enter → console.log.
const DESIGN_MODE_GESTURE_WINDOW_MS = 1500;

// Chrome's cookie jar is OS-encrypted through the macOS Keychain; the other
// platforms' schemes aren't wired up yet (the shell's feature flag mirrors this).
const CHROME_COOKIE_IMPORT_PLATFORM_ERROR = "Importing Chrome cookies is only supported on macOS.";

/**
 * Profile names come from Chrome's `Local State`, which is just a file on disk.
 * Keep them one short line so a crafted name can't add its own paragraphs to
 * the consent dialog.
 *
 * @param {unknown} value
 * @param {string} fallback
 * @returns {string}
 */
function flattenProfileLabel(value, fallback) {
  let flattened = "";
  for (const char of String(value || fallback || "")) {
    const code = char.codePointAt(0);
    if (code < 0x20 || code === 0x7f) flattened += " ";
    // Quotes would close the prompt's own quoting around the name.
    else flattened += char === '"' ? "'" : char;
  }
  flattened = flattened.replace(/\s+/g, " ").trim();
  if (!flattened) return "Unknown";
  return flattened.length > 40 ? `${flattened.slice(0, 39)}…` : flattened;
}

/**
 * Consent text for the native prompt. Pure, so the wording and the flattening
 * of Chrome-supplied names are testable without Electron.
 *
 * @param {{ host: string, scope: string, profileName: string, cookieCount: number,
 *           persistent?: boolean }} request
 * @returns {{ message: string, detail: string }}
 */
function buildCookieImportPrompt({ host, scope, profileName, cookieCount, persistent = false }) {
  const count = Number.isFinite(cookieCount) && cookieCount > 0 ? cookieCount : 0;
  const what = count > 0 ? `${count} cookie${count === 1 ? "" : "s"}` : "Chrome's cookies";
  const lifetime = persistent
    ? "They are saved on this device and shared with embedded browser tabs on this server, including tabs agents control. Unexpired persistent cookies remain after you quit Omnigent, until they expire or you clear saved browser login."
    : "They stay available to this conversation's embedded browser tabs, including any the agent controls, until you quit Omnigent.";
  if (scope === chromeCookieStoreModule.ALL_SITES_SCOPE) {
    return {
      message: `Import ${what} for all websites into Omnigent?`,
      detail:
        `From Chrome profile "${flattenProfileLabel(profileName, "Unknown")}", for every website ` +
        "it has cookies for.\n\n" +
        `${lifetime} The agent can act as you on every site you ` +
        "are signed in to in that profile.",
    };
  }
  // The scope is usually the tab's own host; name the tab too when an ancestor
  // was picked, so the prompt says which page the copy lands in.
  const where =
    host && host !== scope
      ? `${scope} and its subdomains (this tab is on ${host})`
      : `${scope} and its subdomains`;
  return {
    message: `Import ${what} into Omnigent?`,
    detail:
      `From Chrome profile "${flattenProfileLabel(profileName, scope)}" for ${where}.\n\n` +
      lifetime,
  };
}

/**
 * Ask the user, from the main process, before Chrome's key is touched: the pane's
 * dialog is not proof a human asked, since the connected page holds the bridge.
 *
 * @param {{ host: string, scope: string, profileName: string, cookieCount: number,
 *           parentWindow?: object | null, persistent?: boolean }} request
 * @returns {Promise<boolean>}
 */
async function askToImportChromeCookies({
  host,
  scope,
  profileName,
  cookieCount,
  persistent,
  parentWindow,
}) {
  const { dialog } = require("electron");
  if (!dialog || typeof dialog.showMessageBox !== "function") return false;
  const options = {
    type: "warning",
    buttons: ["Cancel", "Import"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
    ...buildCookieImportPrompt({ host, scope, profileName, cookieCount, persistent }),
  };
  // Parented like the shell's other consent dialogs: an unparented alert can be
  // approved while the window it describes is behind another app or on another
  // desktop.
  let parent = null;
  if (parentWindow && !parentWindow.isDestroyed?.()) parent = parentWindow;
  const { response } = parent
    ? await dialog.showMessageBox(parent, options)
    : await dialog.showMessageBox(options);
  return response === 1;
}

/**
 * Detach design-mode listeners (console-message + input-event) off an entry and
 * null them out. Safe when none attached; shared by enable-cleanup and disable.
 *
 * @param {object} entry registry entry
 */
function detachDesignModeListeners(entry) {
  if (!entry) return;
  const wc = entry.designModeWebContents;
  if (wc) {
    if (entry.designModeListener) {
      try {
        wc.removeListener("console-message", entry.designModeListener);
      } catch {
        /* destroyed */
      }
    }
    if (entry.designModeInputListener) {
      try {
        wc.removeListener("input-event", entry.designModeInputListener);
      } catch {
        /* destroyed */
      }
    }
  }
  entry.designModeListener = null;
  entry.designModeInputListener = null;
  entry.designModeWebContents = null;
}

/**
 * Read back/forward availability off a webContents. Prefers the Electron 42
 * `navigationHistory` API, falls back to the deprecated top-level methods for
 * older Electron. Never throws.
 *
 * @param {Electron.WebContents} wc
 * @returns {{ canGoBack: boolean, canGoForward: boolean }}
 */
function readNavState(wc) {
  try {
    const nav = wc.navigationHistory;
    if (nav && typeof nav.canGoBack === "function") {
      return { canGoBack: !!nav.canGoBack(), canGoForward: !!nav.canGoForward() };
    }
    if (typeof wc.canGoBack === "function") {
      return { canGoBack: !!wc.canGoBack(), canGoForward: !!wc.canGoForward() };
    }
  } catch {
    /* destroyed / mid-teardown */
  }
  return { canGoBack: false, canGoForward: false };
}

/** Navigate back through history, preferring the Electron 42 navigationHistory
 *  API. Returns true if a back navigation was issued. Never throws. */
function goBack(wc) {
  try {
    const nav = wc.navigationHistory;
    if (nav && typeof nav.canGoBack === "function") {
      if (nav.canGoBack()) {
        nav.goBack();
        return true;
      }
      return false;
    }
    if (typeof wc.canGoBack === "function" && wc.canGoBack()) {
      wc.goBack();
      return true;
    }
  } catch {
    /* destroyed */
  }
  return false;
}

/** Navigate forward through history. Returns true if issued. Never throws. */
function goForward(wc) {
  try {
    const nav = wc.navigationHistory;
    if (nav && typeof nav.canGoForward === "function") {
      if (nav.canGoForward()) {
        nav.goForward();
        return true;
      }
      return false;
    }
    if (typeof wc.canGoForward === "function" && wc.canGoForward()) {
      wc.goForward();
      return true;
    }
  } catch {
    /* destroyed */
  }
  return false;
}

const BROWSER_CONTENT_WIDTH_WORLD_ID = 998;

const BROWSER_CONTENT_WIDTH_SCRIPT = `(() => {
  try {
    var meta = document.querySelector('meta[name="viewport" i]');
    if (meta) {
      var metaContent = meta.getAttribute("content") || "";
      var match = /(?:^|[,\\s;])width\\s*=\\s*(\\d+(?:\\.\\d+)?)(?=$|[,\\s;])/i.exec(metaContent);
      if (match) {
        var declared = Number(match[1]);
        if (Number.isFinite(declared) && declared > 0) return Math.round(declared + 16);
      }
    }
    var body = document.body;
    if (!body) return null;
    var bodyStyle = window.getComputedStyle(body);
    var bodyHasMaxWidth = bodyStyle.maxWidth && bodyStyle.maxWidth.endsWith("px");
    var bodyPadding =
      (parseFloat(bodyStyle.paddingLeft) || 0) + (parseFloat(bodyStyle.paddingRight) || 0);
    var bodyMargin = bodyHasMaxWidth
      ? 0
      : (parseFloat(bodyStyle.marginLeft) || 0) + (parseFloat(bodyStyle.marginRight) || 0);
    var bodyExtra = bodyPadding + bodyMargin;
    var maxCap = 0;
    var checkEl = function (el) {
      if (!el || el.nodeType !== 1) return;
      var cs = window.getComputedStyle(el);
      var mw = cs.maxWidth;
      if (mw && mw.endsWith("px")) {
        var n = parseFloat(mw);
        if (Number.isFinite(n) && n > 0) {
          var total =
            el === body
              ? n + (cs.boxSizing === "border-box" ? 0 : bodyPadding)
              : n + (bodyHasMaxWidth ? 0 : bodyExtra);
          if (total > maxCap) maxCap = total;
        }
      }
    };
    checkEl(body);
    var children = body.children;
    for (var i = 0; i < children.length; i++) {
      var child = children[i];
      checkEl(child);
      var grand = child.children;
      for (var j = 0; j < grand.length; j++) {
        checkEl(grand[j]);
      }
    }
    var docEl = document.documentElement;
    var scrollW = Math.max(docEl ? docEl.scrollWidth : 0, body.scrollWidth || 0);
    var clientW = docEl ? docEl.clientWidth : window.innerWidth;
    var overflowW = scrollW > clientW + 1 ? scrollW : 0;
    var best = Math.max(maxCap, overflowW);
    return best > 0 ? Math.round(best + 16) : null;
  } catch (_e) {
    return null;
  }
})()`;

/** First valid completed content-width measurement kept per live WebContents across reloads/switches. */
const firstContentWidths = new WeakMap();

/**
 * Measure a browser page's natural content width in an isolated world.
 * Never falls back to main-world execution; returns `{ ok: false, width: null }` when
 * isolated execution is unavailable, the view has no committed URL, or evaluation fails.
 * @param {Electron.WebContents} webContents
 * @returns {Promise<{ ok: boolean, width: number | null }>}
 */
async function measureWebContentsContentWidth(webContents) {
  try {
    if (webContents.isDestroyed?.()) return { ok: false, width: null };
    const url = webContents.getURL?.() ?? "";
    if (!url || url === "about:blank") return { ok: false, width: null };
    if (typeof webContents.executeJavaScriptInIsolatedWorld !== "function") {
      return { ok: false, width: null };
    }
    const raw = await webContents.executeJavaScriptInIsolatedWorld(BROWSER_CONTENT_WIDTH_WORLD_ID, [
      { code: BROWSER_CONTENT_WIDTH_SCRIPT },
    ]);
    const width =
      typeof raw === "number" && Number.isFinite(raw) && raw > 0 ? Math.round(raw) : null;
    return { ok: true, width };
  } catch {
    return { ok: false, width: null };
  }
}

const MAX_FAVICON_BYTES = 16 * 1024;
const MAX_FAVICON_INPUT_BYTES = 256 * 1024;
// A data URL can encode each byte as a three-character percent escape.
const MAX_FAVICON_CANDIDATE_LENGTH = MAX_FAVICON_INPUT_BYTES * 3 + 128;
const FAVICON_SIZE = 32;
const FAVICON_DECODE_WORLD_ID = 997;
const MAX_FAVICON_REDIRECTS = 5;
const FAVICON_FETCH_TIMEOUT_MS = 5000;
const viewFavicons = new WeakMap();
const RASTER_FAVICON_TYPE =
  /^image\/(?:apng|avif|bmp|gif|ico|jpeg|jpg|pjpeg|png|vnd\.microsoft\.icon|webp|x-icon|x-ms-bmp|x-png)$/;
const SVG_FAVICON_TYPE = "image/svg+xml";

const FAVICON_CREDENTIAL_PART = new RegExp(
  [
    "token|secret|passw|signature|credential|verifier|api[-_]?key|sess(ion)?[-_]?id",
    "saml(request|response|art)",
    "(access|auth(?:orization)?|oauth|login|pass|private|secure|signing)[-_.]?(code|key|pwd|sig|ticket)",
  ].join("|"),
  "i",
);
const FAVICON_CREDENTIAL_NAME = /^(auth|authorization|code|jwt|key|otp|pass|pwd|sid|sig|ticket)$/i;

function decodeCredentialUrlPart(value) {
  return value.replace(/%([0-7][0-9a-f])/gi, (_match, hex) =>
    String.fromCharCode(Number.parseInt(hex, 16)),
  );
}

function faviconUrlCarriesCredential({ username, password, pathname, search, hash }) {
  if (username !== "" || password !== "") return true;
  const pathParams = decodeCredentialUrlPart(pathname)
    .split("/")
    .flatMap((segment) => segment.split(";").slice(1));
  const fragmentQueries = decodeCredentialUrlPart(hash.slice(1))
    .split(/[?;]/)
    .filter((part) => part.includes("="));
  const params = [search, ...fragmentQueries, ...pathParams].flatMap((query) => [
    ...new URLSearchParams(query.replaceAll(";", "&")).keys(),
  ]);
  return params.some(
    (name) => FAVICON_CREDENTIAL_PART.test(name) || FAVICON_CREDENTIAL_NAME.test(name),
  );
}

/**
 * Validate a candidate favicon declared by a page before selecting or fetching it.
 *
 * @param {unknown} value
 * @returns {{ kind: "data" | "large-data", value: string } | { kind: "remote", url: string } | null}
 */
function parseFaviconCandidate(value) {
  if (typeof value !== "string" || value.length > MAX_FAVICON_CANDIDATE_LENGTH) return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const mime = /^data:(image\/[a-z0-9.+-]+)(?:;[^,]*)?,/i.exec(trimmed)?.[1].toLowerCase();
  if (mime) {
    if (Buffer.byteLength(trimmed, "utf8") <= MAX_FAVICON_BYTES) {
      return { kind: "data", value: trimmed };
    }
    return RASTER_FAVICON_TYPE.test(mime) || mime === SVG_FAVICON_TYPE
      ? { kind: "large-data", value: trimmed }
      : null;
  }
  try {
    const parsed = new URL(trimmed);
    if (
      (parsed.protocol === "https:" || parsed.protocol === "http:") &&
      !faviconUrlCarriesCredential(parsed)
    ) {
      return { kind: "remote", url: trimmed };
    }
  } catch {
    return null;
  }
  return null;
}

async function shrinkFavicon(webContents, base64, mime, signal) {
  const code = `(async () => {
    const bytes = Uint8Array.from(atob(${JSON.stringify(base64)}), (char) => char.charCodeAt(0));
    const blob = new Blob([bytes], { type: ${JSON.stringify(mime)} });
    let bitmap;
    let svgUrl;
    try {
      let image;
      let width;
      let height;
      if (blob.type === "image/svg+xml") {
        // Chromium disables scripts and external loads when SVG is used as an image.
        svgUrl = URL.createObjectURL(blob);
        image = new Image();
        image.src = svgUrl;
        await image.decode();
        width = image.naturalWidth;
        height = image.naturalHeight;
      } else {
        bitmap = await createImageBitmap(blob);
        image = bitmap;
        width = bitmap.width;
        height = bitmap.height;
      }
      const scale = Math.min(1, ${FAVICON_SIZE} / Math.max(width, height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(width * scale));
      canvas.height = Math.max(1, Math.round(height * scale));
      canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL("image/png");
    } finally {
      bitmap?.close();
      if (svgUrl) URL.revokeObjectURL(svgUrl);
    }
  })()`;
  try {
    // Electron otherwise queues this call until loading stops and then targets the current page.
    if (webContents.isLoadingMainFrame?.()) await once(webContents, "did-stop-loading", { signal });
    if (
      signal.aborted ||
      webContents.isDestroyed?.() ||
      !webContents.getURL() ||
      webContents.isLoadingMainFrame?.()
    ) {
      return null;
    }
    // Decode with Chromium's sandboxed image codecs, including ICO on macOS and Linux.
    const png = await webContents.executeJavaScriptInIsolatedWorld?.(FAVICON_DECODE_WORLD_ID, [
      { code },
    ]);
    return typeof png === "string" &&
      png.startsWith("data:image/png;base64,") &&
      png.length <= MAX_FAVICON_BYTES
      ? png
      : null;
  } catch {
    return null;
  }
}

async function readBoundedImageResponse(response, webContents, signal) {
  const cancelBody = () => {
    void response?.body?.cancel?.().catch(() => {});
  };
  if (!response?.ok || signal.aborted) {
    cancelBody();
    return null;
  }
  const rawType =
    typeof response.headers?.get === "function" ? response.headers.get("content-type") : null;
  const mime = typeof rawType === "string" ? rawType.split(";", 1)[0].trim().toLowerCase() : "";
  if (!/^image\/[a-z0-9.+-]+$/.test(mime)) {
    cancelBody();
    return null;
  }
  const canShrink = RASTER_FAVICON_TYPE.test(mime) || mime === SVG_FAVICON_TYPE;
  const dataPrefix = `data:${mime};base64,`;
  const maxPassThroughBytes = 3 * Math.floor((MAX_FAVICON_BYTES - dataPrefix.length) / 4);
  const maxBytes = canShrink ? MAX_FAVICON_INPUT_BYTES : maxPassThroughBytes;
  const contentLength =
    typeof response.headers?.get === "function"
      ? Number(response.headers.get("content-length"))
      : Number.NaN;
  if (contentLength > maxBytes || !response.body) {
    cancelBody();
    return null;
  }
  const chunks = [];
  let total = 0;
  // Leaving the stream early cancels it, including for chunked responses with no length header.
  for await (const chunk of response.body) {
    total += chunk.byteLength;
    if (total > maxBytes || signal.aborted) return null;
    chunks.push(chunk);
  }
  if (signal.aborted || total === 0) return null;
  const base64 = Buffer.concat(chunks, total).toString("base64");
  if (total <= maxPassThroughBytes) return dataPrefix + base64;
  return shrinkFavicon(webContents, base64, mime, signal);
}

/**
 * Fetch a remote favicon strictly through the view's own guarded session, checking
 * navigation policy and credential safety on every hop, returning <=16KiB data:image.
 */
async function fetchGuardedFaviconDataUrl({ url, webContents, checkNavigation, signal }) {
  const sessionFetch = webContents.session?.fetch;
  if (typeof sessionFetch !== "function") return null;
  const fetchHop = async (hopUrl, remainingRedirects) => {
    if (signal?.aborted || webContents.isDestroyed?.()) return null;
    const candidate = parseFaviconCandidate(hopUrl);
    if (!candidate || candidate.kind !== "remote") return null;
    if (checkNavigation) {
      const verdict = await checkNavigation(candidate.url);
      if (signal?.aborted || webContents.isDestroyed?.() || !verdict?.ok) return null;
    }
    let response;
    try {
      response = await sessionFetch.call(webContents.session, candidate.url, {
        redirect: "manual",
        credentials: "omit",
        signal,
      });
    } catch {
      return null;
    }
    if (signal?.aborted || webContents.isDestroyed?.()) {
      void response?.body?.cancel?.().catch(() => {});
      return null;
    }
    if (response && response.status >= 300 && response.status < 400) {
      const location =
        typeof response.headers?.get === "function" ? response.headers.get("location") : null;
      void response.body?.cancel?.().catch(() => {});
      if (!location || remainingRedirects <= 0) return null;
      try {
        return fetchHop(new URL(location, candidate.url).toString(), remainingRedirects - 1);
      } catch {
        return null;
      }
    }
    return readBoundedImageResponse(response, webContents, signal);
  };
  return fetchHop(url, MAX_FAVICON_REDIRECTS);
}

/**
 * Track URL, title and history changes for the owning renderer, including
 * detached views. Attached once at create time.
 *
 * @param {object} params
 * @param {string} params.conversationId
 * @param {Electron.WebContents} params.webContents
 * @param {(channel: string, payload: unknown) => void} params.send  window-scoped sender
 * @param {() => { view?: { webContents?: Electron.WebContents }, agentContext?: { revoked?: boolean }, navigationPolicyEnforced?: boolean } | null | undefined} [params.getEntry]
 * @param {(url: string) => Promise<{ ok: boolean }>} [params.checkNavigation]
 */
function attachNavListeners({ conversationId, webContents, send, getEntry, checkNavigation }) {
  let navGeneration = 0;
  let faviconFetchSeq = 0;
  let faviconAbort = null;
  const cancelFaviconFetch = () => {
    faviconFetchSeq += 1;
    if (faviconAbort) {
      faviconAbort.abort();
      faviconAbort = null;
    }
  };
  const emitPageMetadata = (url, title = webContents.getTitle()) => {
    const faviconUrl = viewFavicons.get(webContents);
    send(
      "browser-url-changed",
      faviconUrl !== undefined
        ? { conversationId, url, title, faviconUrl }
        : { conversationId, url, title },
    );
  };
  const emitUrl = (url) => {
    emitPageMetadata(url);
    const { canGoBack, canGoForward } = readNavState(webContents);
    send("browser-nav-state", { conversationId, canGoBack, canGoForward });
  };
  const clearPageFavicon = () => {
    navGeneration += 1;
    cancelFaviconFetch();
    viewFavicons.set(webContents, null);
  };
  // Full main-frame navigation (loadURL, redirects, back/forward, reload).
  webContents.on("did-navigate", (_e, url) => {
    if (!url || url === "about:blank") firstContentWidths.delete(webContents);
    clearPageFavicon();
    emitUrl(url);
  });
  // Electron commits error pages without emitting did-navigate.
  webContents.on("did-fail-load", (_e, _code, _description, _url, isMainFrame) => {
    if (!isMainFrame) return;
    clearPageFavicon();
    const url = webContents.getURL();
    if (url && url !== "about:blank") emitPageMetadata(url);
  });
  // SPA route changes / hash links / history.pushState within the same doc.
  webContents.on("did-navigate-in-page", (_e, url, isMainFrame) => {
    if (isMainFrame) emitUrl(url);
  });
  webContents.on("page-title-updated", (_e, title) => {
    emitPageMetadata(webContents.getURL(), title);
  });
  webContents.on("destroyed", cancelFaviconFetch);
  webContents.on("page-favicon-updated", (_e, favicons) => {
    cancelFaviconFetch();
    const candidates = Array.isArray(favicons)
      ? favicons.map(parseFaviconCandidate).filter(Boolean)
      : [];
    const currentUrl = webContents.getURL();
    if (candidates.length === 0) {
      viewFavicons.set(webContents, null);
      if (currentUrl && currentUrl !== "about:blank") emitPageMetadata(currentUrl);
      return;
    }
    if (candidates[0].kind === "data") {
      viewFavicons.set(webContents, candidates[0].value);
      if (currentUrl && currentUrl !== "about:blank") emitPageMetadata(currentUrl);
      return;
    }
    const myGen = navGeneration;
    const myFetchId = faviconFetchSeq;
    const controller = new AbortController();
    faviconAbort = controller;
    const timer = setTimeout(() => controller.abort(), FAVICON_FETCH_TIMEOUT_MS);
    const tryCandidate = async (index) => {
      if (
        index >= candidates.length ||
        controller.signal.aborted ||
        webContents.isDestroyed?.() ||
        myGen !== navGeneration ||
        myFetchId !== faviconFetchSeq
      ) {
        return null;
      }
      const candidate = candidates[index];
      if (candidate.kind === "data") return candidate.value;
      let fetched;
      try {
        if (candidate.kind === "large-data") {
          // This branch only receives a validated data: URL. No network access is involved.
          const response = await fetch(candidate.value, { signal: controller.signal });
          fetched = await readBoundedImageResponse(response, webContents, controller.signal);
        } else {
          fetched = await fetchGuardedFaviconDataUrl({
            url: candidate.url,
            webContents,
            checkNavigation,
            signal: controller.signal,
          });
        }
      } catch {
        // An invalid data URL or interrupted body leaves any later candidates eligible.
        fetched = null;
      }
      return fetched || tryCandidate(index + 1);
    };
    void (async () => {
      let resolved = null;
      try {
        resolved = await Promise.race([
          tryCandidate(0),
          aborted(controller.signal, controller).then(() => null),
        ]);
      } finally {
        clearTimeout(timer);
        if (faviconAbort === controller) faviconAbort = null;
      }
      if (myGen !== navGeneration || myFetchId !== faviconFetchSeq || webContents.isDestroyed?.()) {
        return;
      }
      viewFavicons.set(webContents, controller.signal.aborted ? null : resolved);
      const urlAfter = webContents.getURL();
      if (urlAfter && urlAfter !== "about:blank") emitPageMetadata(urlAfter);
    })();
  });
  webContents.on("did-finish-load", () => {
    const url = webContents.getURL();
    emitPageMetadata(url);
    if (!url || url === "about:blank") {
      firstContentWidths.delete(webContents);
      return;
    }
    if (firstContentWidths.has(webContents)) return;
    const entryBefore = getEntry?.();
    if (entryBefore?.agentContext?.revoked) return;
    const contextBefore = entryBefore?.agentContext;
    void measureWebContentsContentWidth(webContents).then((res) => {
      if (!res.ok || webContents.isDestroyed?.()) return;
      if ((webContents.getURL?.() ?? "") !== url) return;
      const entryAfter = getEntry?.();
      if (getEntry && (!entryAfter || entryAfter !== entryBefore)) return;
      if (entryAfter?.agentContext?.revoked || entryAfter?.agentContext !== contextBefore) return;
      if (!firstContentWidths.has(webContents)) {
        firstContentWidths.set(webContents, { width: res.width });
        send("browser-content-width", { conversationId, width: res.width });
      }
    });
  });
}

// ── Design mode (point-and-prompt) ─────────────────────────────────────────
// A toolbar toggle injects an in-page picker: hover highlights, click opens an
// anchored input+Send popup, Send routes the element + a cropped screenshot to
// the agent via the normal chat path (no backend route — pure client affordance).
// The injected script (can't require electron) reports back over `console.log`
// markers, which the console listener below forwards to the owning renderer:
//   __omni_<nonce>_element_select__<json>         element clicked, popup shown
//   __omni_<nonce>_element_prompt_submit__<json>  user pressed Send / Enter
//   __omni_<nonce>_element_dismiss__              user pressed × / Escape
//
// SECURITY (console.log is a main-world back-channel a hostile top page could
// forge, so two layers):
//   1. Gesture gate (primary): a submit marker is honored only if a REAL native
//      input event landed in the view within DESIGN_MODE_GESTURE_WINDOW_MS —
//      page JS can't synthesize one, so unattended forged submits are dropped.
//   2. Nonce (defense-in-depth): every marker must echo a per-enable random
//      nonce; a cross-realm iframe can't read the top frame's console to learn it.

/**
 * Per-conversation design-mode console listener, bound to its webContents,
 * conversationId, the per-enable `nonce`, and a `gestureState` ref. A late
 * marker is tagged with its own conversationId and can't mutate another's
 * state. Stored on the registry entry so `close()` detaches it.
 *
 * @param {string} conversationId
 * @param {object} entry  registry entry (holds `.view`)
 * @param {(channel: string, payload: unknown) => void} send  window-scoped sender
 * @param {string} nonce  per-enable secret every legit marker must echo
 * @param {{ lastGestureAt: number }} gestureState  updated by the input-event listener
 * @returns {(event: unknown, level: unknown, message: unknown) => void}
 */
function makeDesignModeConsoleHandler(conversationId, entry, send, nonce, gestureState) {
  const SELECT = `__omni_${nonce}_element_select__`;
  const SUBMIT = `__omni_${nonce}_element_prompt_submit__`;
  const DISMISS = `__omni_${nonce}_element_dismiss__`;
  return (_event, _level, message) => {
    // The webContents may be destroyed mid-callback during teardown; bail
    // rather than fire against a dead object.
    if (!entry || !entry.view || entry.view.webContents.isDestroyed?.()) return;
    if (typeof message !== "string") return;
    // Nonce gate: any marker whose prefix doesn't carry THIS view's nonce is
    // ignored outright (stops cross-realm/iframe forgery).
    if (message.startsWith(SELECT)) {
      (async () => {
        try {
          const info = JSON.parse(message.slice(SELECT.length));
          let screenshotDataUrl = null;
          if (info.rect && info.rect.width > 0 && info.rect.height > 0) {
            const dpr = entry.view.webContents.getZoomFactor() || 1;
            const image = await captureCredentialSafePage(entry.view.webContents, {
              x: Math.round(info.rect.x * dpr),
              y: Math.round(info.rect.y * dpr),
              width: Math.round(info.rect.width * dpr),
              height: Math.round(info.rect.height * dpr),
            });
            screenshotDataUrl = "data:image/png;base64," + image.toPNG().toString("base64");
          }
          send("browser-element-selected", {
            conversationId,
            ...info,
            screenshot: screenshotDataUrl,
          });
        } catch (e) {
          console.error("[design-mode]", e);
        }
      })();
      return;
    }
    if (message.startsWith(SUBMIT)) {
      // GESTURE GATE — the load-bearing check. A submit is an auto-send into
      // the agent, so it must be backed by a real, recent native gesture in
      // the view. No recent native input → drop silently (forged/unattended).
      const now = Date.now();
      const sinceGesture = now - (gestureState.lastGestureAt || 0);
      if (!gestureState.lastGestureAt || sinceGesture > DESIGN_MODE_GESTURE_WINDOW_MS) {
        return;
      }
      try {
        const payload = JSON.parse(message.slice(SUBMIT.length));
        send("browser-element-prompt-submit", { conversationId, ...payload });
      } catch (e) {
        console.error("[design-mode]", e);
      }
      return;
    }
    if (message === DISMISS) {
      send("browser-element-prompt-dismiss", { conversationId });
    }
  };
}

/**
 * Native input-event listener: stamps `gestureState.lastGestureAt` on a real
 * mouse/key-down inside the view. Page JS can't synthesize native input, so a
 * fresh stamp proves genuine interaction — the gesture gate the console handler
 * requires before honoring a submit marker.
 *
 * Agent actions send input through the DevTools protocol, which fires
 * input-event too. Input while `isAgentInput()` holds is the agent's, not
 * the user's: it never stamps, and it voids an earlier stamp so a submit the
 * agent's input set off can't ride the user's last click.
 *
 * @param {{ lastGestureAt: number }} gestureState
 * @param {() => boolean} [isAgentInput]
 * @returns {(event: unknown, input: { type?: string }) => void}
 */
function makeDesignModeInputHandler(gestureState, isAgentInput = () => false) {
  return (_event, input) => {
    const type = input && input.type;
    // Any input of the agent's voids the stamp, a mouse move included: the
    // page's handler for it could otherwise submit on the user's last click.
    if (isAgentInput()) {
      gestureState.lastGestureAt = 0;
      return;
    }
    // mouseDown = click-to-select; keyDown = Enter-to-submit; rawKeyDown = pre-IME.
    if (type === "mouseDown" || type === "keyDown" || type === "rawKeyDown") {
      gestureState.lastGestureAt = Date.now();
    }
  };
}

/**
 * Register every `omnigent:browser-*` IPC handler. Idempotent per process is
 * NOT guaranteed — call exactly once from main.js's registerIpc.
 *
 * @param {object} deps
 * @param {Electron.IpcMain} deps.ipcMain
 * @param {(event: Electron.IpcMainInvokeEvent) => boolean} deps.isPinnedOriginSender
 *        The privileged-origin trust gate. Load-bearing — applied to every handler.
 * @param {(event: Electron.IpcMainInvokeEvent) =>
 *          (import('./browserViewRegistry').Registry | null)} deps.getRegistryForEvent
 *        Resolves the sender window's own browser-view registry.
 * @param {(event: Electron.IpcMainInvokeEvent, request: { url: string, grant: string }) =>
 *          Promise<"always" | "once" | null>} deps.confirmAgentNavigation
 *        Asks the user (native dialog) whether the agent may open a promptable
 *        internal address; "always" persists the grant in main so a retry sees
 *        it in the allowlist.
 * @param {(event: Electron.IpcMainInvokeEvent) => (object | null)} [deps.getWindowForEvent]
 *        The shell window that owns the sender, used to parent native dialogs.
 * @param {(event: Electron.IpcMainInvokeEvent) => boolean} [deps.showsServerForEvent]
 *        Whether the sender's window still shows its server's page. Pushes to a
 *        window that navigated to a foreign page are dropped at send time.
 * @param {(event: Electron.IpcMainInvokeEvent, url: string, opts: object) =>
 *          Promise<boolean>} [deps.requestPreviewHostForEvent]
 *        After a blocked navigation, asks whether the session's host may open
 *        localhost pages; true asks the renderer to refresh provenance before retrying.
 * @param {(event: Electron.IpcMainInvokeEvent, url: string, opts: object) =>
 *          Promise<boolean>} [deps.requestTrustedRemoteHostForEvent]
 *        Same, for a host the user trusts explicitly instead of over SSH.
 */
function registerBrowserIpc({
  ipcMain,
  isPinnedOriginSender,
  getRegistryForEvent,
  getAgentContextForEvent = () => null,
  consumeUserNavigation = () => false,
  recoverAgentNavigationForEvent = async () => false,
  getAgentNavigationHintForEvent = () => null,
  confirmAgentNavigation = async () => null,
  requestPreviewHostForEvent = async () => false,
  requestTrustedRemoteHostForEvent = async () => false,
  // The window with a tab's one page (browserTabs.js).
  routeViewForEvent = () => null,
  whileOpeningView = (handler) => handler, // the page's window while it opens
  refuseCloseForEvent = (_event, args) =>
    pastAgentDeadline(args) ? { ok: false, removed: false, expired: true } : null,
  // Injected so native dialogs can be parented to the sender's window.
  getWindowForEvent = () => null,
  showsServerForEvent = () => true,
  chromeCookieStore = chromeCookieStoreModule,
  // Injected so the macOS-only guard is testable on any CI platform.
  platform = process.platform,
  // Injected so the native confirmation is testable without Electron dialogs.
  confirmCookieImport = askToImportChromeCookies,
}) {
  // Only prompts currently awaiting an answer need a close marker. A blank tab
  // has no native entry yet, so entry identity cannot detect its close.
  const pendingPromptNavigations = new WeakMap();
  const pendingFor = (registry, viewId) => {
    let byView = pendingPromptNavigations.get(registry);
    if (!byView) {
      byView = new Map();
      pendingPromptNavigations.set(registry, byView);
    }
    let pending = byView.get(viewId);
    if (!pending) {
      pending = new Set();
      byView.set(viewId, pending);
    }
    return pending;
  };

  /**
   * Resolve the sender's registry after the privileged-origin gate. Returns
   * `{ registry }` on success or `{ error }` (a structured result, never a
   * throw) so the relay/toolbar surfaces a clean error.
   */
  const gateRegistry = (event) => {
    if (!isPinnedOriginSender(event)) {
      return { error: "browser IPC is only available to the connected server's page" };
    }
    const registry = getRegistryForEvent(event);
    if (!registry) return { error: "no browser registry for this window" };
    return { registry };
  };

  /** A window-scoped sender for the event's own webContents. Used to push
   *  url/nav-state pings back to exactly the renderer that drives the view. */
  const senderFor = (event) => (channel, payload) => {
    try {
      if (!showsServerForEvent(event)) return;
      event.sender.send(channel, payload);
    } catch {
      /* window torn down */
    }
  };
  const viewGate = (event, viewId, purpose) =>
    routedGate(
      gateRegistry(event),
      () => routeViewForEvent(event, viewId, purpose),
      senderFor(event),
    );

  // `deadline` carries the caller's `deadlineAt`: past it, nothing runs, so an
  // expired call can't revoke (and blank) a page the agent no longer waits on.
  async function withAgentView(event, args, deadline = args) {
    if (pastAgentDeadline(deadline)) return { error: PAGE_TIMEOUT_ERROR };
    const gated = viewGate(event, args?.conversationId, "agent");
    if (gated.error) return gated;
    const entry = gated.registry.get(args?.conversationId);
    if (!entry) return { error: "No browser view" };
    const context = entry.agentContext;
    if (context?.revoked) return { error: "The previous browser page is no longer available" };
    if (hasHostLocalAccess(context)) {
      const opts = args?.opts;
      if (
        opts?.sessionHostProtocol !== SESSION_HOST_PROTOCOL ||
        typeof opts.sourceHostId !== "string" ||
        !opts.sourceHostId
      ) {
        return { error: "Current session host is required to read this browser view" };
      }
      const currentContext = getAgentContextForEvent(event, opts);
      if (opts.sourceHostId !== context.sourceHostId || !hasHostLocalAccess(currentContext)) {
        // A tab check (browser_tabs list / select) only reads: it refuses the
        // tab but leaves its page, which may still hold the user's work.
        if (args?.action === "check_page") {
          return { error: "this tab shows a page from this session's previous host" };
        }
        firstContentWidths.delete(entry.view.webContents);
        await gated.registry.revokeAgentView(args.conversationId);
        return { error: "Session host changed; the previous browser page is no longer available" };
      }
    }
    return { ...gated, entry };
  }

  function pageAgentContext(event, entry, opts, actionSourceHost) {
    const sourceHostId = actionSourceHost ?? opts?.sourceHostId ?? null;
    const current = getAgentContextForEvent(event, { ...opts, sourceHostId, agent: true });
    const previous = entry.agentContext;
    // Only an approval already held by main for this session's host can carry forward.
    return current &&
      sourceHostId !== null &&
      previous?.sourceHostId === sourceHostId &&
      previous.serverOrigin === current.serverOrigin &&
      previous.userNavigation !== true &&
      previous.allowOnce
      ? { ...current, allowOnce: previous.allowOnce }
      : current;
  }

  const isCurrentAgentView = (event, gated, viewId) =>
    showsServerForEvent(event) &&
    viewGate(event, viewId, "agent").registry === gated.registry &&
    gated.registry.get(viewId) === gated.entry &&
    !gated.entry.agentContext?.revoked;

  function watchAgentPage(event, gated, viewId) {
    const wc = gated.entry.view.webContents;
    const frame = wc.mainFrame;
    const url = wc.getURL();
    const unwatch = watchDocumentChange(wc);
    return {
      unwatch,
      assertCurrentPage() {
        if (
          !isCurrentAgentView(event, gated, viewId) ||
          wc.isDestroyed?.() ||
          wc.mainFrame !== frame ||
          wc.getURL() !== url ||
          wc.isLoadingMainFrame?.() ||
          unwatch.changed()
        ) {
          throw new Error("this tab's page changed while it was checked; try again");
        }
      },
    };
  }

  async function authorizeAgentPage(gated, viewId, context, deadlineAt, assertCurrentPage) {
    const result = await checkAgentPage(
      gated.registry,
      gated.entry,
      viewId,
      context,
      deadlineAt,
      assertCurrentPage,
    );
    if (result?.refused) {
      if (!context?.sourceHostId)
        return "Current session host is required to read this browser view";
      return `this tab shows a page agents in this session can't open (${result.error})`;
    }
    return result?.error;
  }

  // Open (create-if-absent) or navigate a conversation's view, and measure it
  // into place. `force` reloads even on the same URL (agent "bring me back"
  // intent). Returns the registry's structured `{ ok, created, error }`.
  const openOrNavigate = async (event, args, purpose, sender) => {
    const userNavigation = purpose === "user";
    const g = routedGate(
      sender,
      () => routeViewForEvent(event, args?.conversationId, purpose),
      senderFor(event),
    );
    if (g.error) return { ok: false, error: g.error, ...(g.elsewhere ? { elsewhere: true } : {}) };
    const { conversationId, url, bounds, opts } = args ?? {};
    if (typeof conversationId !== "string" || !conversationId) {
      return { ok: false, error: "conversationId is required" };
    }
    // Past its deadline the call changes nothing: it must not take over a
    // pending navigation's place or clear the page.
    if (pastAgentDeadline(opts)) {
      return { ok: false, created: false, superseded: false, error: PAGE_TIMEOUT_ERROR };
    }
    const isCurrentNavigation =
      g.registry.beginAgentNavigation(conversationId, opts?.navigationRetryToken) ?? (() => false);
    const cancelled = {
      ok: false,
      created: false,
      error: "navigation superseded or closed",
      // Whether a newer navigation took the view (components/BrowserPane/agentTools keeps its tab).
      get superseded() {
        return !isCurrentNavigation();
      },
    };
    // A forwarded agent navigation also ends at its caller's deadline.
    const isCurrent = () =>
      isCurrentNavigation() && isPinnedOriginSender(event) && !pastAgentDeadline(opts);
    const agent = true;
    // Renderer flags do not establish user intent.
    // The first-party renderer supplies the source-session host; main owns
    // the target and eligibility. Caller exception flags never establish identity.
    const navigationContext = () => {
      const context = getAgentContextForEvent(event, opts);
      return userNavigation ? { ...context, userNavigation: true } : context;
    };
    let agentContext = navigationContext();
    const options = {
      force: !!opts?.force,
      agent,
      agentContext,
      ...(opts?.deadlineAt !== undefined ? { deadlineAt: opts.deadlineAt } : {}),
    };
    const activeRegistry = g.registry;

    const finish = (r) => {
      // On first creation, wire nav listeners here (not in the registry factory,
      // which stays Electron-free) so the URL bar can live-track the real url.
      if (r.ok && r.created && r.entry) {
        attachNavListeners({
          conversationId,
          webContents: r.entry.view.webContents,
          send: g.send,
          getEntry: () => activeRegistry.get(conversationId),
          checkNavigation: async (faviconUrl) => {
            const entry = activeRegistry.get(conversationId);
            if (!entry) return { ok: false };
            if (!entry.navigationPolicyEnforced) return { ok: true };
            if (typeof activeRegistry.checkAgentNavigation !== "function") return { ok: true };
            return await activeRegistry.checkAgentNavigation(
              conversationId,
              faviconUrl,
              entry.agentContext,
            );
          },
        });
      }
      // Strip the non-serializable `entry` before it crosses the IPC boundary.
      const hint =
        !r.ok && agent
          ? getAgentNavigationHintForEvent(
              event,
              url,
              opts?.sourceHostId,
              opts?.rememberedArcaHostId,
              opts?.sourceIsArcaHost,
              r.localhostBlocked === true,
              opts?.trustedRemotePreviewProtocol,
            )
          : null;
      return {
        ok: r.ok,
        created: r.created ?? false,
        ...(r.superseded === true ? { superseded: true } : {}),
        ...(r.ok ? { hostIsThisMachine: r.entry?.agentContext?.hostIsThisMachine === true } : {}),
        ...(r.ok && r.entry?.agentContext?.hostIsSshPreview ? { sshPreviewHost: true } : {}),
        ...(r.ok && r.entry?.agentContext?.hostIsTrustedRemotePreview
          ? { trustedRemotePreviewHost: true }
          : {}),
        error: hint ? `${r.error} ${hint}` : r.error,
      };
    };

    const navigate = async (registry, context = agentContext) => {
      if (!isCurrent()) return cancelled;
      if (registry.needsAgentViewRevocation?.(registry.get(conversationId), context)) {
        const revoking = registry.get(conversationId);
        if (revoking?.view?.webContents) firstContentWidths.delete(revoking.view.webContents);
        const cleared = await registry.revokeAgentView(conversationId, isCurrent);
        if (!isCurrent()) return cancelled;
        if (!cleared.ok) return cleared;
      }
      if (url) {
        const verdict = await registry.checkAgentNavigation(conversationId, url, context);
        if (!isCurrent()) return cancelled;
        if (!verdict.ok) return verdict;
      }
      return registry.openOrNavigate(conversationId, url, bounds, {
        ...options,
        agentContext: context,
      });
    };
    let r = await navigate(activeRegistry);
    if (!isCurrent()) return cancelled;

    // A promptable private-address refusal goes straight to the permission
    // dialog; Arca recovery applies only to other loopback denials.
    let recovered = false;
    let recoveryRequested = false;
    if (!r.ok && agent && (!r.grant || r.localhostBlocked === true)) {
      try {
        recovered = await recoverAgentNavigationForEvent(
          event,
          url,
          opts?.sourceHostId,
          opts?.rememberedArcaHostId,
          opts?.sourceIsArcaHost,
          () => {
            recoveryRequested = true;
          },
        );
      } catch {
        recovered = false;
      }
      if (recovered) {
        const refreshed = viewGate(event, conversationId, purpose);
        if (refreshed.error || refreshed.registry !== activeRegistry || !isCurrent())
          return cancelled;
        agentContext = navigationContext();
        r = await navigate(activeRegistry);
      }
    }
    // Typed URLs and links reach here too; the question names the session's host, not the page.
    // SSH verification runs first when the renderer offered it; explicit trust
    // is the fallback for hosts with no SSH destination, such as sandboxes.
    let previewAllowed = false;
    if (
      !r.ok &&
      r.localhostBlocked === true &&
      opts?.sessionHostProtocol === SESSION_HOST_PROTOCOL &&
      !recovered &&
      isCurrent()
    ) {
      try {
        if (opts?.sshPreviewProtocol === SSH_PREVIEW_PROTOCOL) {
          previewAllowed = (await requestPreviewHostForEvent(event, url, opts)) === true;
        }
        if (
          !previewAllowed &&
          !recoveryRequested &&
          isCurrent() &&
          opts?.trustedRemotePreviewProtocol === TRUSTED_REMOTE_PREVIEW_PROTOCOL
        ) {
          previewAllowed = (await requestTrustedRemoteHostForEvent(event, url, opts)) === true;
        }
      } catch {
        previewAllowed = false;
      }
    }
    if (!isCurrent()) return cancelled;
    if (previewAllowed) {
      // Consent may outlive a session-host change; the renderer must resolve it again.
      return {
        ok: false,
        created: false,
        retryWithFreshHost: true,
        navigationRetryToken: isCurrentNavigation.retryToken,
        error: "Localhost access allowed; refresh the session host before retrying.",
      };
    }
    if (r.ok || !agent || !r.grant) return finish(r);
    const grant = r.grant;
    const pending = pendingFor(activeRegistry, conversationId);
    const request = { cancelled: false };
    pending.add(request);
    return (async () => {
      try {
        const choice = await confirmAgentNavigation(event, { url, grant });
        if (request.cancelled || !isCurrent()) {
          return finish({
            ok: false,
            error: `${r.error} Browser tab closed before the answer; navigation cancelled.`,
          });
        }
        if (choice === "always" || choice === "once") {
          // The prompt can span a server switch (same registry, new pinned
          // origin); never retry the old server's answer under the new policy.
          const regate = viewGate(event, conversationId, purpose);
          const serverOrigin = getAgentContextForEvent(event, opts)?.serverOrigin;
          if (
            regate.error ||
            regate.registry !== activeRegistry ||
            serverOrigin !== agentContext?.serverOrigin
          ) {
            return finish({
              ok: false,
              error: `${r.error} The window changed servers before the answer; navigation cancelled.`,
            });
          }
          if (choice === "always") {
            // Main persisted the grant, so the injected allowlist now has it.
            return finish(await navigate(regate.registry, { ...agentContext, allowOnce: [grant] }));
          }
          return finish(
            await navigate(regate.registry, { ...(agentContext ?? {}), allowOnce: [grant] }),
          );
        }
        return finish({ ok: false, error: `${r.error} The user did not allow this address.` });
      } finally {
        pending.delete(request);
        if (pending.size === 0)
          pendingPromptNavigations.get(activeRegistry)?.delete(conversationId);
      }
    })();
  };
  const openWithReservation = whileOpeningView(openOrNavigate);
  ipcMain.handle("omnigent:browser-open-or-navigate", (event, args) => {
    const sender = gateRegistry(event);
    if (sender.error) return { ok: false, error: sender.error };
    const purpose = consumeUserNavigation(event) ? "user" : "agent";
    return openWithReservation(event, args, purpose, sender);
  });

  // Attach the named conversation's view to the host window (detaching the
  // previous active one), or detach everything when conversationId is null.
  ipcMain.handle("omnigent:browser-set-active", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const conversationId = args?.conversationId ?? null;
    const r = g.registry.setActive(conversationId);
    if (r.ok && conversationId !== null) {
      const entry = g.registry.get(conversationId);
      // A tab the user returns to gets keyboard focus back in its page.
      if (args?.focus === true) {
        entry?.view.webContents.focus();
      }
      // Replay the first completed content-width measurement so tabs loaded in the
      // background or surviving an SPA reload restore their fit without waiting for reload.
      if (entry && !entry.agentContext?.revoked) {
        const wc = entry.view.webContents;
        const activeUrl = wc.getURL?.() ?? "";
        if (!activeUrl || activeUrl === "about:blank") {
          firstContentWidths.delete(wc);
        } else {
          const cached = firstContentWidths.get(wc);
          if (cached) {
            senderFor(event)("browser-content-width", { conversationId, width: cached.width });
          }
        }
      }
    }
    return { ok: r.ok, error: r.error };
  });

  // The attached page if it has keyboard focus, so the renderer can tell a click
  // into that page apart from the window losing focus to another app.
  ipcMain.handle("omnigent:browser-focused-view", (event) => {
    const g = gateRegistry(event);
    if (g.error) return null;
    const viewId = g.registry.activeConversationId();
    if (viewId === null) return null;
    try {
      return isBrowserViewFocused(g.registry.get(viewId)) ? viewId : null;
    } catch {
      return null;
    }
  });

  // Hide/show the active view in place while a DOM overlay is open. The native
  // view always paints above the renderer, so z-index can't put a dialog/menu/
  // tooltip over it — the renderer ref-counts open overlays and toggles this.
  ipcMain.handle("omnigent:browser-set-suppressed", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const r = g.registry.setSuppressed(!!args?.suppressed);
    return { ok: r.ok, error: r.error };
  });

  // Intercept embedded-page Ctrl+Tab only while a compatible renderer is
  // subscribed; older server UIs must retain ownership of the shortcut.
  ipcMain.handle("omnigent:browser-set-recent-session-switch-supported", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    return g.registry.setRecentSessionSwitchSupported(!!args?.supported);
  });

  // The app chords a focused page hands to this renderer. Like Ctrl+Tab, none
  // are taken from the page until a renderer that handles them asks.
  ipcMain.handle("omnigent:browser-set-forwarded-chords", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    return g.registry.setForwardedChords(args?.chords);
  });

  // Turn Cmd/Ctrl-clicked page links into new tabs only while a compatible
  // renderer handles `browser-open-tab`; older server UIs keep in-place loads.
  ipcMain.handle("omnigent:browser-set-open-tab-supported", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    return g.registry.setOpenTabSupported(!!args?.supported);
  });

  // A supported renderer can still decline the gesture when no sessions exist.
  ipcMain.handle("omnigent:browser-cancel-recent-session-switch", (event) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    return g.registry.cancelRecentSessionSwitch();
  });

  // Reposition the active conversation's view to freshly-measured bounds.
  ipcMain.handle("omnigent:browser-resize", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const { conversationId, bounds } = args ?? {};
    if (typeof conversationId !== "string" || !conversationId) {
      return { ok: false, error: "conversationId is required" };
    }
    const entry = g.registry.get(conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    if (bounds) entry.boundsController.setRendererBounds(bounds);
    return { ok: true };
  });

  // Capture the conversation's view as a base64 PNG.
  ipcMain.handle("omnigent:browser-screenshot", async (event, args) => {
    const g = await withAgentView(event, args);
    if (g.error) return { ok: false, error: g.error };
    const { entry } = g;
    let page;
    try {
      page = watchAgentPage(event, g, args.conversationId);
      const deadlineAt = args?.deadlineAt;
      const error = await authorizeAgentPage(
        g,
        args.conversationId,
        pageAgentContext(event, entry, args?.opts),
        deadlineAt,
        page.assertCurrentPage,
      );
      if (error) return { ok: false, error };
      const image = await beforeAgentDeadline(
        captureCredentialSafePage(entry.view.webContents, undefined, page.assertCurrentPage),
        deadlineAt,
      );
      page.assertCurrentPage();
      const png = image.toPNG();
      if (image.isEmpty() || png.length === 0) {
        return {
          ok: false,
          noSurface: true,
          error: "browser view is not on screen; nothing to capture",
        };
      }
      const dataUrl = `data:image/png;base64,${png.toString("base64")}`;
      return { ok: true, dataUrl };
    } catch (e) {
      return {
        ok: false,
        error: e && e.message ? e.message : String(e),
        noSurface: g.registry.activeConversationId() !== args.conversationId,
      };
    } finally {
      page?.unwatch();
    }
  });

  // Both transports converge on main-owned scripts and the same sender gate.
  async function performBrowserAction(event, args, legacy = false) {
    const g = await withAgentView(event, args, legacy ? undefined : args?.params);
    if (g.error) return { ok: false, error: g.error };
    const { entry } = g;
    const { conversationId } = args ?? {};
    let page;
    try {
      page = watchAgentPage(event, g, conversationId);
      const { action, params: sent } = legacy ? decodeLegacyBrowserAction(args?.js) : (args ?? {});
      const { deadlineAt, params } = takeAgentDeadline(sent); // the caller's, not the action's
      const getContext = (sourceHostId) => pageAgentContext(event, entry, args?.opts, sourceHostId);
      const sourceHostId = params?.provenance?.sourceHostId;
      const context = getContext(typeof sourceHostId === "string" ? sourceHostId : undefined);
      if (action !== "check_page") {
        const error = await authorizeAgentPage(
          g,
          conversationId,
          context,
          deadlineAt,
          page.assertCurrentPage,
        );
        if (error) return { ok: false, error };
      }
      // The agent browser tools (trusted input, history, selects).
      const agent = await performAgentBrowserAction(
        g.registry,
        entry,
        conversationId,
        action,
        params,
        {
          agentContextFor: getContext,
          deadlineAt,
          assertCurrentPage: page.assertCurrentPage,
        },
      );
      if (agent) return agent;
      if (!legacy && EXTRA_BROWSER_ACTIONS.has(action)) {
        if (action === "upload") {
          const opts = args?.opts;
          if (
            opts?.sessionHostProtocol !== SESSION_HOST_PROTOCOL ||
            typeof opts.sourceHostId !== "string" ||
            !opts.sourceHostId
          ) {
            return {
              ok: false,
              error: "Current session host is required to upload local files",
            };
          }
          const currentContext = getAgentContextForEvent(event, opts);
          if (currentContext?.hostIsThisMachine !== true) {
            return {
              ok: false,
              error: "browser_upload requires the session to run on this desktop machine",
            };
          }
        }
        return await performExtraBrowserAction(entry, g.registry, action, params ?? {}, {
          deadlineAt,
        });
      }
      const js = buildBrowserActionScriptForExecution(action, params);
      page.assertCurrentPage();
      const result = await beforeAgentDeadline(
        entry.view.webContents.executeJavaScript(js, false),
        deadlineAt,
      );
      page.assertCurrentPage();
      return { ok: true, result: typeof result === "string" ? result : JSON.stringify(result) };
    } catch (e) {
      return { ok: false, error: e && e.message ? e.message : String(e) };
    } finally {
      page?.unwatch();
    }
  }
  ipcMain.handle("omnigent:browser-perform-action", (event, args) =>
    performBrowserAction(event, args),
  );
  ipcMain.handle("omnigent:browser-execute", (event, args) =>
    performBrowserAction(event, args, true),
  );

  // Whether a view currently exists for a conversation. Lets a (re)mounting
  // pane re-attach an already-created view without waiting for a create event.
  ipcMain.handle("omnigent:browser-has-view", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { exists: false };
    const { conversationId } = args ?? {};
    const entry = typeof conversationId === "string" ? g.registry.get(conversationId) : null;
    if (!entry) return viewElsewhere(viewGate(event, conversationId, "close"), conversationId);
    const webContents = entry.view.webContents;
    const url = webContents.getURL();
    // A new view has no committed URL while its first navigation is loading.
    const pendingUrl =
      (url === "" || url === "about:blank") &&
      (webContents.isLoadingMainFrame?.() ?? webContents.isLoading?.() ?? false)
        ? entry.lastRequestedUrl
        : undefined;
    const faviconUrl = viewFavicons.get(webContents);
    return {
      exists: true,
      hostIsThisMachine: entry.agentContext?.hostIsThisMachine === true,
      ...(entry.agentContext?.hostIsSshPreview ? { sshPreviewHost: true } : {}),
      ...(entry.agentContext?.hostIsTrustedRemotePreview ? { trustedRemotePreviewHost: true } : {}),
      url,
      title: viewTitle(webContents), // "" once the page is gone
      ...(faviconUrl !== undefined ? { faviconUrl } : {}),
      ...(pendingUrl ? { pendingUrl } : {}),
      ...readNavState(webContents),
    };
  });

  // Destroy the conversation's view (explicit close — unmount only detaches).
  ipcMain.handle("omnigent:browser-close", (event, args) => {
    const g = viewGate(event, args?.conversationId, "close");
    if (g.error) return { ok: false, error: g.error };
    const refused = refuseCloseForEvent(event, args); // an agent's late or superseded close
    if (refused) return refused;
    const { conversationId, reason } = args ?? {};
    const r = g.registry.close(conversationId, reason);
    if (r.ok) {
      for (const request of pendingPromptNavigations.get(g.registry)?.get(conversationId) ?? []) {
        request.cancelled = true;
      }
    }
    return { ok: r.ok, removed: r.removed ?? false };
  });

  // ── Toolbar: history navigation ──────────────────────────────────────────
  // Back / forward / reload. Each returns fresh nav-state so the caller updates
  // button-disabled immediately without waiting for the did-navigate event.

  ipcMain.handle("omnigent:browser-go-back", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const entry = g.registry.get(args?.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    if (goBack(entry.view.webContents)) g.registry.beginAgentNavigation?.(args.conversationId);
    return { ok: true, ...readNavState(entry.view.webContents) };
  });

  ipcMain.handle("omnigent:browser-go-forward", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const entry = g.registry.get(args?.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    if (goForward(entry.view.webContents)) g.registry.beginAgentNavigation?.(args.conversationId);
    return { ok: true, ...readNavState(entry.view.webContents) };
  });

  ipcMain.handle("omnigent:browser-reload", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const entry = g.registry.get(args?.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    try {
      g.registry.beginAgentNavigation?.(args.conversationId);
      entry.view.webContents.reload();
    } catch {
      /* destroyed */
    }
    return { ok: true };
  });

  // ── Toolbar: DevTools toggle ─────────────────────────────────────────────
  // Toggle DevTools docked 'bottom' — it shares the view's bounds, so the
  // syncBounds loop already covers it and Chromium splits page + devtools.
  ipcMain.handle("omnigent:open-browser-devtools", (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const entry = g.registry.get(args?.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    try {
      const wc = entry.view.webContents;
      if (wc.isDevToolsOpened()) {
        wc.closeDevTools();
      } else {
        wc.openDevTools({ mode: "bottom" });
      }
      return { ok: true };
    } catch (e) {
      return { ok: false, error: e && e.message ? e.message : String(e) };
    }
  });

  ipcMain.handle("omnigent:browser-measure-content-width", async (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, width: null };
    const conversationId = args?.conversationId;
    const entry = g.registry.get(conversationId);
    if (!entry || entry.agentContext?.revoked) return { ok: false, width: null };
    const wc = entry.view.webContents;
    const urlBefore = wc.getURL?.() ?? "";
    const contextBefore = entry.agentContext;
    const res = await measureWebContentsContentWidth(wc);
    if (!res.ok) return { ok: false, width: null };
    const entryAfter = g.registry.get(conversationId);
    if (
      entryAfter !== entry ||
      entryAfter.agentContext?.revoked ||
      entryAfter.agentContext !== contextBefore ||
      wc.isDestroyed?.() ||
      (wc.getURL?.() ?? "") !== urlBefore
    ) {
      return { ok: false, width: null };
    }
    firstContentWidths.set(wc, { width: res.width });
    return { ok: true, width: res.width };
  });

  registerDesignToolsIpc({ ipcMain, gateRegistry });

  // ── Design mode (point-and-prompt) ───────────────────────────────────────
  // Enable/disable the in-page picker and signal a submit result back to the
  // popup. Listeners are stored per-entry (and detached by the registry's
  // close()) so a late background-conversation marker can't leak into another UI.

  ipcMain.handle("omnigent:browser-enable-design-mode", async (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const { conversationId } = args ?? {};
    const entry = g.registry.get(conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    try {
      // Fresh per-enable nonce baked into the injected script's marker prefixes.
      const nonce = crypto.randomBytes(16).toString("hex");
      await entry.view.webContents.executeJavaScript(buildDesignModeScript(nonce));
      // Detach prior handlers so toggling on/off doesn't stack listeners.
      detachDesignModeListeners(entry);
      // Shared gesture state: input-event listener stamps the last native press;
      // the console handler requires a recent stamp before honoring a submit.
      const gestureState = { lastGestureAt: 0 };
      const consoleHandler = makeDesignModeConsoleHandler(
        conversationId,
        entry,
        senderFor(event),
        nonce,
        gestureState,
      );
      const webContents = entry.view.webContents;
      const inputHandler = makeDesignModeInputHandler(gestureState, () =>
        agentInputInFlight(webContents),
      );
      entry.designModeListener = consoleHandler;
      entry.designModeInputListener = inputHandler;
      entry.designModeWebContents = entry.view.webContents;
      entry.designModeWebContents.on("console-message", consoleHandler);
      entry.designModeWebContents.on("input-event", inputHandler);
      return { ok: true };
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      if (msg.includes("Object has been destroyed")) return { ok: false, error: "browser closed" };
      return { ok: false, error: msg };
    }
  });

  ipcMain.handle("omnigent:browser-disable-design-mode", async (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    const { conversationId } = args ?? {};
    const entry = g.registry.get(conversationId);
    if (!entry) return { ok: false };
    detachDesignModeListeners(entry);
    try {
      await entry.view.webContents.executeJavaScript(
        "window.__omniDisableDesignMode && window.__omniDisableDesignMode()",
      );
    } catch {
      /* destroyed */
    }
    return { ok: true };
  });

  // ── Import cookies from Google Chrome (macOS) ────────────────────────────
  // Copies one Chrome profile's cookies into this view's existing
  // partition, for every website or only the current site: a metadata-only
  // preview (no Keychain), then the import. A site scope comes from the view's
  // real URL in main and is re-checked before writing.

  const siteForEntry = (entry) => {
    let parsed;
    try {
      parsed = new URL(entry.view.webContents.getURL());
    } catch {
      return { error: "No website is loaded in this tab yet." };
    }
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return { error: "Importing cookies works on http(s) pages only." };
    }
    if (!parsed.hostname) return { error: "This page has no site to import cookies for." };
    return { host: parsed.hostname };
  };

  ipcMain.handle("omnigent:browser-chrome-cookie-preview", async (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    if (platform !== "darwin") {
      return { ok: false, error: CHROME_COOKIE_IMPORT_PLATFORM_ERROR };
    }
    const entry = g.registry.get(args?.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    const site = siteForEntry(entry);
    if (site.error) return { ok: false, error: site.error };
    try {
      const preview = await chromeCookieStore.previewSiteCookies({ host: site.host });
      if (!preview?.ok || typeof chromeCookieStore.previewAllSitesCookies !== "function") {
        return preview;
      }
      // Additive, so a pane that predates "All websites" reads the same site preview.
      const allSites = await chromeCookieStore.previewAllSitesCookies().catch(() => null);
      // A failed lookup leaves the field out: an empty list would claim no website has cookies.
      return allSites?.ok ? { ...preview, allSitesProfiles: allSites.profiles ?? [] } : preview;
    } catch (e) {
      return { ok: false, error: e && e.message ? e.message : String(e) };
    }
  });

  ipcMain.handle("omnigent:browser-chrome-cookie-import", async (event, args) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    if (platform !== "darwin") {
      return { ok: false, error: CHROME_COOKIE_IMPORT_PLATFORM_ERROR };
    }
    const { conversationId, profileId, expectedHost, scope } = args ?? {};
    const entry = g.registry.get(conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    const importError = (e) => {
      const msg = e && e.message ? e.message : String(e);
      if (msg.includes("Object has been destroyed")) return { ok: false, error: "browser closed" };
      return { ok: false, error: msg };
    };
    if (scope === chromeCookieStoreModule.ALL_SITES_SCOPE) {
      // Every website: nothing ties the copy to the tab's current site, so only
      // the profile is validated. The count the user approves is still main's own.
      if (typeof profileId !== "string" || !profileId) {
        return { ok: false, error: "Pick a Chrome profile to import from." };
      }
      if (
        typeof chromeCookieStore.previewAllSitesCookies !== "function" ||
        typeof chromeCookieStore.importAllSitesCookies !== "function"
      ) {
        return { ok: false, error: "That site scope isn't available for this tab." };
      }
      try {
        const preview = await chromeCookieStore.previewAllSitesCookies();
        const profile = (preview?.profiles ?? []).find((candidate) => candidate.id === profileId);
        if (!profile) return { ok: false, error: "That Chrome profile has no cookies to import." };
        const approved = await confirmCookieImport({
          host: "",
          scope: chromeCookieStoreModule.ALL_SITES_SCOPE,
          profileName: profile.name,
          cookieCount: profile.cookieCount,
          persistent: entry.partition?.startsWith("persist:") === true,
          parentWindow: getWindowForEvent(event) ?? null,
        });
        if (!approved) return { ok: false, cancelled: true };
        return await chromeCookieStore.importAllSitesCookies({
          profileId,
          cookiesApi: entry.view.webContents.session.cookies,
        });
      } catch (e) {
        return importError(e);
      }
    }
    const site = siteForEntry(entry);
    if (site.error) return { ok: false, error: site.error };
    // Fall back to the real module only for stores that are pure stubs.
    const normalizeHost = chromeCookieStore.normalizeHost ?? chromeCookieStoreModule.normalizeHost;
    const safeNormalize = (value) => {
      try {
        return normalizeHost(value);
      } catch {
        return null;
      }
    };
    const hostMatches = (value) => {
      const normalized = safeNormalize(value);
      return normalized !== null && normalized === safeNormalize(site.host);
    };
    if (typeof expectedHost !== "string" || !hostMatches(expectedHost)) {
      return {
        ok: false,
        error: "This tab is no longer on that site. Reopen the import dialog to retry.",
      };
    }
    if (typeof profileId !== "string" || !profileId) {
      return { ok: false, error: "Pick a Chrome profile to import from." };
    }
    try {
      // Counts and scope for the confirmation come from main's own preview, so
      // a renderer string can't understate what the user approves.
      const preview = await chromeCookieStore.previewSiteCookies({ host: site.host });
      // Counts, name and scope for the confirmation all come from main's own
      // preview, so refuse before the prompt whenever it can't supply them.
      if (!preview?.ok) {
        return {
          ok: false,
          error: preview?.error || "This page's address isn't a site we can import cookies for.",
        };
      }
      const profile = (preview.profiles ?? []).find((candidate) => candidate.id === profileId);
      if (!profile) {
        return { ok: false, error: "That Chrome profile has no cookies for this site." };
      }
      const requestedScope = safeNormalize(scope) ?? site.host;
      const offered = (profile.scopes ?? []).find((candidate) => candidate.host === requestedScope);
      if (!offered) {
        return { ok: false, error: "That site scope isn't available for this tab." };
      }
      const approved = await confirmCookieImport({
        host: site.host,
        scope: offered.host,
        profileName: profile.name,
        cookieCount: offered.cookieCount,
        persistent: entry.partition?.startsWith("persist:") === true,
        parentWindow: getWindowForEvent(event) ?? null,
      });
      if (!approved) return { ok: false, cancelled: true };
      return await chromeCookieStore.importSiteCookies({
        host: site.host,
        // Normalized and taken from the preview above; the store re-validates
        // it against the page host's own ancestors.
        scope: offered.host,
        profileId,
        cookiesApi: entry.view.webContents.session.cookies,
        // The tab can navigate while the Keychain prompt is up; bail before any
        // cookie is written so the import can't land on the new site.
        beforeWrite: () => {
          const current = siteForEntry(entry);
          return !current.error && hostMatches(current.host);
        },
      });
    } catch (e) {
      return importError(e);
    }
  });

  // Forward a submit's result envelope into the page for green/red feedback.
  // `id` matches the page's submitId so a late callback can't paint over a fresh
  // popup. Fields are defensively coerced before crossing back into the page.
  ipcMain.handle("omnigent:browser-signal-design-result", async (event, payload) => {
    const g = gateRegistry(event);
    if (g.error) return { ok: false, error: g.error };
    if (!payload || typeof payload !== "object") return { ok: false, error: "bad payload" };
    const entry = g.registry.get(payload.conversationId);
    if (!entry) return { ok: false, error: "No browser view" };
    const safe = {
      id: typeof payload.id === "number" ? payload.id : 0,
      ok: !!payload.ok,
      message: typeof payload.message === "string" ? payload.message : "",
    };
    try {
      await entry.view.webContents.executeJavaScript(
        `window.__omniOnDesignResult && window.__omniOnDesignResult(${JSON.stringify(safe)})`,
      );
      return { ok: true };
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      if (msg.includes("Object has been destroyed")) return { ok: false, error: "browser closed" };
      return { ok: false, error: msg };
    }
  });
}

module.exports = {
  registerBrowserIpc,
  // Exported for unit tests (prompt wording + dialog parenting without Electron).
  buildCookieImportPrompt,
  askToImportChromeCookies,
  // Exported for unit tests (drive nav-state / listener logic without Electron).
  attachNavListeners,
  readNavState,
  goBack,
  goForward,
  // Design-mode security surface (nonce-gated console handler + native-gesture
  // tracker), exported so tests can drive the forge/gesture logic directly.
  makeDesignModeConsoleHandler,
  makeDesignModeInputHandler,
  buildDesignModeScript,
  DESIGN_MODE_GESTURE_WINDOW_MS,
};
