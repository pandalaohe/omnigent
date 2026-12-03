"use strict";

// Opt-in desktop window sizing for the right sidebar:
// - New protocol (`fit` / `release`): grows the window inside the display work area so
//   wide content fits alongside the chat's preferred width, and shrinks back to the user's
//   pre-growth `baseWidth` when content narrows or the rail closes.
// - Legacy protocol (`opened` / `closed`): kept intact for older web bundles so version
//   skew never double-grows or breaks existing behavior.

/** settings.json key; only `true` turns the behavior on. */
const WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING = "widen_window_for_right_sidebar";

/** Sidebar/content widths outside this range are not a real report and are ignored. */
const MAX_SIDEBAR_WIDTH = 10000;

/** @typedef {{ x: number, y: number, width: number, height: number }} Rect */
/** @typedef {{ added: number, shiftX: number }} Growth Width added, and the x shift to stay on screen. */
/** @typedef {{ baseWidth: number, shiftX: number }} FitState Pre-growth user width and accumulated x shift. */

/** @param {Record<string, unknown>} settings */
function widenWindowForRightSidebarEnabled(settings) {
  return settings?.[WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING] === true;
}

/** The window `extra` px wider inside `workArea` (moves left, then caps); null if it can't grow. */
function widenedBounds(bounds, workArea, extra) {
  const width = Math.min(bounds.width + extra, Math.max(bounds.width, workArea.width));
  const added = width - bounds.width;
  if (added <= 0) return null;
  const right = workArea.x + workArea.width;
  const x = bounds.x + width > right ? Math.max(workArea.x, right - width) : bounds.x;
  return { bounds: { ...bounds, x, width }, growth: { added, shiftX: x - bounds.x } };
}

/** The window minus its growth (keeping resizes made since), moved back if it moved left. */
function narrowedBounds(bounds, workArea, growth, minWidth) {
  const width = Math.max(minWidth, bounds.width - growth.added);
  if (growth.shiftX === 0) return { ...bounds, width };
  const right = workArea.x + workArea.width;
  const x = Math.max(workArea.x, Math.min(bounds.x - growth.shiftX, right - width));
  return { ...bounds, x, width };
}

/** Maximized and full-screen windows keep their size. */
function canResize(win) {
  return (
    !win.isDestroyed() &&
    win.isResizable() &&
    !win.isMaximized() &&
    !win.isFullScreen() &&
    win.isSimpleFullScreen?.() !== true
  );
}

/** Extract protocol+host+port origin from a URL string, or null when unparseable. */
function safeOrigin(url) {
  if (typeof url !== "string" || !url) return null;
  try {
    const parsed = new URL(url);
    return parsed.origin && parsed.origin !== "null" ? parsed.origin : null;
  } catch {
    return null;
  }
}

