// Browser page annotation as file previews do it: the page anchor, and the Annotate tool
// that takes a click or a box, holds it in the shared note box, and stacks or sends it.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createRef, type MutableRefObject } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { decodeElementAnchor } from "@/shell/annotationAnchor";
import { resetDesignTools, tabTools } from "../core/designToolsStore";
import { DesktopDesignTools } from "../DesktopDesignTools";
import { useChatStore } from "@/store/chatStore";
import { BrowserCommentSender, BrowserCommentsPanel } from "./BrowserComments";
import {
  browserAnnotationLabel,
  buildBrowserAnchor,
  elementSelector,
  viewportFraction,
} from "./browserAnchor";
import { browserCommentPath } from "./commentPath";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  authenticatedFetch: vi.fn(),
}));
vi.mock("@/lib/filesApi", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  uploadFile: vi.fn(async () => ({ id: "file_crop", filename: "annotation.jpg" })),
}));
const sender = vi.hoisted(() => ({
  mutateAsync: vi.fn(async (_payload: unknown) => ({ delivered: true })),
  mutate: vi.fn(),
  isPending: false,
}));
vi.mock("@/hooks/CommentSenderContext", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useOptionalCommentSender: () => sender,
}));
const crops = vi.hoisted(() => vi.fn());
vi.mock("@/shell/annotate/surfaceCrop", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  cropSurfaceRegion: (_source: unknown, width: number, height: number, box: unknown) => {
    crops(width, height, box);
    return { dataUrl: "data:image/jpeg;base64,/9j/4AAQ", width: 120, height: 80 };
  },
}));
vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
// jsdom has no canvas: the page capture comes back as the shell's file.
vi.mock("../desktopCapture", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  drawingScreenshot: async () => new File(["png"], "page.png", { type: "image/png" }),
}));

const VIEW = "conv_1";
const URL_SHOWN = "https://shop.example.com/cart?token=secret#top";
const PAGE = "https://shop.example.com/cart";
const PNG = "data:image/png;base64,iVBORw0KGgo=";
const HIT = {
  element: { tag: "BUTTON", id: "checkout", classes: "btn primary wide extra", text: "Checkout" },
  rect: { x: 100, y: 200, width: 120, height: 40 },
};

describe("browserAnchor", () => {
  it("keeps a page under its http(s) address without credentials, query or fragment", () => {
    expect(browserCommentPath("https://user:pw@example.com/a/b?q=1#x")).toBe(
      "https://example.com/a/b",
    );
    expect(browserCommentPath("http://localhost:8080/")).toBe("http://localhost:8080/");
    expect(browserCommentPath("file:///tmp/page.html")).toBe("");
    expect(browserCommentPath("about:blank")).toBe("");
    expect(browserCommentPath("not a url")).toBe("");
  });

  it("reads the shell's own '#id' and '.a.b' forms without doubling them", () => {
    const shell = {
      tag: "button",
      id: "#buy",
      classes: ".btn.primary.wide.extra",
      text: "Checkout",
    };
    expect(elementSelector(shell)).toBe("button#buy.btn.primary.wide");
    const anchor = buildBrowserAnchor({
      url: PAGE,
      kind: "element",
      box: { x: 1, y: 2, w: 3, h: 4 },
      hit: { element: shell, rect: { x: 1, y: 2, width: 3, height: 4 } },
      viewport: { width: 800, height: 600 },
    });
    expect(anchor?.target).toMatchObject({ id: "buy", css: "button#buy.btn.primary.wide" });
  });

  it("names an element by tag, id and its first three classes", () => {
    expect(elementSelector(HIT.element)).toBe("button#checkout.btn.primary.wide");
    expect(elementSelector({ tag: "DIV" })).toBe("div");
  });

  it("turns a viewport box into clamped fractions, or nothing when it is off screen", () => {
    expect(
      viewportFraction({ x: 100, y: 50, w: 200, h: 100 }, { width: 400, height: 200 }),
    ).toEqual({ x: 0.25, y: 0.25, w: 0.5, h: 0.5 });
    expect(viewportFraction({ x: -50, y: 0, w: 100, h: 100 }, { width: 100, height: 100 })).toEqual(
      { x: 0, y: 0, w: 0.5, h: 1 },
    );
    expect(
      viewportFraction({ x: 500, y: 0, w: 10, h: 10 }, { width: 100, height: 100 }),
    ).toBeNull();
  });

  it("builds an element anchor with the page address and the element's address", () => {
    const anchor = buildBrowserAnchor({
      url: URL_SHOWN,
      kind: "element",
      box: { x: 100, y: 200, w: 120, h: 40 },
      hit: HIT,
      viewport: { width: 800, height: 600 },
    });
    expect(anchor).toMatchObject({
      kind: "element",
      page: { url: PAGE, vw: 800, vh: 600 },
      target: {
        label: 'BUTTON "Checkout"',
        css: "button#checkout.btn.primary.wide",
        tag: "button",
        id: "checkout",
        text: "Checkout",
      },
      rect: { x: 100, y: 200, w: 120, h: 40 },
      region: null,
    });
  });

  it("builds a region anchor named by the element at its centre, and refuses non-web pages", () => {
    const box = { x: 10, y: 20, w: 300, h: 150 };
    const viewport = { width: 800, height: 600 };
    const anchor = buildBrowserAnchor({ url: PAGE, kind: "region", box, hit: HIT, viewport });
    expect(anchor).toMatchObject({
      kind: "region",
      target: { label: 'page region near BUTTON "Checkout"', css: "" },
      rect: box,
      region: box,
    });
    expect(browserAnnotationLabel("region", null)).toBe("page region");
    expect(
      buildBrowserAnchor({ url: "about:blank", kind: "region", box, hit: null, viewport }),
    ).toBeNull();
  });
});

