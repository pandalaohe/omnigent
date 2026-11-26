"use strict";

// Main-process handlers for the extended embedded-browser tools:
// wait_for, dialog, press_key, select_option, upload, set_viewport, set_theme.
// Keeps the frozen v0.18 snapshot/click/type templates in browserActionScript.mjs untouched.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { CREDENTIAL_FIELD_JS, findElJs, jsString } = require("./browserActionScript.mjs");

const EXTRA_BROWSER_ACTIONS = new Set([
  "wait_for",
  "dialog",
  "press_key",
  "select_option",
  "upload",
  "set_viewport",
  "set_theme",
]);

const WAIT_STATES = new Set(["visible", "attached", "hidden"]);
const DIALOG_ACTIONS = new Set(["accept", "dismiss", "status"]);
const THEME_VALUES = new Set(["dark", "light", "system"]);
const MAX_UPLOAD_FILE_BYTES = 25 * 1024 * 1024;
const MAX_UPLOAD_TOTAL_BYTES = 50 * 1024 * 1024;
const MAX_STAGED_UPLOAD_BATCHES = 3;
const PROTECTED_SELECTOR_PATTERN =
  /\\|:has\s*\(|\[\s*(?:[a-z0-9_*-]*\|)?(?:value|data-omnigent-credential)\b/i;

const VIEWPORT_PRESETS = Object.freeze({
  mobile: Object.freeze({ width: 390, height: 844, mobile: true, deviceScaleFactor: 2 }),
  tablet: Object.freeze({ width: 768, height: 1024, mobile: true, deviceScaleFactor: 2 }),
  desktop: Object.freeze({ width: 1280, height: 800, mobile: false, deviceScaleFactor: 1 }),
});

const MODIFIER_ALIASES = {
  shift: "Shift",
  control: "Control",
  ctrl: "Control",
  alt: "Alt",
  option: "Alt",
  meta: "Meta",
  cmd: "Meta",
  command: "Meta",
};

const MODIFIER_BITS = {
  Alt: 1,
  Control: 2,
  Meta: 4,
  Shift: 8,
};

const MODIFIER_KEYS = {
  Shift: { key: "Shift", code: "ShiftLeft", keyCode: 16 },
  Control: { key: "Control", code: "ControlLeft", keyCode: 17 },
  Alt: { key: "Alt", code: "AltLeft", keyCode: 18 },
  Meta: { key: "Meta", code: "MetaLeft", keyCode: 91 },
};

const NAMED_KEYS = {
  Enter: { key: "Enter", code: "Enter", keyCode: 13, text: "\r" },
  Escape: { key: "Escape", code: "Escape", keyCode: 27 },
  Esc: { key: "Escape", code: "Escape", keyCode: 27 },
  Tab: { key: "Tab", code: "Tab", keyCode: 9 },
  Backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
  Delete: { key: "Delete", code: "Delete", keyCode: 46 },
  Space: { key: " ", code: "Space", keyCode: 32, text: " " },
  " ": { key: " ", code: "Space", keyCode: 32, text: " " },
  ArrowUp: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
  ArrowDown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
  ArrowLeft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
  ArrowRight: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
  Home: { key: "Home", code: "Home", keyCode: 36 },
  End: { key: "End", code: "End", keyCode: 35 },
  PageUp: { key: "PageUp", code: "PageUp", keyCode: 33 },
  PageDown: { key: "PageDown", code: "PageDown", keyCode: 34 },
  Insert: { key: "Insert", code: "Insert", keyCode: 45 },
};

for (let n = 1; n <= 12; n++) {
  NAMED_KEYS[`F${n}`] = { key: `F${n}`, code: `F${n}`, keyCode: 111 + n };
}

const US_PUNCTUATION = {
  "`": ["Backquote", 192],
  "~": ["Backquote", 192],
  "-": ["Minus", 189],
  _: ["Minus", 189],
  "=": ["Equal", 187],
  "+": ["Equal", 187],
  "[": ["BracketLeft", 219],
  "{": ["BracketLeft", 219],
  "]": ["BracketRight", 221],
  "}": ["BracketRight", 221],
  "\\": ["Backslash", 220],
  "|": ["Backslash", 220],
  ";": ["Semicolon", 186],
  ":": ["Semicolon", 186],
  "'": ["Quote", 222],
  '"': ["Quote", 222],
  ",": ["Comma", 188],
  "<": ["Comma", 188],
  ".": ["Period", 190],
  ">": ["Period", 190],
  "/": ["Slash", 191],
  "?": ["Slash", 191],
};

// Mirrors the credential/control path policy in omnigent/permission_tiers/__init__.py.
const KEY_NAME_WORDS = ["auth", "credential", "secret", "token", "apikey", "accounts", "models"];

const BLOCKED_UPLOAD_DIR_SEGMENTS = new Set([
  ".ssh",
  ".aws",
  ".gnupg",
  ".secrets",
  ".kube",
  ".docker",
  ".omnigent",
  ".claude",
  ".codex",
  ".gemini",
  ".pi",
  ".agents",
]);

const BLOCKED_UPLOAD_BASENAMES = new Set([
  ".env",
  ".netrc",
  ".npmrc",
  ".pypirc",
  "id_rsa",
  "id_ed25519",
  "id_ecdsa",
  "id_dsa",
  "installation_id",
]);

const BLOCKED_UPLOAD_EXTENSIONS = new Set([".pem", ".key", ".p12", ".pfx", ".jks"]);

const defaultSleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

function checkObject(params) {
  if (!params || typeof params !== "object" || Array.isArray(params)) {
    throw new Error("Browser action arguments must be an object");
  }
}

function checkAllowedKeys(params, allowed) {
  for (const key of Object.keys(params)) {
    if (!allowed.includes(key)) {
      throw new Error(`Unsupported browser action argument: ${key}`);
    }
  }
}

function validateTargetArgs(args, { optional = false } = {}) {
  const hasRef = args.ref !== undefined;
  const hasSelector = args.selector !== undefined;
  if (hasRef && hasSelector) {
    throw new Error("Provide either ref or selector, not both");
  }
  if (hasRef) {
    if (!Number.isSafeInteger(args.ref) || args.ref <= 0) {
      throw new Error("ref must be a positive integer");
    }
    if (
      typeof args.snapshot_id !== "string" ||
      !args.snapshot_id ||
      args.snapshot_id.length > 128
    ) {
      throw new Error("snapshot_id is required with ref; call browser_snapshot again");
    }
  } else if (
    args.snapshot_id !== undefined &&
    (typeof args.snapshot_id !== "string" || args.snapshot_id.length > 128)
  ) {
    throw new Error("snapshot_id must be a string of at most 128 characters");
  }
  if (
    hasSelector &&
    (typeof args.selector !== "string" || !args.selector || args.selector.length > 4096)
  ) {
    throw new Error("selector must be a non-empty string of at most 4096 characters");
  }
  if (!optional && !hasRef && !hasSelector) {
    throw new Error("A ref or selector is required");
  }
  return hasRef || hasSelector;
}

/**
 * Parse a key combo such as `"Enter"`, `"Shift+Tab"`, `"ControlOrMeta+k"`, or `"+"`.
 *
 * @param {unknown} combo
 * @param {string} [platform]
 */
function parseKeyCombo(combo, platform = process.platform) {
  if (typeof combo !== "string" || !combo || combo.length > 64) {
    throw new Error("key must be a non-empty string of at most 64 characters");
  }
  const plusKey = combo === "+" || combo.endsWith("++");
  const split = plusKey ? combo.length - 2 : combo.lastIndexOf("+");
  const keyName = plusKey ? "+" : combo.slice(split + 1);
  const modifierText = split < 0 ? "" : combo.slice(0, split);
  if (!keyName) {
    throw new Error(`key "${combo}" is missing the key after its modifiers`);
  }
  const modifiers = [];
  for (const rawPart of modifierText ? modifierText.split("+") : []) {
    const lower = rawPart.trim().toLowerCase();
    const mod =
      lower === "controlormeta"
        ? platform === "darwin"
          ? "Meta"
          : "Control"
        : MODIFIER_ALIASES[lower];
    if (!mod) throw new Error(`unknown modifier "${rawPart}" in key "${combo}"`);
    if (!modifiers.includes(mod)) modifiers.push(mod);
  }
  const modifierMask = modifiers.reduce((mask, mod) => mask | (MODIFIER_BITS[mod] || 0), 0);

  if (Object.hasOwn(NAMED_KEYS, keyName)) {
    const def = NAMED_KEYS[keyName];
    return {
      modifiers,
      modifierMask,
      key: def.key,
      code: def.code,
      keyCode: def.keyCode,
      text: def.text,
    };
  }
  const chars = [...keyName];
  if (chars.length === 1) {
    const ch = chars[0];
    let code = "";
    let keyCode = 0;
    if (/^[a-zA-Z]$/.test(ch)) {
      const upper = ch.toUpperCase();
      code = `Key${upper}`;
      keyCode = upper.charCodeAt(0);
    } else if (/^[0-9]$/.test(ch)) {
      code = `Digit${ch}`;
      keyCode = ch.charCodeAt(0);
    } else if (Object.hasOwn(US_PUNCTUATION, ch)) {
      [code, keyCode] = US_PUNCTUATION[ch];
    }
    return { modifiers, modifierMask, key: ch, code, keyCode, text: ch };
  }
  throw new Error(`unsupported key "${keyName}"`);
}

function isBlockedUploadPath(filePath) {
  const normalized = String(filePath).replace(/\\/g, "/");
  const lower = normalized.toLowerCase();
  const segments = lower.split("/").filter(Boolean);
  if (segments.length === 0) return true;
  const base = segments[segments.length - 1];
  if (BLOCKED_UPLOAD_BASENAMES.has(base)) return true;
  if (base.startsWith(".env.") || base.endsWith(".env")) return true;
  if (base.endsWith(".secret.md") || base.endsWith(".se.md")) return true;
  if (KEY_NAME_WORDS.some((word) => base.includes(word))) return true;
  for (const ext of BLOCKED_UPLOAD_EXTENSIONS) {
    if (base.endsWith(ext)) return true;
  }
  for (let i = 0; i < segments.length - 1; i++) {
    const seg = segments[i];
    if (BLOCKED_UPLOAD_DIR_SEGMENTS.has(seg)) return true;
    if (seg.endsWith(".secret") || seg.endsWith(".se")) return true;
  }
  if (
    lower.startsWith("/etc/") ||
    lower.startsWith("/private/etc/") ||
    lower.startsWith("/system/") ||
    lower.startsWith("/library/") ||
    lower.includes("/library/keychains/") ||
    lower.includes("/appdata/roaming/microsoft/credentials/") ||
    lower.includes("/appdata/local/microsoft/credentials/")
  ) {
    return true;
  }
  if (
    (lower.includes("/google/chrome/") || lower.includes("/chromium/")) &&
    (base === "cookies" || base === "login data" || base === "local state")
  ) {
    return true;
  }
  return false;
}

/**
 * Validate and resolve upload file paths on the desktop machine.
 *
 * @param {unknown} rawPaths
 * @param {{ fsModule?: typeof fs, pathModule?: typeof path }} [deps]
 * @returns {string[]}
 */
function validateUploadPaths(rawPaths, { fsModule = fs, pathModule = path } = {}) {
  if (!Array.isArray(rawPaths) || rawPaths.length === 0 || rawPaths.length > 20) {
    throw new Error("paths must be an array of 1 to 20 absolute file paths");
  }
  const resolved = [];
  for (const item of rawPaths) {
    if (typeof item !== "string" || !item || item.length > 4096 || item.includes("\0")) {
      throw new Error("each upload path must be a non-empty string without NUL bytes");
    }
    if (!pathModule.isAbsolute(item)) {
      throw new Error(`upload path must be absolute: ${item}`);
    }
    if (isBlockedUploadPath(item)) {
      throw new Error("Refused to upload restricted credential or secret file");
    }
    let realPath;
    try {
      realPath = fsModule.realpathSync(item);
    } catch {
      throw new Error(`upload file not found: ${item}`);
    }
    if (isBlockedUploadPath(realPath)) {
      throw new Error("Refused to upload restricted credential or secret file");
    }
    let stat;
    try {
      stat = fsModule.statSync(realPath);
    } catch {
      throw new Error(`cannot inspect upload file: ${item}`);
    }
    if (!stat.isFile()) {
      throw new Error(`upload path is not a regular file: ${item}`);
    }
    if (stat.size > MAX_UPLOAD_FILE_BYTES) {
      throw new Error(`upload file exceeds 25 MiB limit: ${item}`);
    }
    resolved.push(realPath);
  }
  return resolved;
}

/**
 * Open each verified file without following symlinks, confirm the opened
 * descriptor matches the validated inode, and asynchronously copy its bytes
 * into a private 0700 directory so Chromium consumes a bound snapshot.
 *
 * @param {unknown} rawPaths
 * @param {{ fsModule?: typeof fs, pathModule?: typeof path, tmpBase?: string }} [deps]
 * @returns {Promise<{ stageDir: string, stagedFiles: string[], names: string[] }>}
 */
async function stageSingleUploadFile(
  rawPath,
  realPath,
  idx,
  stageDir,
  openFlags,
  fsModule,
  pathModule,
  remainingBytes,
) {
  const fsp = fsModule.promises;
  const expectedStat = await fsp.lstat(realPath);
  if (!expectedStat.isFile()) {
    throw new Error(`upload path is not a regular file: ${realPath}`);
  }
  const handle = await fsp.open(realPath, openFlags);
  let bytes;
  try {
    const fstat = await handle.stat();
    if (!fstat.isFile()) {
      throw new Error(`upload path is not a regular file: ${realPath}`);
    }
    if (fstat.dev !== expectedStat.dev || fstat.ino !== expectedStat.ino) {
      throw new Error("upload file changed during validation");
    }
    if (fstat.size > MAX_UPLOAD_FILE_BYTES) {
      throw new Error(`upload file exceeds 25 MiB limit: ${realPath}`);
    }
    if (fstat.size > remainingBytes) {
      throw new Error("total upload size exceeds 50 MiB limit");
    }
    if ((await fsp.realpath(rawPath)) !== realPath) {
      throw new Error("upload file changed during validation");
    }
    bytes = await handle.readFile();
    if (bytes.length > MAX_UPLOAD_FILE_BYTES || bytes.length > remainingBytes) {
      throw new Error("upload file grew beyond size limit while reading");
    }
  } finally {
    await handle.close();
  }
  const rawName = pathModule.basename(realPath);
  const safeName = rawName.replace(/[/\\]/g, "_") || `file_${idx}`;
  const slotDir = pathModule.join(stageDir, String(idx));
  await fsp.mkdir(slotDir, { mode: 0o700 });
  const dest = pathModule.join(slotDir, safeName);
  await fsp.writeFile(dest, bytes, { mode: 0o600 });
  return { dest, name: safeName, size: bytes.length };
}

async function stageUploadFiles(
  rawPaths,
  { fsModule = fs, pathModule = path, tmpBase = os.tmpdir() } = {},
) {
  const realPaths = validateUploadPaths(rawPaths, { fsModule, pathModule });
  const fsp = fsModule.promises;
  const stageDir = await fsp.mkdtemp(pathModule.join(tmpBase, "omnigent-upload-"));
  const stagedFiles = [];
  const names = [];
  const openFlags = fsModule.constants.O_RDONLY | (fsModule.constants.O_NOFOLLOW || 0);
  let remainingBytes = MAX_UPLOAD_TOTAL_BYTES;
  try {
    try {
      await fsp.chmod(stageDir, 0o700);
    } catch {
      /* chmod best-effort on platforms without POSIX modes */
    }
    for (let idx = 0; idx < realPaths.length; idx++) {
      // oxlint-disable-next-line no-await-in-loop -- enforces cumulative size budget sequentially
      const staged = await stageSingleUploadFile(
        rawPaths[idx],
        realPaths[idx],
        idx,
        stageDir,
        openFlags,
        fsModule,
        pathModule,
        remainingBytes,
      );
      remainingBytes -= staged.size;
      stagedFiles.push(staged.dest);
      names.push(staged.name);
    }
    return { stageDir, stagedFiles, names };
  } catch (err) {
    try {
      fsModule.rmSync(stageDir, { recursive: true, force: true });
    } catch {
      /* best effort cleanup */
    }
    throw err;
  }
}

/**
 * Resolve `set_viewport` arguments into a normalized spec or `null` (reset).
 *
 * @param {Record<string, unknown>} params
 */
function resolveViewportSpec(params) {
  checkObject(params);
  checkAllowedKeys(params, ["preset", "width", "height", "mobile", "device_scale_factor"]);
  const preset = params.preset;
  if (preset !== undefined) {
    if (preset === "reset") {
      if (
        params.width !== undefined ||
        params.height !== undefined ||
        params.mobile !== undefined ||
        params.device_scale_factor !== undefined
      ) {
        throw new Error("preset 'reset' cannot be combined with width, height, mobile, or scale");
      }
      return { reset: true, spec: null };
    }
    if (typeof preset !== "string" || !Object.hasOwn(VIEWPORT_PRESETS, preset)) {
      throw new Error("preset must be one of mobile, tablet, desktop, or reset");
    }
    const base = VIEWPORT_PRESETS[preset];
    const width = params.width !== undefined ? params.width : base.width;
    const height = params.height !== undefined ? params.height : base.height;
    const mobile = params.mobile !== undefined ? params.mobile : base.mobile;
    const deviceScaleFactor =
      params.device_scale_factor !== undefined
        ? params.device_scale_factor
        : base.deviceScaleFactor;
    return {
      reset: false,
      preset,
      spec: validateViewportNumbers({ width, height, mobile, deviceScaleFactor }),
    };
  }
  if (params.width === undefined || params.height === undefined) {
    throw new Error("provide either preset or both width and height");
  }
  return {
    reset: false,
    preset: null,
    spec: validateViewportNumbers({
      width: params.width,
      height: params.height,
      mobile: params.mobile ?? false,
      deviceScaleFactor: params.device_scale_factor ?? 1,
    }),
  };
}

function validateViewportNumbers({ width, height, mobile, deviceScaleFactor }) {
  if (!Number.isSafeInteger(width) || width < 240 || width > 3840) {
    throw new Error("width must be an integer between 240 and 3840");
  }
  if (!Number.isSafeInteger(height) || height < 240 || height > 2160) {
    throw new Error("height must be an integer between 240 and 2160");
  }
  if (typeof mobile !== "boolean") {
    throw new Error("mobile must be a boolean");
  }
  if (
    typeof deviceScaleFactor !== "number" ||
    !Number.isFinite(deviceScaleFactor) ||
    deviceScaleFactor < 1 ||
    deviceScaleFactor > 3
  ) {
    throw new Error("device_scale_factor must be a number between 1 and 3");
  }
  return { width, height, mobile, deviceScaleFactor };
}

function buildFocusTargetJs(args) {
  return (
    `(() => { ${findElJs(args, true)} ` +
    `if (el.scrollIntoView) el.scrollIntoView({ block: 'center', inline: 'center' }); ` +
    `if (typeof el.focus === 'function') el.focus(); ` +
    `return 'ok'; })()`
  );
}

function buildSelectOptionJs(args) {
  return (
    `(() => { ${findElJs(args, true)} ` +
    `if (el.tagName !== 'SELECT') return { browser_error: 'element is not a native <select> (it is <' + el.tagName.toLowerCase() + '>) — click it to open a custom dropdown instead' }; ` +
    `if (el.disabled || (el.matches && el.matches(':disabled'))) return { browser_error: 'select is disabled' }; ` +
    `if (el.closest && el.closest('[inert]')) return { browser_error: 'select is inert' }; ` +
    `if (typeof el.checkVisibility === 'function' && !el.checkVisibility({ visibilityProperty: true })) return { browser_error: 'select is hidden' }; ` +
    `const wanted = ${JSON.stringify(args.values)}; ` +
    `const options = [...el.options]; ` +
    `const norm = (t) => String(t || '').trim().replace(/\\s+/g, ' '); ` +
    `const picked = wanted.map((w) => options.find((o) => o.value === w) || options.find((o) => norm(o.label || o.textContent) === norm(w))); ` +
    `const missingIdx = picked.findIndex((o) => !o); ` +
    `if (missingIdx !== -1) return { browser_error: 'no option matches ' + JSON.stringify(wanted[missingIdx]) + '; options: ' + options.slice(0, 20).map((o) => JSON.stringify(o.label || o.textContent || o.value)).join(', ') }; ` +
    `if (!el.multiple && picked.length > 1) return { browser_error: 'this select accepts only one value' }; ` +
    `const disabledOpt = picked.find((o) => o.disabled || (o.matches && o.matches(':disabled'))); ` +
    `if (disabledOpt) return { browser_error: 'option ' + JSON.stringify(disabledOpt.label || disabledOpt.value) + ' is disabled' }; ` +
    `for (const o of options) o.selected = picked.includes(o); ` +
    `el.dispatchEvent(new Event('input', { bubbles: true })); ` +
    `el.dispatchEvent(new Event('change', { bubbles: true })); ` +
    `return JSON.stringify({ selected: [...el.selectedOptions].map((o) => o.value) }); })()`
  );
}

function buildWaitForCheckJs({ selector, text, url, state }) {
  return `(() => {
    const state = ${jsString(state)};
    const selector = ${selector !== undefined ? jsString(selector) : "null"};
    const text = ${text !== undefined ? jsString(text) : "null"};
    const url = ${url !== undefined ? jsString(url) : "null"};
    const isCredentialField = ${CREDENTIAL_FIELD_JS};

    function isVisible(el) {
      if (!(el instanceof Element)) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      return !!rect && rect.width > 0 && rect.height > 0;
    }

    function collectText(root, visibleOnly) {
      if (!root) return '';
      let out = '';
      const walk = (node) => {
        if (!node) return;
        if (node.nodeType === 3) {
          const raw = node.textContent || '';
          if (!raw.trim()) return;
          if (visibleOnly) {
            const parent = node.parentElement;
            if (!parent || !isVisible(parent)) return;
          }
          out += raw + ' ';
          return;
        }
        if (node.nodeType !== 1) return;
        const tag = node.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TEMPLATE') return;
        if (isCredentialField(node)) return;
        if (visibleOnly) {
          const style = window.getComputedStyle(node);
          if (style.display === 'none' || style.opacity === '0') return;
        }
        if (node.shadowRoot) {
          for (const child of node.shadowRoot.childNodes) walk(child);
        }
        for (const child of node.childNodes) walk(child);
      };
      walk(root);
      return out;
    }

    if (url !== null) {
      const href = String(window.location.href || '');
      const hasUrl = href.includes(url);
      if (state === 'hidden' ? hasUrl : !hasUrl) return { matched: false };
    }

    if (selector !== null) {
      let nodes;
      try {
        nodes = [...document.querySelectorAll(selector)].filter((el) => !isCredentialField(el));
      } catch (err) {
        return { error: 'invalid selector: ' + (err && err.message ? err.message : String(err)) };
      }
      let ok;
      if (state === 'attached') ok = nodes.length > 0;
      else if (state === 'visible') ok = nodes.some(isVisible);
      else ok = nodes.length === 0 || !nodes.some(isVisible);
      if (!ok) return { matched: false };
    }

    if (text !== null) {
      const visibleOnly = state !== 'attached';
      const haystack = collectText(document.body || document.documentElement, visibleOnly);
      const norm = (s) => s.replace(/\\s+/g, ' ');
      const hasText = haystack.includes(text) || norm(haystack).includes(norm(text));
      if (state === 'hidden' ? hasText : !hasText) return { matched: false };
    }

    return { matched: true };
  })()`;
}

function buildUploadTargetJs(args, fileCount) {
  return (
    `(() => { ` +
    `const fail = (msg) => { throw new Error('__OMNI_UPLOAD_ERR__:' + msg); }; ` +
    `const _find = (() => { ${findElJs(args, true)} return { el }; })(); ` +
    `if (_find && _find.browser_error) fail(_find.browser_error); ` +
    `const el = _find.el; ` +
    `if (el.tagName !== 'INPUT' || String(el.type || '').toLowerCase() !== 'file') ` +
    `fail('element is not an <input type="file"> (it is <' + el.tagName.toLowerCase() + '>)'); ` +
    `if (el.disabled || (el.matches && el.matches(':disabled'))) fail('file input is disabled'); ` +
    `if (${fileCount} > 1 && !el.multiple) fail('file input does not accept multiple files'); ` +
    `return el; })()`
  );
}

function safeTitle(wc) {
  try {
    return wc.getTitle?.() ?? "";
  } catch {
    return "";
  }
}

function safeUrl(wc) {
  try {
    return wc.getURL?.() ?? "";
  } catch {
    return "";
  }
}

function extractUploadEvalError(exceptionDetails) {
  const raw =
    exceptionDetails?.exception?.description ||
    exceptionDetails?.exception?.value ||
    exceptionDetails?.text ||
    "failed to resolve file input";
  const marker = "__OMNI_UPLOAD_ERR__:";
  const idx = String(raw).indexOf(marker);
  if (idx !== -1) {
    return String(raw)
      .slice(idx + marker.length)
      .split("\n")[0]
      .trim();
  }
  return String(raw).split("\n")[0].trim();
}

function maybeDetachDebugger(entry) {
  if (!entry) return;
  if (
    (entry.agentDebuggerInFlight || 0) > 0 ||
    entry.emulatedTheme ||
    entry.armedDialog ||
    entry.pendingDialog
  ) {
    return;
  }
  const dbg = entry.view?.webContents?.debugger;
  if (dbg && entry.agentDialogListener) {
    try {
      dbg.removeListener?.("message", entry.agentDialogListener);
    } catch {
      /* destroyed */
    }
  }
  entry.agentDialogListener = null;
  entry.agentPageDomainEnabled = false;
  entry.agentPageDomainPromise = null;
  if (!entry.agentDebuggerAttached) return;
  if (dbg && entry.agentDetachListener) {
    try {
      dbg.removeListener?.("detach", entry.agentDetachListener);
    } catch {
      /* destroyed */
    }
  }
  entry.agentDetachListener = null;
  entry.agentDebuggerAttached = false;
  if (dbg && dbg.isAttached?.()) {
    try {
      dbg.detach();
    } catch {
      /* already detached or destroyed */
    }
  }
}

function cleanupExtraActionState(entry, { fsModule = fs } = {}) {
  if (!entry) return;
  entry.viewportOverride = null;
  entry.emulatedTheme = null;
  entry.armedDialog = null;
  entry.pendingDialog = null;
  entry.lastHandledDialog = null;
  entry.lastDialogError = null;
  entry.agentDebuggerInFlight = 0;
  maybeDetachDebugger(entry);
  if (Array.isArray(entry.stagedUploadDirs)) {
    for (const dir of entry.stagedUploadDirs) {
      try {
        fsModule.rmSync(dir, { recursive: true, force: true });
      } catch {
        /* best effort cleanup */
      }
    }
    entry.stagedUploadDirs = [];
  }
}

async function ensureDebugger(entry, { needPageDomain = false } = {}) {
  const wc = entry.view?.webContents;
  const dbg = wc?.debugger;
  if (!dbg || typeof dbg.sendCommand !== "function") {
    throw new Error("Browser debugger API is unavailable");
  }
  if (!dbg.isAttached()) {
    dbg.attach("1.3");
    entry.agentDebuggerAttached = true;
    const onDetach = () => {
      if (entry.agentDialogListener) {
        try {
          dbg.removeListener?.("message", entry.agentDialogListener);
        } catch {
          /* destroyed */
        }
      }
      try {
        dbg.removeListener?.("detach", onDetach);
      } catch {
        /* destroyed */
      }
      entry.agentDebuggerAttached = false;
      entry.agentPageDomainEnabled = false;
      entry.agentPageDomainPromise = null;
      entry.agentDialogListener = null;
      entry.agentDetachListener = null;
      entry.pendingDialog = null;
      entry.armedDialog = null;
      entry.emulatedTheme = null;
    };
    entry.agentDetachListener = onDetach;
    dbg.on?.("detach", onDetach);
  }
  if (needPageDomain && !entry.agentPageDomainEnabled) {
    if (!entry.agentPageDomainPromise) {
      const onMessage = (_event, method, params) => {
        if (method === "Page.javascriptDialogOpening") {
          const info = {
            type: params?.type ?? "alert",
            message: params?.message ?? "",
            default_prompt: params?.defaultPrompt ?? "",
            url: params?.url ?? "",
          };
          entry.pendingDialog = info;
          if (entry.armedDialog) {
            const armed = entry.armedDialog;
            entry.armedDialog = null;
            const payload = { accept: armed.action === "accept" };
            if (armed.promptText !== undefined) payload.promptText = armed.promptText;
            entry.agentDebuggerInFlight = (entry.agentDebuggerInFlight || 0) + 1;
            void Promise.resolve(dbg.sendCommand("Page.handleJavaScriptDialog", payload))
              .then(() => {
                if (entry.pendingDialog === info) entry.pendingDialog = null;
                entry.lastDialogError = null;
                entry.lastHandledDialog = {
                  ...info,
                  action: armed.action,
                  ...(armed.promptText !== undefined ? { prompt_text: armed.promptText } : {}),
                };
              })
              .catch((err) => {
                // Keep entry.pendingDialog so the caller can recover and respond.
                entry.lastDialogError = err && err.message ? err.message : String(err);
              })
              .finally(() => {
                entry.agentDebuggerInFlight = Math.max(0, (entry.agentDebuggerInFlight || 1) - 1);
                maybeDetachDebugger(entry);
              });
          }
        } else if (method === "Page.javascriptDialogClosed") {
          entry.pendingDialog = null;
        }
      };
      entry.agentDialogListener = onMessage;
      dbg.on?.("message", onMessage);
      entry.agentPageDomainPromise = Promise.resolve(dbg.sendCommand("Page.enable"))
        .then(() => {
          entry.agentPageDomainEnabled = true;
        })
        .catch((err) => {
          try {
            dbg.removeListener?.("message", onMessage);
          } catch {
            /* destroyed */
          }
          entry.agentDialogListener = null;
          entry.agentPageDomainPromise = null;
          throw err;
        });
    }
    await entry.agentPageDomainPromise;
  }
  return dbg;
}

async function withDebugger(entry, opts, fn) {
  entry.agentDebuggerInFlight = (entry.agentDebuggerInFlight || 0) + 1;
  try {
    const dbg = await ensureDebugger(entry, opts);
    return await fn(dbg);
  } finally {
    entry.agentDebuggerInFlight = Math.max(0, (entry.agentDebuggerInFlight || 1) - 1);
    maybeDetachDebugger(entry);
  }
}

async function runWithDeadline(promise, timeoutMs) {
  let timer;
  // Swallow late rejections if the deadline wins the race.
  promise.catch(() => {});
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(
          () => reject(new Error("__OMNI_WAIT_DEADLINE__")),
          Math.max(1, timeoutMs),
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function runWaitFor(entry, params, { sleep = defaultSleep, now = Date.now } = {}) {
  checkObject(params);
  checkAllowedKeys(params, ["selector", "text", "url", "state", "timeout_ms"]);
  const { selector, text, url } = params;
  const state = params.state ?? "visible";
  const timeoutMs = params.timeout_ms ?? 10000;

  if (selector === undefined && text === undefined && url === undefined) {
    return { ok: false, error: "wait_for requires at least one of selector, text, or url" };
  }
  if (
    selector !== undefined &&
    (typeof selector !== "string" || !selector || selector.length > 4096)
  ) {
    return { ok: false, error: "selector must be a non-empty string of at most 4096 characters" };
  }
  if (selector !== undefined && PROTECTED_SELECTOR_PATTERN.test(selector)) {
    return {
      ok: false,
      error: "wait_for selector cannot match protected value or credential attributes",
    };
  }
  if (text !== undefined && (typeof text !== "string" || !text || text.length > 1000)) {
    return { ok: false, error: "text must be a non-empty string of at most 1000 characters" };
  }
  if (url !== undefined && (typeof url !== "string" || !url || url.length > 2048)) {
    return { ok: false, error: "url must be a non-empty string of at most 2048 characters" };
  }
  if (typeof state !== "string" || !WAIT_STATES.has(state)) {
    return { ok: false, error: "state must be one of visible, attached, or hidden" };
  }
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 100 || timeoutMs > 25000) {
    return { ok: false, error: "timeout_ms must be an integer between 100 and 25000" };
  }

  const wc = entry.view.webContents;
  const urlOnly = selector === undefined && text === undefined && url !== undefined;
  const checkJs = urlOnly ? null : buildWaitForCheckJs({ selector, text, url, state });
  const start = now();
  const deadline = start + timeoutMs;

  const formatTimeoutError = () => {
    const parts = [];
    if (selector !== undefined) parts.push(`selector ${JSON.stringify(selector)}`);
    if (text !== undefined) parts.push(`text ${JSON.stringify(text)}`);
    if (url !== undefined) parts.push(`url ${JSON.stringify(url)}`);
    return {
      ok: false,
      error: `Timed out after ${timeoutMs}ms waiting for ${parts.join(" and ")} to be ${state}`,
    };
  };

  while (true) {
    if (wc.isDestroyed?.()) {
      return { ok: false, error: "Browser view was closed while waiting" };
    }
    if (entry.agentContext?.revoked) {
      return { ok: false, error: "The previous browser page is no longer available" };
    }
    const remainingBeforeCheck = deadline - now();
    if (urlOnly) {
      const current = safeUrl(wc);
      const hasUrl = current.includes(url);
      if (state === "hidden" ? !hasUrl : hasUrl) {
        return {
          ok: true,
          result: JSON.stringify({
            matched: true,
            elapsed_ms: Math.max(0, now() - start),
            url: current,
            title: safeTitle(wc),
          }),
        };
      }
    } else {
      try {
        // oxlint-disable-next-line no-await-in-loop -- sequential polling loop bounded by deadline
        const res = await runWithDeadline(
          Promise.resolve(wc.executeJavaScript(checkJs, false)),
          Math.max(1, remainingBeforeCheck),
        );
        if (res && typeof res.error === "string") {
          return { ok: false, error: res.error };
        }
        if (res && res.matched === true) {
          return {
            ok: true,
            result: JSON.stringify({
              matched: true,
              elapsed_ms: Math.max(0, now() - start),
              url: safeUrl(wc),
              title: safeTitle(wc),
            }),
          };
        }
      } catch (err) {
        if (err && err.message === "__OMNI_WAIT_DEADLINE__") {
          return formatTimeoutError();
        }
        // Page may be mid-navigation; keep polling until deadline.
      }
    }
    const remaining = deadline - now();
    if (remaining <= 0) {
      return formatTimeoutError();
    }
    // oxlint-disable-next-line no-await-in-loop -- bounded wait between sequential polls
    await sleep(Math.min(120, Math.max(10, remaining)));
  }
}

async function runDialog(entry, params) {
  checkObject(params);
  checkAllowedKeys(params, ["action", "prompt_text"]);
  const action = params.action;
  if (typeof action !== "string" || !DIALOG_ACTIONS.has(action)) {
    return { ok: false, error: "action must be one of accept, dismiss, or status" };
  }
  const promptText = params.prompt_text;
  if (promptText !== undefined) {
    if (action !== "accept") {
      return { ok: false, error: "prompt_text is only valid when action is accept" };
    }
    if (typeof promptText !== "string" || promptText.length > 4096) {
      return { ok: false, error: "prompt_text must be a string of at most 4096 characters" };
    }
  }
  if (action === "status") {
    return {
      ok: true,
      result: JSON.stringify({
        tracking: entry.agentPageDomainEnabled === true,
        open: entry.pendingDialog ?? null,
        armed: entry.armedDialog
          ? {
              action: entry.armedDialog.action,
              ...(entry.armedDialog.promptText !== undefined
                ? { prompt_text: entry.armedDialog.promptText }
                : {}),
            }
          : null,
        last_handled: entry.lastHandledDialog ?? null,
        ...(entry.lastDialogError ? { last_error: entry.lastDialogError } : {}),
      }),
    };
  }
  return withDebugger(entry, { needPageDomain: true }, async (dbg) => {
    if (entry.pendingDialog) {
      const dialog = entry.pendingDialog;
      const payload = { accept: action === "accept" };
      if (promptText !== undefined) payload.promptText = promptText;
      await dbg.sendCommand("Page.handleJavaScriptDialog", payload);
      if (entry.pendingDialog === dialog) entry.pendingDialog = null;
      entry.armedDialog = null;
      entry.lastDialogError = null;
      entry.lastHandledDialog = {
        ...dialog,
        action,
        ...(promptText !== undefined ? { prompt_text: promptText } : {}),
      };
      return {
        ok: true,
        result: JSON.stringify({
          handled: true,
          action,
          dialog,
          ...(promptText !== undefined ? { prompt_text: promptText } : {}),
        }),
      };
    }
    entry.armedDialog = {
      action,
      ...(promptText !== undefined ? { promptText } : {}),
    };
    return {
      ok: true,
      result: JSON.stringify({
        armed: true,
        action,
        ...(promptText !== undefined ? { prompt_text: promptText } : {}),
      }),
    };
  });
}

async function runPressKey(entry, params, { platform = process.platform } = {}) {
  checkObject(params);
  checkAllowedKeys(params, ["key", "ref", "snapshot_id", "selector"]);
  const hasTarget = validateTargetArgs(params, { optional: true });
  const parsed = parseKeyCombo(params.key, platform);

  if (hasTarget) {
    const focusResult = await entry.view.webContents.executeJavaScript(
      buildFocusTargetJs(params),
      false,
    );
    if (focusResult && typeof focusResult === "object" && focusResult.browser_error) {
      return { ok: false, error: focusResult.browser_error };
    }
  }

  return withDebugger(entry, {}, async (dbg) => {
    const heldModifiers = [];
    let runningMask = 0;
    try {
      for (const mod of parsed.modifiers) {
        const def = MODIFIER_KEYS[mod];
        runningMask |= MODIFIER_BITS[mod] || 0;
        // oxlint-disable-next-line no-await-in-loop -- modifiers must be pressed in order
        await dbg.sendCommand("Input.dispatchKeyEvent", {
          type: "rawKeyDown",
          key: def.key,
          code: def.code,
          windowsVirtualKeyCode: def.keyCode,
          nativeVirtualKeyCode: def.keyCode,
          modifiers: runningMask,
        });
        heldModifiers.push(mod);
      }
      const hasCommandMod =
        parsed.modifiers.includes("Control") ||
        parsed.modifiers.includes("Alt") ||
        parsed.modifiers.includes("Meta");
      const sendText = parsed.text && !hasCommandMod ? parsed.text : undefined;
      const baseEvent = {
        key: parsed.key,
        ...(parsed.code ? { code: parsed.code } : {}),
        ...(parsed.keyCode
          ? { windowsVirtualKeyCode: parsed.keyCode, nativeVirtualKeyCode: parsed.keyCode }
          : {}),
        modifiers: parsed.modifierMask,
      };
      await dbg.sendCommand("Input.dispatchKeyEvent", {
        type: sendText ? "keyDown" : "rawKeyDown",
        ...baseEvent,
        ...(sendText ? { text: sendText, unmodifiedText: sendText } : {}),
      });
      await dbg.sendCommand("Input.dispatchKeyEvent", {
        type: "keyUp",
        ...baseEvent,
      });
      return { ok: true, result: JSON.stringify({ key: params.key }) };
    } finally {
      for (const mod of [...heldModifiers].reverse()) {
        const def = MODIFIER_KEYS[mod];
        runningMask &= ~(MODIFIER_BITS[mod] || 0);
        try {
          // oxlint-disable-next-line no-await-in-loop -- modifiers must be released in reverse order
          await dbg.sendCommand("Input.dispatchKeyEvent", {
            type: "keyUp",
            key: def.key,
            code: def.code,
            windowsVirtualKeyCode: def.keyCode,
            nativeVirtualKeyCode: def.keyCode,
            modifiers: runningMask,
          });
        } catch {
          /* best effort modifier release */
        }
      }
    }
  });
}

async function runSelectOption(entry, params) {
  checkObject(params);
  checkAllowedKeys(params, ["ref", "snapshot_id", "selector", "values"]);
  validateTargetArgs(params, { optional: false });
  if (
    !Array.isArray(params.values) ||
    params.values.length === 0 ||
    params.values.length > 100 ||
    params.values.some((v) => typeof v !== "string" || v.length > 4096)
  ) {
    return { ok: false, error: "values must be an array of 1 to 100 strings" };
  }
  const result = await entry.view.webContents.executeJavaScript(buildSelectOptionJs(params), false);
  if (result && typeof result === "object" && result.browser_error) {
    return { ok: false, error: result.browser_error };
  }
  return { ok: true, result: typeof result === "string" ? result : JSON.stringify(result) };
}

async function runUpload(entry, params, { fsModule = fs, pathModule = path, tmpBase } = {}) {
  checkObject(params);
  checkAllowedKeys(params, ["ref", "snapshot_id", "selector", "paths"]);
  validateTargetArgs(params, { optional: false });
  const staged = await stageUploadFiles(params.paths, { fsModule, pathModule, tmpBase });
  let succeeded = false;

  try {
    return await withDebugger(entry, {}, async (dbg) => {
      let objectId = null;
      try {
        const evalRes = await dbg.sendCommand("Runtime.evaluate", {
          expression: buildUploadTargetJs(params, staged.stagedFiles.length),
          returnByValue: false,
        });
        if (evalRes?.exceptionDetails) {
          return { ok: false, error: extractUploadEvalError(evalRes.exceptionDetails) };
        }
        objectId = evalRes?.result?.objectId ?? null;
        if (!objectId) {
          return { ok: false, error: "Could not resolve file input element" };
        }
        await dbg.sendCommand("DOM.getDocument", { depth: 0 });
        const nodeRes = await dbg.sendCommand("DOM.requestNode", { objectId });
        const nodeId = nodeRes?.nodeId;
        if (!nodeId) {
          return { ok: false, error: "Could not obtain DOM node for file input" };
        }
        await dbg.sendCommand("DOM.setFileInputFiles", {
          nodeId,
          files: staged.stagedFiles,
        });
        if (!Array.isArray(entry.stagedUploadDirs)) entry.stagedUploadDirs = [];
        entry.stagedUploadDirs.push(staged.stageDir);
        while (entry.stagedUploadDirs.length > MAX_STAGED_UPLOAD_BATCHES) {
          const evicted = entry.stagedUploadDirs.shift();
          try {
            fsModule.rmSync(evicted, { recursive: true, force: true });
          } catch {
            /* best effort cleanup */
          }
        }
        succeeded = true;
        return {
          ok: true,
          result: JSON.stringify({
            uploaded: staged.names,
            count: staged.stagedFiles.length,
          }),
        };
      } finally {
        if (objectId) {
          try {
            await dbg.sendCommand("Runtime.releaseObject", { objectId });
          } catch {
            /* best effort release */
          }
        }
      }
    });
  } finally {
    if (!succeeded) {
      try {
        fsModule.rmSync(staged.stageDir, { recursive: true, force: true });
      } catch {
        /* best effort cleanup */
      }
    }
  }
}

function runSetViewport(entry, registry, params) {
  const resolved = resolveViewportSpec(params);
  if (typeof registry.setViewportOverride !== "function") {
    return { ok: false, error: "Viewport emulation is unavailable in this browser registry" };
  }
  const applied = registry.setViewportOverride(entry.conversationId, resolved.spec);
  if (!applied?.ok) {
    return { ok: false, error: applied?.error ?? "Failed to update viewport" };
  }
  return {
    ok: true,
    result: JSON.stringify(
      resolved.reset
        ? { reset: true }
        : {
            width: resolved.spec.width,
            height: resolved.spec.height,
            mobile: resolved.spec.mobile,
            device_scale_factor: resolved.spec.deviceScaleFactor,
            preset: resolved.preset,
          },
    ),
  };
}

async function runSetTheme(entry, params) {
  checkObject(params);
  checkAllowedKeys(params, ["theme"]);
  const theme = params.theme;
  if (typeof theme !== "string" || !THEME_VALUES.has(theme)) {
    return { ok: false, error: "theme must be one of dark, light, or system" };
  }
  if (theme === "system") {
    const dbg = entry.view?.webContents?.debugger;
    if (dbg?.isAttached?.()) {
      entry.agentDebuggerInFlight = (entry.agentDebuggerInFlight || 0) + 1;
      try {
        await dbg.sendCommand("Emulation.setEmulatedMedia", { features: [] });
      } finally {
        entry.agentDebuggerInFlight = Math.max(0, (entry.agentDebuggerInFlight || 1) - 1);
      }
    }
    entry.emulatedTheme = null;
    maybeDetachDebugger(entry);
    return { ok: true, result: JSON.stringify({ theme: "system" }) };
  }
  return withDebugger(entry, {}, async (dbg) => {
    await dbg.sendCommand("Emulation.setEmulatedMedia", {
      features: [{ name: "prefers-color-scheme", value: theme }],
    });
    entry.emulatedTheme = theme;
    return { ok: true, result: JSON.stringify({ theme }) };
  });
}

async function performExtraBrowserAction(entry, registry, action, params = {}, deps = {}) {
  try {
    switch (action) {
      case "wait_for":
        return await runWaitFor(entry, params, deps);
      case "dialog":
        return await runDialog(entry, params);
      case "press_key":
        return await runPressKey(entry, params, deps);
      case "select_option":
        return await runSelectOption(entry, params);
      case "upload":
        return await runUpload(entry, params, deps);
      case "set_viewport":
        return runSetViewport(entry, registry, params);
      case "set_theme":
        return await runSetTheme(entry, params);
      default:
        return { ok: false, error: "Unsupported browser action" };
    }
  } catch (e) {
    return { ok: false, error: e && e.message ? e.message : String(e) };
  }
}

module.exports = {
  EXTRA_BROWSER_ACTIONS,
  VIEWPORT_PRESETS,
  performExtraBrowserAction,
  cleanupExtraActionState,
  parseKeyCombo,
  isBlockedUploadPath,
  validateUploadPaths,
  stageUploadFiles,
  resolveViewportSpec,
  buildFocusTargetJs,
  buildSelectOptionJs,
  buildWaitForCheckJs,
};