/** `workAreaFor(bounds)` gives the work area of the window's display; `animate` is macOS-only. */
function createRightSidebarWindow({
  loadSettings,
  saveSettings,
  workAreaFor,
  animate = false,
  onFitTarget,
}) {
  /** Legacy protocol: what each window grew by for its sidebar, until the sidebar closes. */
  const growths = new WeakMap();
  /** Legacy protocol: bounds to restore a window to whose sidebar closed while maximized/full screen. */
  const pendingCloses = new WeakMap();

  /** Fit protocol: pre-growth user width and accumulated x shift while grown. */
  let fitStates = new WeakMap();
  /** Fit protocol: last request received while maximized, full screen, or not resizable. */
  let pendingFits = new WeakMap();

  function clearLegacy(win) {
    growths.delete(win);
    pendingCloses.delete(win);
  }

  function clearFit(win) {
    fitStates.delete(win);
    pendingFits.delete(win);
  }

  /** A hidden dock can cancel deferred growth while retaining a queued release. */
  function cancelPendingFit(win, growthOnly = false) {
    if (!growthOnly || pendingFits.get(win)?.kind === "fit") pendingFits.delete(win);
  }

  function clearAllFitStates() {
    fitStates = new WeakMap();
    pendingFits = new WeakMap();
  }

  function enabled() {
    return widenWindowForRightSidebarEnabled(loadSettings());
  }

  /** @returns {boolean} false when the setting could not be saved */
  function setEnabled(next) {
    try {
      const others = Object.entries(loadSettings()).filter(
        ([key]) => key !== WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING,
      );
      if (next === true) others.push([WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING, true]);
      saveSettings(Object.fromEntries(others));
      if (next !== true) clearAllFitStates();
      return true;
    } catch (error) {
      console.warn("[omnigent] couldn't save the right sidebar window setting:", error);
      return false;
    }
  }

  /** Legacy: the right sidebar opened, `sidebarWidth` CSS px wide. Returns whether the window grew. */
  function opened(win, sidebarWidth, animateBounds = animate) {
    if (
      typeof sidebarWidth !== "number" ||
      !Number.isFinite(sidebarWidth) ||
      sidebarWidth <= 0 ||
      sidebarWidth > MAX_SIDEBAR_WIDTH
    ) {
      return false;
    }
    clearFit(win);
    pendingCloses.delete(win);
    if (growths.has(win) || !canResize(win) || !enabled()) return false;
    const extra = Math.round(sidebarWidth * win.webContents.getZoomFactor());
    const bounds = win.getBounds();
    const plan = widenedBounds(bounds, workAreaFor(bounds), extra);
    if (!plan) return false;
    growths.set(win, plan.growth);
    win.setBounds(plan.bounds, animate && animateBounds);
    return true;
  }

  /** Legacy: the right sidebar closed. A maximized or full-screen window shrinks once restored. */
  function closed(win, animateBounds = animate) {
    clearFit(win);
    const growth = growths.get(win);
    if (!growth) return false;
    const [minWidth = 0] = win.getMinimumSize();
    if (!canResize(win)) {
      const normal = win.getNormalBounds();
      pendingCloses.set(win, {
        bounds: narrowedBounds(normal, workAreaFor(normal), growth, minWidth),
        animate: animate && animateBounds,
      });
      return false;
    }
    clearLegacy(win);
    const bounds = win.getBounds();
    win.setBounds(
      narrowedBounds(bounds, workAreaFor(bounds), growth, minWidth),
      animate && animateBounds,
    );
    return true;
  }

  /**
   * Fit protocol: ensure the window can hold `needCssPx` of content width inside the
   * current display's work area, growing from `baseWidth` or shrinking back toward it.
   */
  function applyFitBounds(win, nextBounds, chromeWidth, zoom, animateBounds) {
    if (typeof onFitTarget === "function") {
      const safeZoom = zoom > 0 ? zoom : 1;
      const targetInnerCssPx = Math.round(Math.max(0, nextBounds.width - chromeWidth) / safeZoom);
      onFitTarget(win, targetInnerCssPx);
    }
    win.setBounds(nextBounds, animate && animateBounds !== false);
  }

  function fit(win, needCssPx, options = {}) {
    if (
      typeof needCssPx !== "number" ||
      !Number.isFinite(needCssPx) ||
      needCssPx <= 0 ||
      needCssPx > MAX_SIDEBAR_WIDTH
    ) {
      return false;
    }
    clearLegacy(win);
    if (!enabled()) {
      clearFit(win);
      return false;
    }
    if (win.isDestroyed()) {
      clearFit(win);
      return false;
    }
    if (!canResize(win)) {
      pendingFits.set(win, { kind: "fit", need: needCssPx, options });
      return false;
    }
    pendingFits.delete(win);
    const bounds = win.getBounds();
    const workArea = workAreaFor(bounds);
    const contentWidth = win.getContentBounds?.().width ?? bounds.width;
    const chromeWidth = Math.max(0, bounds.width - contentWidth);
    const zoom = win.webContents?.getZoomFactor?.() ?? 1;
    const [minWidth = 0] = win.getMinimumSize?.() ?? [0];
    const targetWidth = Math.max(
      minWidth,
      Math.min(Math.round(needCssPx * zoom) + chromeWidth, workArea.width),
    );

    const state = fitStates.get(win);
    if (!state) {
      if (targetWidth <= bounds.width) return false;
      const plan = widenedBounds(bounds, workArea, targetWidth - bounds.width);
      if (!plan) return false;
      fitStates.set(win, { baseWidth: bounds.width, shiftX: plan.growth.shiftX });
      applyFitBounds(win, plan.bounds, chromeWidth, zoom, options.animate);
      return true;
    }

    const desiredWidth =
      options.growOnly === true ? targetWidth : Math.max(state.baseWidth, targetWidth);
    if (desiredWidth > bounds.width) {
      const plan = widenedBounds(bounds, workArea, desiredWidth - bounds.width);
      if (!plan) return false;
      fitStates.set(win, {
        baseWidth: state.baseWidth,
        shiftX: state.shiftX + plan.growth.shiftX,
      });
      applyFitBounds(win, plan.bounds, chromeWidth, zoom, options.animate);
      return true;
    }

    if (options.growOnly === true) return false;
    if (desiredWidth < bounds.width) {
      const right = workArea.x + workArea.width;
      if (desiredWidth <= state.baseWidth) {
        const nextX =
          state.shiftX === 0
            ? bounds.x
            : Math.max(workArea.x, Math.min(bounds.x - state.shiftX, right - desiredWidth));
        clearFit(win);
        applyFitBounds(
          win,
          { ...bounds, x: nextX, width: desiredWidth },
          chromeWidth,
          zoom,
          options.animate,
        );
        return true;
      }
      let nextX = bounds.x;
      let nextShiftX = state.shiftX;
      if (state.shiftX < 0) {
        const unshift = Math.min(-state.shiftX, bounds.width - desiredWidth);
        nextX = Math.max(workArea.x, Math.min(bounds.x + unshift, right - desiredWidth));
        nextShiftX = state.shiftX + (nextX - bounds.x);
      }
      fitStates.set(win, { baseWidth: state.baseWidth, shiftX: nextShiftX });
      applyFitBounds(
        win,
        { ...bounds, x: nextX, width: desiredWidth },
        chromeWidth,
        zoom,
        options.animate,
      );
      return true;
    }

    if (desiredWidth <= state.baseWidth) clearFit(win);
    return false;
  }

  /** Fit protocol: return a grown window to its pre-growth `baseWidth` (or defer until restored). */
  function release(win, animateBounds = animate) {
    clearLegacy(win);
    if (win.isDestroyed()) {
      clearFit(win);
      return false;
    }
    const state = fitStates.get(win);
    if (!canResize(win)) {
      if (state) {
        pendingFits.set(win, { kind: "release", animate: animateBounds });
      } else {
        clearFit(win);
      }
      return false;
    }
    pendingFits.delete(win);
    if (!state) {
      return false;
    }
    const [minWidth = 0] = win.getMinimumSize?.() ?? [0];
    const bounds = win.getBounds();
    const workArea = workAreaFor(bounds);
    const width = Math.max(minWidth, state.baseWidth);
    const right = workArea.x + workArea.width;
    const x =
      state.shiftX === 0
        ? bounds.x
        : Math.max(workArea.x, Math.min(bounds.x - state.shiftX, right - width));
    clearFit(win);
    win.setBounds({ ...bounds, x, width }, animate && animateBounds);
    return true;
  }

  /** The window may have left full screen or maximize; applies any deferred close/fit/release. */
  function restored(win) {
    const legacyTarget = pendingCloses.get(win);
    if (legacyTarget) {
      if (!canResize(win)) return false;
      clearLegacy(win);
      win.setBounds(legacyTarget.bounds, legacyTarget.animate);
      return true;
    }
    const pendingFit = pendingFits.get(win);
    if (!pendingFit || !canResize(win)) return false;
    pendingFits.delete(win);
    if (pendingFit.kind === "release") return release(win, pendingFit.animate);
    return fit(win, pendingFit.need, pendingFit.options);
  }

  /** Bounds to persist on move/resize/quit: unwinds temporary fit growth to the user's base size. */
  function savedBoundsFor(win) {
    const normal = win.getNormalBounds();
    const maximized = win.isMaximized();
    const state = fitStates.get(win);
    if (!state) return { ...normal, maximized };
    const [minWidth = 0] = win.getMinimumSize?.() ?? [0];
    const workArea = workAreaFor(normal);
    const width = Math.max(minWidth, state.baseWidth);
    const right = workArea.x + workArea.width;
    const x =
      state.shiftX === 0
        ? normal.x
        : Math.max(workArea.x, Math.min(normal.x - state.shiftX, right - width));
    return { ...normal, x, width, maximized };
  }

  /** Same-origin main-frame navigation keeps fit growth so the reloaded page can re-request; other origins drop it. */
  function onMainFrameNavigation(win, nextUrl, serverUrl) {
    const serverOrigin = safeOrigin(serverUrl);
    const nextOrigin = safeOrigin(nextUrl);
    if (serverOrigin && nextOrigin === serverOrigin) {
      clearLegacy(win);
      return;
    }
    forget(win);
  }

  /** Drops all growth state for a window (e.g. renderer crash or leaving the server origin). */
  function forget(win) {
    clearLegacy(win);
    clearFit(win);
  }

  return {
    enabled,
    setEnabled,
    opened,
    closed,
    fit,
    cancelPendingFit,
    release,
    restored,
    savedBoundsFor,
    onMainFrameNavigation,
    forget,
  };
}

module.exports = {
  WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING,
  createRightSidebarWindow,
  narrowedBounds,
  widenWindowForRightSidebarEnabled,
  widenedBounds,
};