// ── The Annotate tool, stacking ──────────────────────────

interface Call {
  op: string;
  [key: string]: unknown;
}

function fakeShell() {
  const calls: Call[] = [];
  let openings = 0;
  const bridge = {
    browserDesignTools: vi.fn(async (args: Call) => {
      calls.push(args);
      if (args.op === "start") {
        openings += 1;
        return {
          ok: true,
          session: `open_${openings}`,
          frame: `omnigent-design-tools:open_${openings}`,
        };
      }
      if (args.op === "capture") {
        return {
          ok: true,
          png: PNG,
          width: 1600,
          height: 1200,
          viewport: { width: 800, height: 600 },
        };
      }
      if (args.op === "hitTest") return { ok: true, result: JSON.stringify(HIT) };
      return { ok: true };
    }),
    onBrowserDesignToolsEvent: () => () => undefined,
  };
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
  return { ops: (op: string) => calls.filter((call) => call.op === op) };
}

function fakeOverlay() {
  const opened: Window[] = [];
  vi.spyOn(window, "open").mockImplementation(() => {
    const frame = document.createElement("iframe");
    document.body.append(frame);
    const win = frame.contentWindow!;
    Object.defineProperty(win, "close", { value: vi.fn() });
    // jsdom lays nothing out: the overlay's layers have the page's size.
    const Element = (win as unknown as { HTMLElement: typeof HTMLElement }).HTMLElement;
    Element.prototype.getBoundingClientRect = () =>
      ({
        x: 0,
        y: 0,
        left: 0,
        top: 0,
        width: 800,
        height: 600,
        right: 800,
        bottom: 600,
      }) as DOMRect;
    Object.defineProperty(win, "innerWidth", { value: 800, configurable: true });
    Object.defineProperty(win, "innerHeight", { value: 600, configurable: true });
    opened.push(win);
    return win;
  });
  return { view: () => within(opened.at(-1)!.document.body), win: () => opened.at(-1)! };
}

interface Saved {
  path: string;
  body: string;
  anchor_content: string;
  start_index: number;
}

