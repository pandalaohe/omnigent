"use strict";

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { describe, it } = require("node:test");
const { JSDOM } = require("jsdom");
const { buildBrowserActionScript } = require("../src/browserActionScript.mjs");
const {
  cleanupExtraActionState,
  isBlockedUploadPath,
  parseKeyCombo,
  performExtraBrowserAction,
  resolveViewportSpec,
  validateUploadPaths,
} = require("../src/browserExtraActions");

function makeFakeDebugger({ onCommand } = {}) {
  const emitter = new EventEmitter();
  let attached = false;
  const commands = [];
  const dbg = {
    attachCalls: 0,
    detachCalls: 0,
    commands,
    isAttached: () => attached,
    attach: () => {
      attached = true;
      dbg.attachCalls += 1;
    },
    detach: () => {
      attached = false;
      dbg.detachCalls += 1;
      emitter.emit("detach");
    },
    on: (ev, fn) => emitter.on(ev, fn),
    removeListener: (ev, fn) => emitter.removeListener(ev, fn),
    emit: (ev, ...args) => emitter.emit(ev, ...args),
    sendCommand: async (method, params) => {
      commands.push({ method, params });
      if (onCommand) return onCommand(method, params);
      return {};
    },
  };
  return dbg;
}

function makeDomEntry(html, { url = "https://example.com/app", debuggerStub } = {}) {
  const dom = new JSDOM(html, { url, runScripts: "outside-only" });
  const { window } = dom;
  const setLayoutVisible = (el, visible = true) => {
    el.getBoundingClientRect = () =>
      visible ? { width: 120, height: 32 } : { width: 0, height: 0 };
    el.scrollIntoView = () => {};
  };
  for (const el of window.document.querySelectorAll("*")) setLayoutVisible(el, true);
  let currentUrl = url;
  const dbg = debuggerStub ?? makeFakeDebugger();
  const entry = {
    conversationId: "conv_extra",
    agentContext: null,
    viewportOverride: null,
    view: {
      webContents: {
        debugger: dbg,
        isDestroyed: () => false,
        getURL: () => currentUrl,
        getTitle: () => window.document.title || "Test Page",
        executeJavaScript: async (code) => window.eval(code),
      },
    },
  };
  const registry = {
    viewportCalls: [],
    setViewportOverride: (conversationId, spec) => {
      registry.viewportCalls.push({ conversationId, spec });
      entry.viewportOverride = spec;
      return { ok: true };
    },
  };
  return {
    dom,
    window,
    entry,
    registry,
    dbg,
    setUrl: (next) => {
      currentUrl = next;
    },
    setLayoutVisible,
    close: () => {
      cleanupExtraActionState(entry);
      dom.window.close();
    },
  };
}

