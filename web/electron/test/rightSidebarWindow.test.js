const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING,
  createRightSidebarWindow,
  narrowedBounds,
  widenedBounds,
} = require("../src/rightSidebarWindow");

const WORK_AREA = { x: 0, y: 25, width: 1920, height: 1055 };

function fakeWindow({
  bounds = { x: 100, y: 50, width: 800, height: 700 },
  chromeWidth = 0,
  minWidth = 720,
  zoom = 1,
  maximized = false,
  fullScreen = false,
  resizable = true,
} = {}) {
  const state = { bounds: { ...bounds }, maximized, fullScreen, resizable, setBounds: [] };
  const win = {
    state,
    isDestroyed: () => false,
    isResizable: () => state.resizable,
    isMaximized: () => state.maximized,
    isFullScreen: () => state.fullScreen,
    isSimpleFullScreen: () => false,
    // Maximized and full-screen windows cover the work area; the normal bounds are kept apart.
    getBounds: () => ({ ...(state.maximized || state.fullScreen ? WORK_AREA : state.bounds) }),
    getContentBounds: () => {
      const b = state.maximized || state.fullScreen ? WORK_AREA : state.bounds;
      return { ...b, width: Math.max(0, b.width - chromeWidth) };
    },
    getNormalBounds: () => ({ ...state.bounds }),
    getMinimumSize: () => [minWidth, 600],
    setBounds: (next, animate) => {
      state.setBounds.push({ bounds: { ...next }, animate });
      state.bounds = { ...next };
    },
    webContents: { getZoomFactor: () => zoom },
  };
  return win;
}

function harness({
  enabled = true,
  saveFails = false,
  workArea = WORK_AREA,
  animate = false,
} = {}) {
  let stored = enabled ? { [WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING]: true } : {};
  const controller = createRightSidebarWindow({
    loadSettings: () => ({ ...stored }),
    saveSettings: (next) => {
      if (saveFails) throw new Error("EACCES: permission denied");
      stored = { ...next };
    },
    workAreaFor: () => workArea,
    animate,
  });
  return { controller, settings: () => stored };
}

it("preserves a manually enlarged window on grow-only requests and honors instant native fit", () => {
  const { controller } = harness({ animate: true, workArea: { ...WORK_AREA, width: 2400 } });
  const win = fakeWindow({ bounds: { x: 100, y: 50, width: 1400, height: 700 } });
  assert.equal(controller.fit(win, 1443, { growOnly: true, animate: false }), true);
  assert.equal(win.state.setBounds[0].animate, false);
  win.state.bounds.width = 2000;
  assert.equal(controller.fit(win, 1923, { growOnly: true }), false);
  assert.equal(win.state.bounds.width, 2000);
  win.state.bounds.width = 1250;
  assert.equal(controller.fit(win, 1300, { growOnly: true }), true);
  assert.equal(win.state.bounds.width, 1300);
});

it("keeps fit options through maximized deferral and cancels a pending fit on release", () => {
  const { controller } = harness({ animate: true });
  const win = fakeWindow({ maximized: true });
  assert.equal(controller.fit(win, 1200, { growOnly: true, animate: false }), false);
  win.state.maximized = false;
  assert.equal(controller.restored(win), true);
  assert.equal(win.state.setBounds[0].animate, false);

  const other = fakeWindow({ maximized: true });
  controller.fit(other, 1200, { growOnly: true });
  controller.release(other);
  other.state.maximized = false;
  assert.equal(controller.restored(other), false);
  assert.deepEqual(other.state.setBounds, []);

  const alreadyFits = fakeWindow({ maximized: true });
  controller.fit(alreadyFits, 1200, { growOnly: true });
  controller.cancelPendingFit(alreadyFits);
  alreadyFits.state.maximized = false;
  assert.equal(controller.restored(alreadyFits), false);
  assert.deepEqual(alreadyFits.state.setBounds, []);
});