/** The comments API: lists what was saved, saves what is posted. */
function fakeComments() {
  const saved: (Saved & { id: string; status: string })[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = String(input);
    if (init?.method === "POST" && url.endsWith("/comments")) {
      const body = JSON.parse(String(init.body)) as Saved;
      const row = { ...body, id: `c${saved.length + 1}`, status: "draft" };
      saved.push(row);
      return new Response(JSON.stringify({ ...row, end_index: body.start_index, created_at: 1 }));
    }
    return new Response(JSON.stringify({ comments: [], next_cursor: null }));
  });
  return saved;
}

const settle = () =>
  act(async () => {
    for (let turn = 0; turn < 8; turn += 1) {
      // oxlint-disable-next-line no-await-in-loop -- let queued work run, turn by turn
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    }
  });

function renderTools(onStacked = vi.fn()) {
  const container = createRef<HTMLDivElement>() as MutableRefObject<HTMLDivElement | null>;
  const box = (element: HTMLDivElement | null) => {
    container.current = element;
    if (element) element.getBoundingClientRect = () => ({ width: 800, height: 600 }) as DOMRect;
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <div ref={box} />
      <DesktopDesignTools
        viewId={VIEW}
        hasView
        url={URL_SHOWN}
        container={container}
        stackAnnotations
        onAnnotationStacked={onStacked}
      />
    </QueryClientProvider>,
  );
  return onStacked;
}

async function openAnnotate() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Annotate an element" }));
  });
  await settle();
}