describe("browserExtraActions — wait_for", () => {
  it("waits for a selector and visible text to appear, skipping hidden and credential fields", async () => {
    const ctx = makeDomEntry(
      `<!doctype html><title>Demo</title>
       <input type="password" value="top-secret-token" name="password">
       <div id="box" style="display:none">Pending</div>`,
    );
    try {
      let tick = 0;
      const box = ctx.window.document.getElementById("box");
      const result = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "wait_for",
        { selector: "#box", text: "Ready", state: "visible", timeout_ms: 1000 },
        {
          now: () => tick * 50,
          sleep: async () => {
            tick += 1;
            if (tick === 2) {
              box.style.display = "block";
              box.textContent = "Ready now";
            }
          },
        },
      );
      assert.equal(result.ok, true);
      const parsed = JSON.parse(result.result);
      assert.equal(parsed.matched, true);
      assert.equal(parsed.url, "https://example.com/app");
      assert.equal(parsed.title, "Demo");

      // Credential field values must never match text waits.
      let credTick = 0;
      const secretWait = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "wait_for",
        { text: "top-secret-token", state: "attached", timeout_ms: 200 },
        {
          now: () => credTick * 100,
          sleep: async () => {
            credTick += 1;
          },
        },
      );
      assert.equal(secretWait.ok, false);
      assert.match(secretWait.error, /Timed out/);
    } finally {
      ctx.close();
    }
  });

  it("supports hidden state, url-only waits across navigation, and fast-fails invalid selectors", async () => {
    const ctx = makeDomEntry('<div id="spinner">Loading</div>');
    try {
      let tick = 0;
      const spinner = ctx.window.document.getElementById("spinner");
      const hiddenRes = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "wait_for",
        { selector: "#spinner", state: "hidden", timeout_ms: 500 },
        {
          now: () => tick * 50,
          sleep: async () => {
            tick += 1;
            if (tick === 1) spinner.remove();
          },
        },
      );
      assert.equal(hiddenRes.ok, true);

      let urlTick = 0;
      const urlRes = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "wait_for",
        { url: "/dashboard", timeout_ms: 500 },
        {
          now: () => urlTick * 50,
          sleep: async () => {
            urlTick += 1;
            if (urlTick === 2) ctx.setUrl("https://example.com/dashboard");
          },
        },
      );
      assert.equal(urlRes.ok, true);
      assert.equal(JSON.parse(urlRes.result).url, "https://example.com/dashboard");

      const invalid = await performExtraBrowserAction(ctx.entry, ctx.registry, "wait_for", {
        selector: ":::invalid",
        timeout_ms: 500,
      });
      assert.equal(invalid.ok, false);
      assert.match(invalid.error, /invalid selector/);
    } finally {
      ctx.close();
    }
  });

  it("excludes credential fields from selector matching, blocks value-attribute selectors, and bounds hung renderer calls", async () => {
    const ctx = makeDomEntry('<input id="pw" type="password" value="s3cr3t">');
    try {
      const valueSelector = await performExtraBrowserAction(ctx.entry, ctx.registry, "wait_for", {
        selector: 'input[value^="s"]',
        timeout_ms: 200,
      });
      assert.equal(valueSelector.ok, false);
      assert.match(valueSelector.error, /protected value or credential/);

      for (const blockedSelector of [
        'input[\\76 alue^="s"]',
        'form:has(input[type="password"])',
        'input[*|value^="s"]',
      ]) {
        // oxlint-disable-next-line no-await-in-loop -- independent blocked selector checks
        const blocked = await performExtraBrowserAction(ctx.entry, ctx.registry, "wait_for", {
          selector: blockedSelector,
          timeout_ms: 200,
        });
        assert.equal(blocked.ok, false, blockedSelector);
        assert.match(blocked.error, /protected value or credential/);
      }

      let credTick = 0;
      const pwSelector = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "wait_for",
        { selector: "#pw", state: "attached", timeout_ms: 150 },
        {
          now: () => credTick * 100,
          sleep: async () => {
            credTick += 1;
          },
        },
      );
      assert.equal(pwSelector.ok, false);
      assert.match(pwSelector.error, /Timed out/);

      // A stalled executeJavaScript (e.g. blocked by modal) must not outlive timeout_ms.
      ctx.entry.view.webContents.executeJavaScript = () => new Promise(() => {});
      const started = Date.now();
      const hung = await performExtraBrowserAction(ctx.entry, ctx.registry, "wait_for", {
        selector: "#never",
        timeout_ms: 120,
      });
      assert.equal(hung.ok, false);
      assert.match(hung.error, /Timed out after 120ms/);
      assert.ok(Date.now() - started < 1000, "wait_for must return promptly on deadline");
    } finally {
      ctx.close();
    }
  });
});

