// Run after building web: node --test --test-concurrency=1 e2e/desktop_browser_annotate_stack.e2e.js
// OMNIGENT_PYTHON selects the backend; OMNIGENT_DESKTOP_SHOTS_DIR keeps the step screenshots.
// Annotate on a web page as on a file preview: drag a box, Stack it (the page's comments
// open), click an element, Send: both notes reach the agent in one message.

"use strict";

const { after, before, describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { desktopDepsAvailable, saveRecording } = require("./desktopHarness");
const {
  MOCK_REPLY,
  eventually,
  startDesignBackend,
  launchDesignDesktop,
} = require("./desktopDesignPromptHarness");

const deps = desktopDepsAvailable();

const SHOP_PAGE = `<!doctype html>
<html><head><meta charset="utf-8"><title>Example shop</title>
<style>
  body { font: 16px system-ui, sans-serif; margin: 0; color: #1f2933; }
  header { padding: 24px 32px; background: #f3f4f6; }
  main { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 16px; padding: 24px 32px; }
  .card { border: 1px solid #d0d5dd; border-radius: 8px; padding: 16px; min-height: 120px; }
  #buy { margin: 0 32px 32px; padding: 10px 18px; font-size: 16px; }
</style></head>
<body>
  <header><h1 id="title">Example shop</h1><p>Plain fixture page for annotation runs.</p></header>
  <main id="cards">
    <div class="card"><h2>Lamp</h2><p>Warm light.</p></div>
    <div class="card"><h2>Chair</h2><p>Oak frame.</p></div>
    <div class="card"><h2>Table</h2><p>Seats four.</p></div>
  </main>
  <button id="buy" class="btn primary">Checkout</button>
</body></html>`;

async function startShopFixture() {
  const server = http.createServer((_request, response) => {
    response.writeHead(200, {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
    });
    response.end(SHOP_PAGE);
  });
  await new Promise((resolve) => {
    server.listen(0, "127.0.0.1", resolve);
  });
  return {
    url: `http://127.0.0.1:${server.address().port}/shop`,
    close: () =>
      new Promise((resolve) => {
        server.close(resolve);
      }),
  };
}

/** The chat messages the SPA posts to the session. */
function recordMessages(window, backend, messages) {
  window.on("request", (request) => {
    if (
      request.method() === "POST" &&
      request.url() === `${backend.serverUrl}/v1/sessions/${backend.sessionId}/events`
    ) {
      const body = request.postDataJSON();
      if (body?.type === "message") messages.push(body);
    }
  });
}

async function openBrowserTab(window, backend) {
  await window.goto(`${backend.serverUrl}/c/${backend.sessionId}`);
  await window.getByRole("button", { name: /^(Expand|Collapse) right panel$/ }).waitFor();
  const expand = window.getByRole("button", { name: "Expand right panel", exact: true });
  if (await expand.isVisible()) await expand.click();
  const sidebar = window.getByRole("button", { name: "Close sidebar", exact: true });
  if (await sidebar.isVisible()) await sidebar.click();
  await window.getByRole("button", { name: "Open new", exact: true }).click();
  await window.getByRole("menuitem", { name: "Browser", exact: true }).click();
}

async function visit(electronApp, window, url) {
  const address = window.getByRole("textbox", { name: "Address bar", exact: true });
  await address.click();
  await window.keyboard.press("ControlOrMeta+A");
  await window.keyboard.type(url);
  await window.keyboard.press("Enter");
  return eventually(
    () =>
      electronApp
        .context()
        .pages()
        .find((candidate) => candidate.url() === url),
    "embedded fixture WebContentsView",
  );
}

/** Annotate's overlay page (the stacking layer), once it is open. */
async function annotateOverlay(electronApp) {
  return eventually(async () => {
    for (const candidate of electronApp.context().pages()) {
      const layer = candidate.locator('[data-testid="annotate-layer"][data-stack="true"]');
      // oxlint-disable-next-line no-await-in-loop -- Look through the pages in turn.
      if ((await layer.count()) > 0) return candidate;
    }
    return null;
  }, "Annotate's stacking overlay");
}

/**
 * One step's screenshots: the app window, the page and the overlay, with the views' boxes,
 * so the acceptance page can lay them over each other as the user sees them.
 */
async function shoot(shotsDir, name, { window, page, overlay }) {
  if (!shotsDir) return;
  // The native page and the tools' overlay paint over the pane's measuring box.
  const layout = await window.evaluate(() => {
    const box = document
      .querySelector("[data-browser-pane-conversation] .ml-1")
      ?.getBoundingClientRect();
    return {
      window: { width: innerWidth, height: innerHeight },
      pane: box ? { x: box.x, y: box.y, width: box.width, height: box.height } : null,
    };
  });
  const files = { window: `${name}-window.png` };
  await window.screenshot({ path: path.join(shotsDir, files.window) });
  if (page) {
    files.page = `${name}-page.png`;
    await page.screenshot({ path: path.join(shotsDir, files.page) });
  }
  if (overlay) {
    files.overlay = `${name}-overlay.png`;
    await overlay.screenshot({ path: path.join(shotsDir, files.overlay), omitBackground: true });
  }
  fs.writeFileSync(
    path.join(shotsDir, `${name}.json`),
    JSON.stringify({ name, files, ...layout }, null, 2),
  );
}

async function drag(overlay, from, to) {
  await overlay.mouse.move(from.x, from.y);
  await overlay.mouse.down();
  await overlay.mouse.move(to.x, to.y, { steps: 6 });
  await overlay.mouse.up();
}

async function centre(locator) {
  const box = await locator.boundingBox();
  assert.ok(box, "on screen");
  return { x: box.x + box.width / 2, y: box.y + box.height / 2, box };
}

describe(
  "desktop Annotate stacks a web page's boxes and elements and sends them together",
  { concurrency: 1, skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}` },
  () => {
    let backend;
    let electronApp;
    let window;
    let fixture;
    let recordDir;
    let shotsDir;
    const messages = [];

    before(
      async () => {
        const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omni-annotate-stack-"));
        recordDir = process.env.OMNIGENT_DESKTOP_RECORD_DIR || path.join(tmpDir, "recordings");
        shotsDir = process.env.OMNIGENT_DESKTOP_SHOTS_DIR || null;
        fs.mkdirSync(recordDir, { recursive: true });
        if (shotsDir) fs.mkdirSync(shotsDir, { recursive: true });
        fixture = await startShopFixture();
        backend = await startDesignBackend(tmpDir);
        ({ electronApp, window } = await launchDesignDesktop(tmpDir, recordDir, backend.serverUrl));
        const nativeWindow = await electronApp.browserWindow(window);
        await nativeWindow.evaluate((win) => {
          win.setSize(1400, 900);
          win.show();
          win.focus();
        });
        recordMessages(window, backend, messages);
        await openBrowserTab(window, backend);
      },
      { timeout: 180_000 },
    );

    after(async () => {
      try {
        await electronApp?.close();
      } finally {
        await Promise.all([fixture?.close(), backend?.close()]);
        if (recordDir) saveRecording(recordDir, "browser-annotate-stack");
      }
    });

    it(
      "box → Stack opens the page's comments → element → Send delivers both in one message",
      {
        timeout: 240_000,
      },
      async () => {
        const page = await visit(electronApp, window, fixture.url);
        await page.locator("#buy").waitFor();
        const sentBefore = messages.length;
        await shoot(shotsDir, "01-page", { window, page });

        await window.getByRole("button", { name: "Annotate an element", exact: true }).click();
        const overlay = await annotateOverlay(electronApp);
        await overlay.getByText("Click an element or drag a box").waitFor();
        await shoot(shotsDir, "02-annotate-on", { window, page, overlay });

        // A box round the product cards.
        const cards = await page.locator("#cards").boundingBox();
        assert.ok(cards);
        await drag(
          overlay,
          { x: cards.x + 10, y: cards.y + 10 },
          { x: cards.x + cards.width * 0.6, y: cards.y + cards.height - 10 },
        );
        const composer = overlay.getByTestId("annotation-composer");
        await composer.waitFor();
        assert.match(await composer.innerText(), /page region/);
        await composer.getByRole("textbox").fill("Cards need more space between them.");
        await shoot(shotsDir, "03-box-note", { window, page, overlay });
        await composer.getByRole("button", { name: /Stack/ }).click();

        // The page's comments open by themselves, with the stacked note.
        const toggle = window.getByRole("button", { name: /^Comments/ });
        await eventually(
          async () => (await toggle.getAttribute("aria-pressed")) === "true",
          "comments opened after Stack",
        );
        await window.getByText("Cards need more space between them.").waitFor();
        assert.equal(messages.length, sentBefore, "Stack sends nothing");
        await composer.waitFor({ state: "detached" });
        await shoot(shotsDir, "04-stacked", { window, page, overlay });

        // Then an element, sent with the stacked box.
        const buy = await eventually(async () => {
          const target = await centre(page.locator("#buy"));
          return target.box.width > 0 ? target : null;
        }, "the button after the page view narrowed");
        await overlay.mouse.click(buy.x, buy.y);
        await composer.waitFor();
        assert.match(await composer.innerText(), /Checkout/);
        await composer.getByRole("textbox").fill("Make the checkout button green.");
        await shoot(shotsDir, "05-element-note", { window, page, overlay });
        const [response] = await Promise.all([
          window.waitForResponse(
            (result) =>
              result.request().method() === "POST" &&
              result.url() === `${backend.serverUrl}/v1/sessions/${backend.sessionId}/events` &&
              result.request().postDataJSON()?.type === "message",
            { timeout: 45_000 },
          ),
          composer.getByRole("button", { name: /Send/ }).click(),
        ]);
        assert.equal(response.status(), 202);
        assert.equal(messages.length, sentBefore + 1, "one chat message for both notes");
        const sent = JSON.stringify(messages[sentBefore]);
        const pageUrl = fixture.url;
        assert.ok(sent.includes(`Page: ${pageUrl}`), sent);
        assert.ok(sent.includes("Cards need more space between them."), sent);
        assert.ok(sent.includes("Make the checkout button green."), sent);
        assert.ok(sent.includes("Element annotation 1 (image 1)"), sent);
        assert.ok(sent.includes("Element annotation 2 (image 2)"), sent);
        assert.ok(sent.includes("button#buy.btn.primary"), sent);
        assert.ok(sent.includes('\\"region\\"') || sent.includes('"box"'), sent);
        await eventually(
          async () => (await window.getByText(MOCK_REPLY, { exact: true }).count()) > 0,
          "mock agent reply in the real chat",
          45_000,
        );
        await shoot(shotsDir, "06-sent", { window, page, overlay });
        if (shotsDir)
          fs.writeFileSync(
            path.join(shotsDir, "sent-message.json"),
            JSON.stringify(messages[sentBefore], null, 2),
          );
      },
    );

    it(
      "the narrowest window docks the note box and stacks the comments under the page",
      {
        timeout: 240_000,
      },
      async () => {
        const nativeWindow = await electronApp.browserWindow(window);
        await nativeWindow.evaluate((win) => {
          const [minWidth] = win.getMinimumSize();
          win.setSize(Math.max(minWidth, 390), 860);
        });
        const page = await eventually(
          () =>
            electronApp
              .context()
              .pages()
              .find((candidate) => candidate.url() === fixture.url),
          "the page after narrowing",
        );
        const overlay = await annotateOverlay(electronApp).catch(async () => {
          await window.getByRole("button", { name: "Annotate an element", exact: true }).click();
          return annotateOverlay(electronApp);
        });
        const title = await centre(page.locator("#title"));
        await drag(
          overlay,
          { x: 8, y: 8 },
          { x: title.box.x + title.box.width, y: title.box.y + title.box.height + 8 },
        );
        const composer = overlay.getByTestId("annotation-composer");
        await composer.waitFor();
        assert.equal(await composer.getAttribute("data-docked"), "true");
        await composer.getByRole("textbox").fill("Title too close to the edge on narrow screens.");
        await shoot(shotsDir, "07-narrow-note", { window, page, overlay });
        await composer.getByRole("button", { name: /Stack/ }).click();
        await window.getByText("Title too close to the edge on narrow screens.").waitFor();
        // The comments sit under the page, which keeps its own room above them.
        const geometry = await window.evaluate(() => {
          const pane = document
            .querySelector("[data-browser-pane-conversation] .ml-1")
            ?.getBoundingClientRect();
          const panel = [...document.querySelectorAll("span")]
            .find((node) => node.textContent === "Comments")
            ?.closest(".relative.flex")
            ?.getBoundingClientRect();
          return pane && panel
            ? { paneBottom: pane.bottom, paneHeight: pane.height, panelTop: panel.top }
            : null;
        });
        assert.ok(geometry, "the page box and the comments panel are on screen");
        assert.ok(geometry.panelTop >= geometry.paneBottom - 1, JSON.stringify(geometry));
        assert.ok(geometry.paneHeight >= 128, JSON.stringify(geometry));
        await composer.waitFor({ state: "detached" });
        await shoot(shotsDir, "08-narrow-stacked", { window, page, overlay });

        // An element too, then Send: both go in one message.
        const sentBefore = messages.length;
        await page.locator("#buy").scrollIntoViewIfNeeded();
        const shown = await centre(page.locator("#buy"));
        await overlay.mouse.click(shown.x, shown.y);
        await composer.waitFor();
        assert.equal(await composer.getAttribute("data-docked"), "true");
        await composer.getByRole("textbox").fill("Checkout must stay visible on narrow screens.");
        await shoot(shotsDir, "09-narrow-element-note", { window, page, overlay });
        await Promise.all([
          window.waitForResponse(
            (result) =>
              result.request().method() === "POST" &&
              result.url() === `${backend.serverUrl}/v1/sessions/${backend.sessionId}/events` &&
              result.request().postDataJSON()?.type === "message",
            { timeout: 45_000 },
          ),
          composer.getByRole("button", { name: /Send/ }).click(),
        ]);
        assert.equal(messages.length, sentBefore + 1, "one chat message for the narrow batch");
        const sent = JSON.stringify(messages[sentBefore]);
        assert.ok(sent.includes("Title too close to the edge on narrow screens."), sent);
        assert.ok(sent.includes("Checkout must stay visible on narrow screens."), sent);
        await shoot(shotsDir, "10-narrow-sent", { window, page, overlay });
      },
    );
  },
);