it("cancels deferred growth without discarding an already queued release", () => {
  const { controller } = harness();
  const win = fakeWindow({ bounds: { x: 100, y: 50, width: 1400, height: 700 } });
  controller.fit(win, 1443, { growOnly: true });
  win.state.maximized = true;
  controller.release(win);
  controller.cancelPendingFit(win, true);
  win.state.maximized = false;
  assert.equal(controller.restored(win), true);
  assert.equal(win.state.bounds.width, 1400);
  assert.equal(controller.release(win), false);
});

describe("widenedBounds", () => {
  it("adds the width on the right when the screen has room", () => {
    assert.deepEqual(widenedBounds({ x: 100, y: 50, width: 800, height: 700 }, WORK_AREA, 500), {
      bounds: { x: 100, y: 50, width: 1300, height: 700 },
      growth: { added: 500, shiftX: 0 },
    });
  });

  it("moves the window left when its right edge would pass the screen's", () => {
    assert.deepEqual(widenedBounds({ x: 1000, y: 50, width: 800, height: 700 }, WORK_AREA, 500), {
      bounds: { x: 620, y: 50, width: 1300, height: 700 },
      growth: { added: 500, shiftX: -380 },
    });
  });

  it("caps the width at the work area", () => {
    assert.deepEqual(widenedBounds({ x: 300, y: 50, width: 1600, height: 700 }, WORK_AREA, 500), {
      bounds: { x: 0, y: 50, width: 1920, height: 700 },
      growth: { added: 320, shiftX: -300 },
    });
  });

  it("returns null when the window already fills the work area", () => {
    assert.equal(widenedBounds({ x: 0, y: 50, width: 1920, height: 700 }, WORK_AREA, 500), null);
  });
});

describe("narrowedBounds", () => {
  it("takes the added width off and keeps a resize made meanwhile", () => {
    const growth = { added: 500, shiftX: 0 };
    assert.deepEqual(
      narrowedBounds({ x: 100, y: 50, width: 1400, height: 700 }, WORK_AREA, growth, 720),
      {
        x: 100,
        y: 50,
        width: 900,
        height: 700,
      },
    );
  });

  it("moves a window that moved left to make room back", () => {
    const growth = { added: 500, shiftX: -380 };
    assert.deepEqual(
      narrowedBounds({ x: 620, y: 50, width: 1300, height: 700 }, WORK_AREA, growth, 720),
      {
        x: 1000,
        y: 50,
        width: 800,
        height: 700,
      },
    );
  });

  it("never goes below the window's minimum width", () => {
    const growth = { added: 500, shiftX: 0 };
    assert.equal(
      narrowedBounds({ x: 100, y: 50, width: 900, height: 700 }, WORK_AREA, growth, 720).width,
      720,
    );
  });
});