describe("browserExtraActions — dialog", () => {
  it("pre-arms next dialog, auto-handles it on opening, and reports status", async () => {
    const ctx = makeDomEntry("<div>Hi</div>");
    try {
      const armed = await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", {
        action: "accept",
        prompt_text: "Alice",
      });
      assert.equal(armed.ok, true);
      assert.deepEqual(JSON.parse(armed.result), {
        armed: true,
        action: "accept",
        prompt_text: "Alice",
      });
      assert.equal(ctx.dbg.isAttached(), true);
      assert.equal(ctx.dbg.commands[0].method, "Page.enable");

      // Simulate Chromium opening a prompt dialog.
      ctx.dbg.emit("message", {}, "Page.javascriptDialogOpening", {
        type: "prompt",
        message: "Your name?",
        defaultPrompt: "",
        url: "https://example.com/app",
      });
      await new Promise((r) => {
        setImmediate(r);
      });

      const handleCmd = ctx.dbg.commands.find((c) => c.method === "Page.handleJavaScriptDialog");
      assert.deepEqual(handleCmd, {
        method: "Page.handleJavaScriptDialog",
        params: { accept: true, promptText: "Alice" },
      });
      assert.equal(ctx.dbg.isAttached(), false, "detaches once armed dialog resolves");

      const status = await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", {
        action: "status",
      });
      assert.equal(status.ok, true);
      const parsedStatus = JSON.parse(status.result);
      assert.equal(parsedStatus.open, null);
      assert.equal(parsedStatus.armed, null);
      assert.equal(parsedStatus.last_handled.message, "Your name?");
      assert.equal(parsedStatus.last_handled.prompt_text, "Alice");
    } finally {
      ctx.close();
    }
  });

  it("immediately dismisses an already-open dialog", async () => {
    const ctx = makeDomEntry("<div>Hi</div>");
    try {
      // Pin theme first so Page.enable stays attached and captures an unarmed dialog.
      await performExtraBrowserAction(ctx.entry, ctx.registry, "set_theme", { theme: "dark" });
      await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", { action: "dismiss" });
      // Consume armed once, then emit a second unarmed dialog while theme keeps debugger open.
      ctx.dbg.emit("message", {}, "Page.javascriptDialogOpening", {
        type: "alert",
        message: "First",
        url: "https://example.com/app",
      });
      await Promise.resolve();
      ctx.dbg.emit("message", {}, "Page.javascriptDialogOpening", {
        type: "confirm",
        message: "Delete item?",
        url: "https://example.com/app",
      });
      const res = await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", {
        action: "dismiss",
      });
      assert.equal(res.ok, true);
      const body = JSON.parse(res.result);
      assert.equal(body.handled, true);
      assert.equal(body.dialog.message, "Delete item?");
      assert.equal(ctx.dbg.isAttached(), true, "emulatedTheme keeps debugger attached");
    } finally {
      ctx.close();
    }
  });

  it("keeps debugger attached during overlapping CDP commands and preserves pending dialog on handle failure", async () => {
    let releaseFirstKey;
    let failNextDialog = true;
    let pageEnableCount = 0;
    const dbg = makeFakeDebugger({
      onCommand: (method) => {
        if (method === "Page.enable") {
          pageEnableCount += 1;
          return new Promise((resolve) => {
            setTimeout(resolve, 15);
          });
        }
        if (method === "Input.dispatchKeyEvent" && !releaseFirstKey) {
          return new Promise((resolve) => {
            releaseFirstKey = () => resolve({});
          });
        }
        if (method === "Page.handleJavaScriptDialog" && failNextDialog) {
          failNextDialog = false;
          return Promise.reject(new Error("dialog handle failed"));
        }
        return {};
      },
    });
    const ctx = makeDomEntry("<div>Hi</div>", { debuggerStub: dbg });
    try {
      // Concurrent dialog calls share single-flight Page.enable without duplicate listeners.
      await Promise.all([
        performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", { action: "accept" }),
        performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", { action: "accept" }),
      ]);
      assert.equal(pageEnableCount, 1);

      // Failed auto-handle keeps pendingDialog open and recoverable.
      dbg.emit("message", {}, "Page.javascriptDialogOpening", {
        type: "confirm",
        message: "Keep me?",
        url: "https://example.com/app",
      });
      await new Promise((r) => {
        setTimeout(r, 10);
      });
      assert.equal(ctx.entry.pendingDialog.message, "Keep me?");
      const recovered = await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", {
        action: "accept",
      });
      assert.equal(recovered.ok, true);
      assert.equal(ctx.entry.pendingDialog, null);

      // Overlapping press_key finishing does not detach debugger while another command is in-flight.
      const slowKey = performExtraBrowserAction(ctx.entry, ctx.registry, "press_key", {
        key: "Enter",
      });
      const fastKey = performExtraBrowserAction(ctx.entry, ctx.registry, "press_key", {
        key: "Tab",
      });
      await fastKey;
      assert.equal(dbg.isAttached(), true, "must stay attached while slowKey is in-flight");
      releaseFirstKey();
      await slowKey;
      assert.equal(dbg.isAttached(), false, "detaches once all in-flight actions finish");

      // External detach unregisters both message and detach listeners so re-attach does not stack them.
      await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", { action: "accept" });
      dbg.detach();
      await performExtraBrowserAction(ctx.entry, ctx.registry, "dialog", { action: "dismiss" });
      const beforeHandleCount = dbg.commands.filter(
        (c) => c.method === "Page.handleJavaScriptDialog",
      ).length;
      dbg.emit("message", {}, "Page.javascriptDialogOpening", {
        type: "alert",
        message: "After reattach",
        url: "https://example.com/app",
      });
      await new Promise((r) => {
        setImmediate(r);
      });
      const afterHandleCount = dbg.commands.filter(
        (c) => c.method === "Page.handleJavaScriptDialog",
      ).length;
      assert.equal(afterHandleCount - beforeHandleCount, 1);
    } finally {
      ctx.close();
    }
  });
});