beforeEach(() => {
  resetDesignTools();
  sender.mutateAsync.mockClear();
  crops.mockClear();
  // jsdom decodes no images: the page capture "decodes" at its backing size.
  Object.defineProperty(HTMLImageElement.prototype, "decode", {
    value: () => Promise.resolve(),
    configurable: true,
  });
  vi.spyOn(HTMLImageElement.prototype, "naturalWidth", "get").mockReturnValue(1600);
  vi.spyOn(HTMLImageElement.prototype, "naturalHeight", "get").mockReturnValue(1200);
});
afterEach(() => {
  cleanup();
  delete (HTMLImageElement.prototype as { decode?: unknown }).decode;
  vi.restoreAllMocks();
  for (const frame of document.querySelectorAll("iframe")) frame.remove();
  delete (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop;
});

describe("DesktopDesignTools: Annotate with stacking", () => {
  it("stacks a dragged box with its crop, then sends it with a clicked element as one batch", async () => {
    fakeShell();
    const overlay = fakeOverlay();
    const saved = fakeComments();
    const onStacked = renderTools();
    await openAnnotate();
    const view = overlay.view();
    expect(view.getByText("Click an element or drag a box")).toBeTruthy();

    // A drag of more than 4 px is a box.
    const layer = view.getByTestId("region-select-layer");
    fireEvent.pointerDown(layer, { pointerId: 1, clientX: 80, clientY: 60 });
    fireEvent.pointerMove(layer, { pointerId: 1, clientX: 280, clientY: 210 });
    fireEvent.pointerUp(layer, { pointerId: 1, clientX: 400, clientY: 360 });
    await settle();
    const composer = view.getByTestId("annotation-composer");
    expect(within(composer).getByText('page region near BUTTON "Checkout"')).toBeTruthy();
    expect(crops).toHaveBeenCalledWith(1600, 1200, { x: 0.1, y: 0.1, w: 0.4, h: 0.5 });
    fireEvent.change(within(composer).getByRole("textbox"), { target: { value: "Too tight" } });
    await act(async () => {
      fireEvent.click(within(composer).getByRole("button", { name: /Stack/ }));
    });
    await settle();

    expect(saved).toHaveLength(1);
    expect(saved[0]).toMatchObject({ path: PAGE, body: "Too tight" });
    expect(decodeElementAnchor(saved[0]!.anchor_content)).toMatchObject({
      kind: "region",
      page: { url: PAGE },
      region: { x: 80, y: 60, w: 320, h: 300 },
      screenshot: { file_id: "file_crop", width: 120, height: 80 },
    });
    expect(onStacked).toHaveBeenCalledTimes(1);
    expect(sender.mutateAsync).not.toHaveBeenCalled();
    // The tool stays open for the next pick.
    expect(tabTools(VIEW).tool).toBe("annotate");
    expect(view.queryByTestId("annotation-composer")).toBeNull();

    // A press that doesn't travel is a click on the element under it.
    fireEvent.pointerDown(layer, { pointerId: 2, clientX: 150, clientY: 220 });
    fireEvent.pointerUp(layer, { pointerId: 2, clientX: 151, clientY: 221 });
    await settle();
    const second = view.getByTestId("annotation-composer");
    expect(within(second).getByText('BUTTON "Checkout"')).toBeTruthy();
    fireEvent.change(within(second).getByRole("textbox"), { target: { value: "Make it green" } });
    await act(async () => {
      fireEvent.click(within(second).getByRole("button", { name: /Send/ }));
    });
    await settle();

    expect(saved).toHaveLength(2);
    expect(decodeElementAnchor(saved[1]!.anchor_content)).toMatchObject({
      kind: "element",
      target: { css: "button#checkout.btn.primary.wide" },
      rect: { x: 100, y: 200, w: 120, h: 40 },
    });
    expect(sender.mutateAsync).toHaveBeenCalledTimes(1);
    expect(sender.mutateAsync.mock.calls[0]![0]).toMatchObject({ comment_ids: ["c1", "c2"] });
    expect(onStacked).toHaveBeenCalledTimes(1);
  });

  it("drops the note box on Escape and keeps the tool open", async () => {
    fakeShell();
    const overlay = fakeOverlay();
    const saved = fakeComments();
    renderTools();
    await openAnnotate();
    const view = overlay.view();
    const layer = view.getByTestId("region-select-layer");
    fireEvent.pointerDown(layer, { pointerId: 1, clientX: 150, clientY: 220 });
    fireEvent.pointerUp(layer, { pointerId: 1, clientX: 150, clientY: 220 });
    await settle();
    const textbox = within(view.getByTestId("annotation-composer")).getByRole("textbox");
    await act(async () => {
      fireEvent.keyDown(textbox, { key: "Escape" });
    });
    await settle();
    expect(view.queryByTestId("annotation-composer")).toBeNull();
    expect(tabTools(VIEW).tool).toBe("annotate");
    expect(saved).toHaveLength(0);
  });
});

describe("BrowserComments", () => {
  function renderPanel(stacked: boolean) {
    vi.mocked(authenticatedFetch).mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            comments: [
              {
                id: "c1",
                conversation_id: VIEW,
                path: PAGE,
                start_index: 0,
                end_index: 0,
                body: "Cards too tight",
                status: "draft",
                created_at: 1,
                updated_at: 1,
                anchor_content: null,
              },
            ],
            next_cursor: null,
          }),
        ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <BrowserCommentsPanel sessionId={VIEW} path={PAGE} stacked={stacked} />
      </QueryClientProvider>,
    );
  }

  /** The shared panel's root: the element holding its "Comments" header. */
  const panelRoot = () => screen.getByText("Comments").closest(".relative.flex") as HTMLElement;

  it("lists the page's notes beside the page, keeping the page's room, with no dead click", async () => {
    renderPanel(false);
    const card = await screen.findByText("Cards too tight");
    expect(panelRoot().className).toContain("max-w-[calc(100%-240px)]");
    expect(card.closest(".cursor-pointer")).toBeNull();
  });

  it("stacks under the page in a narrow pane, at full width and with no resize handle", async () => {
    vi.spyOn(window, "innerWidth", "get").mockReturnValue(1600);
    renderPanel(true);
    await screen.findByText("Cards too tight");
    const root = panelRoot();
    expect(root.className).toContain("!h-64");
    expect(root.style.width).toBe("");
    expect(root.querySelector(".cursor-col-resize")).toBeNull();
  });

  it("binds no sender without the app's query client, even with an agent bound", () => {
    useChatStore.setState({ boundAgentId: "agent_1" });
    try {
      expect(() =>
        render(
          <BrowserCommentSender sessionId={VIEW}>
            <span>tools</span>
          </BrowserCommentSender>,
        ),
      ).not.toThrow();
      expect(screen.getByText("tools")).toBeTruthy();
    } finally {
      useChatStore.setState({ boundAgentId: null });
    }
  });
});