describe("createRightSidebarWindow", () => {
  it("is off by default and saves the setting", () => {
    const { controller, settings } = harness({ enabled: false });
    assert.equal(controller.enabled(), false);
    assert.equal(controller.setEnabled(true), true);
    assert.equal(controller.enabled(), true);
    assert.equal(settings()[WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING], true);
    assert.equal(controller.setEnabled(false), true);
    assert.equal(WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING in settings(), false);
  });

  it("reports a save failure", () => {
    const { controller } = harness({ enabled: false, saveFails: true });
    assert.equal(controller.setEnabled(true), false);
    assert.equal(controller.enabled(), false);
  });

  it("leaves the window alone while the setting is off", () => {
    const { controller } = harness({ enabled: false });
    const win = fakeWindow();
    assert.equal(controller.opened(win, 500), false);
    assert.equal(controller.closed(win), false);
    assert.deepEqual(win.state.setBounds, []);
  });

  it("widens by the sidebar width on open and shrinks back on close", () => {
    const { controller } = harness();
    const win = fakeWindow();
    assert.equal(controller.opened(win, 500), true);
    assert.deepEqual(win.getBounds(), { x: 100, y: 50, width: 1300, height: 700 });
    assert.equal(controller.closed(win), true);
    assert.deepEqual(win.getBounds(), { x: 100, y: 50, width: 800, height: 700 });
    // Only a window that grew shrinks.
    assert.equal(controller.closed(win), false);
  });

  it("converts the page's CSS width with the window's zoom", () => {
    const { controller } = harness();
    const win = fakeWindow({ zoom: 1.25 });
    controller.opened(win, 400);
    assert.equal(win.getBounds().width, 1300);
  });

  it("still shrinks by the added width after the user resized the open window", () => {
    const { controller } = harness();
    const win = fakeWindow();
    controller.opened(win, 500);
    win.state.bounds.width = 1450;
    controller.closed(win);
    assert.equal(win.getBounds().width, 950);
  });

  it("doesn't grow twice for a sidebar that is already open", () => {
    const { controller } = harness();
    const win = fakeWindow();
    controller.opened(win, 500);
    assert.equal(controller.opened(win, 500), false);
    assert.equal(win.getBounds().width, 1300);
  });

  it("keeps a maximized or full-screen window's size", () => {
    const { controller } = harness();
    for (const flags of [{ maximized: true }, { fullScreen: true }]) {
      const win = fakeWindow(flags);
      assert.equal(controller.opened(win, 500), false);
      assert.deepEqual(win.state.setBounds, []);
    }
  });

  it("shrinks a window whose sidebar closed in full screen or maximized once it's restored", () => {
    const { controller } = harness();
    for (const flag of ["fullScreen", "maximized"]) {
      const win = fakeWindow();
      controller.opened(win, 500);
      win.state[flag] = true;
      assert.equal(controller.closed(win), false);
      assert.equal(controller.restored(win), false);
      win.state[flag] = false;
      assert.equal(controller.restored(win), true);
      assert.equal(win.getBounds().width, 800);
      // Only once: later restores and closes leave the window alone.
      assert.equal(controller.restored(win), false);
      assert.equal(controller.closed(win), false);
      assert.equal(win.getBounds().width, 800);
    }
  });

  it("keeps the growth when the sidebar reopens before the window is restored", () => {
    const { controller } = harness();
    const win = fakeWindow();
    controller.opened(win, 500);
    win.state.fullScreen = true;
    controller.closed(win);
    assert.equal(controller.opened(win, 500), false);
    win.state.fullScreen = false;
    assert.equal(controller.restored(win), false);
    assert.equal(win.getBounds().width, 1300);
    assert.equal(controller.closed(win), true);
    assert.equal(win.getBounds().width, 800);
  });

  it("restores a widened window that filled the work area to its normal bounds", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 0, y: 25, width: 1420, height: 1055 } });
    controller.opened(win, 500);
    assert.deepEqual(win.getBounds(), WORK_AREA);
    win.state.maximized = true;
    controller.closed(win);
    win.state.maximized = false;
    assert.equal(controller.restored(win), true);
    assert.deepEqual(win.getBounds(), { x: 0, y: 25, width: 1420, height: 1055 });
  });

  it("forgets growth so a new page or session uses the current width as its baseline", () => {
    const { controller } = harness();
    for (const fullScreenClose of [false, true]) {
      const win = fakeWindow();
      controller.opened(win, 500);
      if (fullScreenClose) {
        win.state.fullScreen = true;
        controller.closed(win);
        win.state.fullScreen = false;
      }
      controller.forget(win);
      assert.equal(controller.restored(win), false);
      assert.equal(controller.closed(win), false);
      assert.equal(win.getBounds().width, 1300);
      // The new page's first open widens the window again.
      assert.equal(controller.opened(win, 500), true);
      assert.equal(win.getBounds().width, 1800);
      assert.equal(controller.closed(win), true);
      assert.equal(win.getBounds().width, 1300);
    }
  });

  it("ignores restores while the sidebar is open", () => {
    const { controller } = harness();
    const win = fakeWindow();
    controller.opened(win, 500);
    assert.equal(controller.restored(win), false);
    assert.equal(win.getBounds().width, 1300);
  });

  it("ignores widths that aren't a sidebar's", () => {
    const { controller } = harness();
    const win = fakeWindow();
    for (const width of [0, -10, Number.NaN, Number.POSITIVE_INFINITY, 20000, "500"]) {
      assert.equal(controller.opened(win, width), false);
    }
    assert.deepEqual(win.state.setBounds, []);
  });

  it("keeps working when the setting turns off while the window is wide", () => {
    const { controller } = harness();
    const win = fakeWindow();
    controller.opened(win, 500);
    controller.setEnabled(false);
    assert.equal(controller.closed(win), true);
    assert.equal(win.getBounds().width, 800);
  });
});