describe("browserExtraActions — press_key", () => {
  it("parses key combos including ControlOrMeta and plus signs", () => {
    assert.deepEqual(parseKeyCombo("ControlOrMeta+k", "darwin"), {
      modifiers: ["Meta"],
      modifierMask: 4,
      key: "k",
      code: "KeyK",
      keyCode: 75,
      text: "k",
    });
    assert.deepEqual(parseKeyCombo("ControlOrMeta+k", "linux"), {
      modifiers: ["Control"],
      modifierMask: 2,
      key: "k",
      code: "KeyK",
      keyCode: 75,
      text: "k",
    });
    assert.equal(parseKeyCombo("Shift++").key, "+");
    assert.equal(parseKeyCombo("Shift+Tab").modifierMask, 8);
    assert.throws(() => parseKeyCombo("Bogus+a"), /unknown modifier/);
  });

  it("focuses target element, sends CDP key sequence, and releases modifiers", async () => {
    const ctx = makeDomEntry('<input id="search" type="text">');
    try {
      const res = await performExtraBrowserAction(ctx.entry, ctx.registry, "press_key", {
        selector: "#search",
        key: "Shift+Enter",
      });
      assert.equal(res.ok, true);
      assert.equal(ctx.window.document.activeElement.id, "search");
      assert.deepEqual(
        ctx.dbg.commands.map((c) => [c.method, c.params.type, c.params.key, c.params.modifiers]),
        [
          ["Input.dispatchKeyEvent", "rawKeyDown", "Shift", 8],
          ["Input.dispatchKeyEvent", "keyDown", "Enter", 8],
          ["Input.dispatchKeyEvent", "keyUp", "Enter", 8],
          ["Input.dispatchKeyEvent", "keyUp", "Shift", 0],
        ],
      );
      assert.equal(ctx.dbg.isAttached(), false);
    } finally {
      ctx.close();
    }
  });
});

describe("browserExtraActions — select_option", () => {
  it("selects single and multiple options by value or label and fires input/change", async () => {
    const ctx = makeDomEntry(`
      <select id="color">
        <option value="r">Red</option>
        <option value="g">Forest Green</option>
        <option value="b" disabled>Blue</option>
      </select>
      <select id="tags" multiple>
        <option value="a">Alpha</option>
        <option value="b">Beta</option>
        <option value="c">Gamma</option>
      </select>
    `);
    try {
      const snap = JSON.parse(ctx.window.eval(buildBrowserActionScript("snapshot")));
      const colorEl = ctx.window.document.getElementById("color");
      const events = [];
      colorEl.addEventListener("input", () => events.push("input"));
      colorEl.addEventListener("change", () => events.push("change"));

      const single = await performExtraBrowserAction(ctx.entry, ctx.registry, "select_option", {
        ref: 1,
        snapshot_id: snap.snapshot_id,
        values: ["Forest Green"],
      });
      assert.equal(single.ok, true);
      assert.deepEqual(JSON.parse(single.result), { selected: ["g"] });
      assert.equal(colorEl.value, "g");
      assert.deepEqual(events, ["input", "change"]);

      const multi = await performExtraBrowserAction(ctx.entry, ctx.registry, "select_option", {
        selector: "#tags",
        values: ["a", "Gamma"],
      });
      assert.equal(multi.ok, true);
      assert.deepEqual(JSON.parse(multi.result), { selected: ["a", "c"] });

      const disabledErr = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "select_option",
        { selector: "#color", values: ["b"] },
      );
      assert.equal(disabledErr.ok, false);
      assert.match(disabledErr.error, /disabled/);

      const multiOnSingle = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "select_option",
        { selector: "#color", values: ["r", "g"] },
      );
      assert.equal(multiOnSingle.ok, false);
      assert.match(multiOnSingle.error, /only one value/);

      // Native validator requires snapshot_id whenever ref is provided.
      const missingSnapSelect = await performExtraBrowserAction(
        ctx.entry,
        ctx.registry,
        "select_option",
        { ref: 1, values: ["r"] },
      );
      assert.equal(missingSnapSelect.ok, false);
      assert.match(missingSnapSelect.error, /snapshot_id is required/);

      const missingSnapKey = await performExtraBrowserAction(ctx.entry, ctx.registry, "press_key", {
        ref: 1,
        key: "Enter",
      });
      assert.equal(missingSnapKey.ok, false);
      assert.match(missingSnapKey.error, /snapshot_id is required/);
    } finally {
      ctx.close();
    }
  });
});