describe("createRightSidebarWindow fit/release protocol", () => {
  it("grows inside the work area, moves left at the right edge, caps at work area, and shrinks back to baseWidth", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 1000, y: 50, width: 800, height: 700 }, minWidth: 480 });

    // Grow to 1300: x moves left from 1000 to 620 (shiftX = -380).
    assert.equal(controller.fit(win, 1300), true);
    assert.deepEqual(win.getBounds(), { x: 620, y: 50, width: 1300, height: 700 });

    // Grow further past work area -> caps at 1920, x = 0.
    assert.equal(controller.fit(win, 2400), true);
    assert.deepEqual(win.getBounds(), { x: 0, y: 50, width: 1920, height: 700 });

    // Shrink partially to 1100: still grown above baseWidth 800.
    assert.equal(controller.fit(win, 1100), true);
    assert.equal(win.getBounds().width, 1100);

    // Shrink below baseWidth -> returns to exact baseWidth 800 and original x 1000, drops growth.
    assert.equal(controller.fit(win, 600), true);
    assert.deepEqual(win.getBounds(), { x: 1000, y: 50, width: 800, height: 700 });
    assert.equal(controller.release(win), false);
  });

  it("clamps shiftX when the user moved a grown window onto another display before shrinking", () => {
    let activeWorkArea = WORK_AREA;
    let stored = { [WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING]: true };
    const controller = createRightSidebarWindow({
      loadSettings: () => ({ ...stored }),
      saveSettings: (next) => {
        stored = { ...next };
      },
      workAreaFor: () => activeWorkArea,
    });
    const win = fakeWindow({ bounds: { x: 1000, y: 50, width: 800, height: 700 }, minWidth: 480 });
    assert.equal(controller.fit(win, 1400), true);
    assert.deepEqual(win.getBounds(), { x: 520, y: 50, width: 1400, height: 700 });

    // User moves window to second display (x: 1920..3360).
    activeWorkArea = { x: 1920, y: 0, width: 1440, height: 900 };
    win.state.bounds.x = 1960;
    assert.equal(controller.release(win), true);
    assert.equal(win.getBounds().width, 800);
    assert.ok(win.getBounds().x >= 1920 && win.getBounds().x + 800 <= 3360);
  });

  it("applies zoom and window frame chrome width, and never shrinks below minWidth (480)", () => {
    const { controller } = harness();
    const win = fakeWindow({
      bounds: { x: 100, y: 50, width: 800, height: 700 },
      chromeWidth: 16,
      minWidth: 480,
      zoom: 1.25,
    });
    // need 1000 * 1.25 + 16 chrome = 1266.
    assert.equal(controller.fit(win, 1000), true);
    assert.equal(win.getBounds().width, 1266);

    // Narrow base below minWidth still clamps to minWidth 480 on release.
    const narrowWin = fakeWindow({
      bounds: { x: 100, y: 50, width: 400, height: 700 },
      minWidth: 480,
    });
    assert.equal(controller.fit(narrowWin, 900), true);
    assert.equal(controller.release(narrowWin), true);
    assert.equal(narrowWin.getBounds().width, 480);
  });

  it("defers fit and release while maximized or full screen and applies them when restored", () => {
    const { controller } = harness();
    for (const flag of ["maximized", "fullScreen"]) {
      const win = fakeWindow({ bounds: { x: 100, y: 50, width: 900, height: 700 }, minWidth: 480 });
      win.state[flag] = true;
      assert.equal(controller.fit(win, 1400), false);
      assert.equal(win.state.setBounds.length, 0);
      win.state[flag] = false;
      assert.equal(controller.restored(win), true);
      assert.equal(win.getBounds().width, 1400);

      // Now maximize again, release, and restore -> returns to baseWidth 900.
      win.state[flag] = true;
      assert.equal(controller.release(win), false);
      win.state[flag] = false;
      assert.equal(controller.restored(win), true);
      assert.equal(win.getBounds().width, 900);
    }
  });

  it("returns a hand-resized grown window to its pre-growth baseWidth (F4)", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 100, y: 50, width: 900, height: 700 }, minWidth: 480 });
    assert.equal(controller.fit(win, 1500), true);
    assert.equal(win.getBounds().width, 1500);
    // User hand-resizes the grown window wider to 1650.
    win.state.bounds.width = 1650;
    // Closing wide content (release) still returns to 900.
    assert.equal(controller.release(win), true);
    assert.equal(win.getBounds().width, 900);
  });

  it("drops fit growth without resizing when setting turns off", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 100, y: 50, width: 900, height: 700 }, minWidth: 480 });
    assert.equal(controller.fit(win, 1400), true);
    assert.equal(win.getBounds().width, 1400);
    assert.equal(controller.setEnabled(false), true);
    assert.equal(controller.release(win), false);
    assert.equal(win.getBounds().width, 1400);
  });

  it("saves pre-growth base bounds on quit while grown", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 1000, y: 50, width: 800, height: 700 }, minWidth: 480 });
    assert.equal(controller.fit(win, 1300), true);
    assert.deepEqual(win.getBounds(), { x: 620, y: 50, width: 1300, height: 700 });
    assert.deepEqual(controller.savedBoundsFor(win), {
      x: 1000,
      y: 50,
      width: 800,
      height: 700,
      maximized: false,
    });
  });

  it("keeps fit growth on same-origin navigation and drops it when leaving the server origin", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 100, y: 50, width: 900, height: 700 }, minWidth: 480 });
    assert.equal(controller.fit(win, 1400), true);

    controller.onMainFrameNavigation(win, "http://127.0.0.1:6767/c/other", "http://127.0.0.1:6767");
    assert.equal(controller.savedBoundsFor(win).width, 900);

    controller.onMainFrameNavigation(win, "https://sso.example.com/login", "http://127.0.0.1:6767");
    assert.equal(controller.release(win), false);
    assert.equal(win.getBounds().width, 1400);
    assert.equal(controller.savedBoundsFor(win).width, 1400);
  });

  it("clears legacy growth before applying fit/release so protocol switching never double-grows", () => {
    const { controller } = harness();
    const win = fakeWindow({ bounds: { x: 100, y: 50, width: 800, height: 700 }, minWidth: 480 });
    assert.equal(controller.opened(win, 400), true);
    assert.equal(win.getBounds().width, 1200);
    // Switching to fit clears legacy growth; target 1200 does not double-grow.
    assert.equal(controller.fit(win, 1200), false);
    assert.equal(win.getBounds().width, 1200);
    assert.equal(controller.closed(win), false);
  });

  it("reports expected inner CSS target width before calling setBounds on fit", () => {
    const targets = [];
    let stored = { [WIDEN_WINDOW_FOR_RIGHT_SIDEBAR_SETTING]: true };
    const controller = createRightSidebarWindow({
      loadSettings: () => ({ ...stored }),
      saveSettings: (next) => {
        stored = { ...next };
      },
      workAreaFor: () => WORK_AREA,
      onFitTarget: (win, innerCssPx) =>
        targets.push({ win, innerCssPx, boundsBefore: win.getBounds() }),
    });
    const win = fakeWindow({
      bounds: { x: 100, y: 50, width: 920, height: 700 },
      chromeWidth: 20,
      zoom: 1.25,
      minWidth: 480,
    });
    // needCssPx = 1200, zoom = 1.25, chrome = 20 -> outer = 1520, inner CSS = (1520 - 20) / 1.25 = 1200.
    assert.equal(controller.fit(win, 1200), true);
    assert.equal(targets.length, 1);
    assert.equal(targets[0].innerCssPx, 1200);
    assert.equal(targets[0].boundsBefore.width, 920);
    // Re-sending the same need returns false and emits no duplicate fit target.
    assert.equal(controller.fit(win, 1200), false);
    assert.equal(targets.length, 1);
  });
});