describe("browserExtraActions — upload", () => {
  it("blocks credential/secret paths and symlinks, and uploads a private staged copy via CDP", async () => {
    assert.equal(isBlockedUploadPath("/opt/work/project/.env"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/.env.local"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/prod.env"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/api_token.json"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/auth.json"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/cert.pem"), true);
    assert.equal(isBlockedUploadPath("/opt/home/.ssh/id_rsa"), true);
    assert.equal(isBlockedUploadPath("/opt/home/vault/creds.secret.md"), true);
    assert.equal(isBlockedUploadPath("/opt/home/vault/private.se/note.txt"), true);
    assert.equal(isBlockedUploadPath("/opt/home/.omnigent/config.yaml"), true);
    assert.equal(isBlockedUploadPath("/etc/passwd"), true);
    assert.equal(isBlockedUploadPath("/opt/work/project/sample.txt"), false);

    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-browser-upload-"));
    const okFile = path.join(tmpDir, "fixture.txt");
    const secretFile = path.join(tmpDir, "tokens.secret.md");
    const secretLink = path.join(tmpDir, "innocent.txt");
    fs.writeFileSync(okFile, "hello");
    fs.writeFileSync(secretFile, "secret");
    fs.symlinkSync(secretFile, secretLink);

    const dbg = makeFakeDebugger({
      onCommand: (method) => {
        if (method === "Runtime.evaluate") return { result: { objectId: "obj-1" } };
        if (method === "DOM.requestNode") return { nodeId: 42 };
        return {};
      },
    });
    const ctx = makeDomEntry('<input id="file" type="file">', { debuggerStub: dbg });
    try {
      assert.throws(() => validateUploadPaths(["relative.txt"]), /must be absolute/);
      assert.throws(() => validateUploadPaths([secretLink]), /restricted credential or secret/);

      const missingSnapUpload = await performExtraBrowserAction(ctx.entry, ctx.registry, "upload", {
        ref: 1,
        paths: [okFile],
      });
      assert.equal(missingSnapUpload.ok, false);
      assert.match(missingSnapUpload.error, /snapshot_id is required/);

      const res = await performExtraBrowserAction(ctx.entry, ctx.registry, "upload", {
        selector: "#file",
        paths: [okFile],
      });
      assert.equal(res.ok, true);
      assert.deepEqual(JSON.parse(res.result), { uploaded: ["fixture.txt"], count: 1 });
      const setFiles = dbg.commands.find((c) => c.method === "DOM.setFileInputFiles");
      assert.equal(setFiles.params.nodeId, 42);
      assert.equal(setFiles.params.files.length, 1);
      const stagedPath = setFiles.params.files[0];
      assert.notEqual(stagedPath, fs.realpathSync(okFile), "must pass private staged copy to CDP");
      assert.equal(path.basename(stagedPath), "fixture.txt");
      assert.equal(fs.readFileSync(stagedPath, "utf8"), "hello");
      assert.ok(dbg.commands.some((c) => c.method === "Runtime.releaseObject"));
      assert.equal(dbg.isAttached(), false);

      // Bounding staged batches evicts older temp dirs cleanly.
      const firstStagedDir = path.dirname(path.dirname(stagedPath));
      for (let i = 0; i < 3; i++) {
        // oxlint-disable-next-line no-await-in-loop -- sequential uploads exercise batch eviction
        const more = await performExtraBrowserAction(ctx.entry, ctx.registry, "upload", {
          selector: "#file",
          paths: [okFile],
        });
        assert.equal(more.ok, true);
      }
      assert.equal(fs.existsSync(firstStagedDir), false, "oldest staged batch evicted");
      assert.equal(ctx.entry.stagedUploadDirs.length, 3);

      // Closing cleans up remaining staged temp directories.
      cleanupExtraActionState(ctx.entry);
      assert.equal(fs.existsSync(stagedPath), false);
      assert.equal(ctx.entry.stagedUploadDirs.length, 0);
    } finally {
      ctx.close();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});

describe("browserExtraActions — set_viewport and set_theme", () => {
  it("resolves presets, custom viewport sizes, and reset", async () => {
    assert.equal(resolveViewportSpec({ preset: "mobile" }).spec.width, 390);
    assert.equal(resolveViewportSpec({ preset: "reset" }).reset, true);
    assert.throws(() => resolveViewportSpec({ preset: "reset", width: 400 }), /cannot be combined/);
    assert.throws(() => resolveViewportSpec({ width: 100, height: 500 }), /between 240 and 3840/);

    const ctx = makeDomEntry("<div>Page</div>");
    try {
      const mobile = await performExtraBrowserAction(ctx.entry, ctx.registry, "set_viewport", {
        preset: "mobile",
      });
      assert.equal(mobile.ok, true);
      assert.deepEqual(JSON.parse(mobile.result), {
        width: 390,
        height: 844,
        mobile: true,
        device_scale_factor: 2,
        preset: "mobile",
      });
      assert.equal(ctx.registry.viewportCalls.length, 1);

      const reset = await performExtraBrowserAction(ctx.entry, ctx.registry, "set_viewport", {
        preset: "reset",
      });
      assert.equal(reset.ok, true);
      assert.deepEqual(JSON.parse(reset.result), { reset: true });
      assert.equal(ctx.registry.viewportCalls[1].spec, null);
    } finally {
      ctx.close();
    }
  });

  it("emulates dark/light prefers-color-scheme and detaches on system reset", async () => {
    const ctx = makeDomEntry("<div>Page</div>");
    try {
      const dark = await performExtraBrowserAction(ctx.entry, ctx.registry, "set_theme", {
        theme: "dark",
      });
      assert.equal(dark.ok, true);
      assert.equal(ctx.dbg.isAttached(), true);
      assert.deepEqual(ctx.dbg.commands.at(-1), {
        method: "Emulation.setEmulatedMedia",
        params: { features: [{ name: "prefers-color-scheme", value: "dark" }] },
      });

      const sys = await performExtraBrowserAction(ctx.entry, ctx.registry, "set_theme", {
        theme: "system",
      });
      assert.equal(sys.ok, true);
      assert.deepEqual(ctx.dbg.commands.at(-1), {
        method: "Emulation.setEmulatedMedia",
        params: { features: [] },
      });
      assert.equal(ctx.dbg.isAttached(), false);
    } finally {
      ctx.close();
    }
  });
});
