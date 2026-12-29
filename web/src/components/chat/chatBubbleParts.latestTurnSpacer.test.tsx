import { cleanup, render } from "@testing-library/react";
import type * as StickToBottomModule from "use-stick-to-bottom";
import { afterEach, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { LatestTurnSpacer } from "./chatBubbleParts";

vi.mock("use-stick-to-bottom", async (importOriginal) => ({
  ...(await importOriginal<typeof StickToBottomModule>()),
  useStickToBottomContext: () => ({ scrollRef: { current: null } }),
}));

afterEach(() => {
  cleanup();
  document.querySelectorAll("[data-test-scroller]").forEach((element) => element.remove());
  vi.restoreAllMocks();
});

it.each(["user", "assistant"] as const)(
  "waits for the latest %s anchor instead of capturing an older mounted row",
  (kind) => {
    const scrollEl = document.createElement("div");
    scrollEl.dataset.testScroller = "";
    Object.defineProperty(scrollEl, "clientHeight", { value: 600 });
    document.body.append(scrollEl);
    const makeAnchor = (id: string, top: number) => {
      const bubble = document.createElement("div");
      bubble.dataset.role = kind;
      const anchor = kind === "user" ? bubble : document.createElement("div");
      if (kind === "user") bubble.dataset.userMessageId = id;
      else {
        bubble.dataset.responseStableId = id;
        anchor.dataset.testid = "assistant-text-section";
        bubble.append(anchor);
      }
      vi.spyOn(anchor, "getBoundingClientRect").mockReturnValue({ top } as DOMRect);
      return bubble;
    };
    scrollEl.append(makeAnchor("older", 0));
    const anchorBubbles: Bubble[] = ["older", "latest"].map((id) =>
      kind === "user"
        ? { kind: "user", itemId: id, content: [{ type: "input_text", text: id }] }
        : {
            kind: "assistant",
            responseId: id,
            stableId: id,
            lifecycle: "completed",
            error: null,
            items: [{ kind: "text", itemId: id, text: id, final: true }],
          },
    );
    const committedUserIds = new Set(kind === "user" ? ["older", "latest"] : []);
    const spacer = (nonce: number) => (
      <LatestTurnSpacer
        scrollElement={scrollEl}
        conversationId={`spacer-${kind}`}
        committedUserIds={committedUserIds}
        hasCommittedAnchor
        anchorBubbles={anchorBubbles}
        remeasureNonce={nonce}
      />
    );
    const view = render(spacer(0));
    const element = view.container.querySelector<HTMLElement>("[aria-hidden]")!;
    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
      top: 400,
      bottom: 400,
    } as DOMRect);

    const latest = makeAnchor("latest", 50);
    scrollEl.append(latest);
    if (kind === "assistant") {
      const text = latest.firstElementChild!;
      text.remove();
      view.rerender(spacer(1));
      expect(element.style.height).toBe("");
      latest.append(text);
    }
    view.rerender(spacer(2));
    expect(element.style.height).toBe("154px");

    latest.remove();
    view.rerender(spacer(3));
    expect(element.style.height).toBe("154px");
    scrollEl.append(makeAnchor("latest", 70));
    view.rerender(spacer(4));
    expect(element.style.height).toBe("174px");
  },
);

it("keeps top gap at or above the transcript container paddingTop", () => {
  const scrollEl = document.createElement("div");
  scrollEl.dataset.testScroller = "";
  Object.defineProperty(scrollEl, "clientHeight", { value: 874 });
  document.body.append(scrollEl);

  const user = document.createElement("div");
  user.dataset.role = "user";
  user.dataset.userMessageId = "u1";
  vi.spyOn(user, "getBoundingClientRect").mockReturnValue({ top: 118 } as DOMRect);
  scrollEl.append(user);

  const anchorBubbles: Bubble[] = [
    { kind: "user", itemId: "u1", content: [{ type: "input_text", text: "first" }] },
  ];

  const renderWithPadding = (paddingTop: string, id: string, blockCount: number) => {
    const view = render(
      <div style={{ paddingTop }}>
        <LatestTurnSpacer
          scrollElement={scrollEl}
          conversationId={id}
          blockCount={blockCount}
          committedUserIds={new Set(["u1"])}
          hasCommittedAnchor
          anchorBubbles={anchorBubbles}
        />
      </div>,
    );
    const element = view.container.querySelector<HTMLElement>("[aria-hidden]")!;
    return { view, element };
  };

  // Mobile with 62px safe area: paddingTop (118px) exceeds default topGapPx (96px).
  const mobile = renderWithPadding("118px", "spacer-mobile-safe-area", 1);
  vi.spyOn(mobile.element, "getBoundingClientRect").mockReturnValue({
    top: 678,
    bottom: 678,
  } as DOMRect);
  vi.spyOn(mobile.element.parentElement!, "getBoundingClientRect").mockReturnValue({
    bottom: 828,
  } as DOMRect);
  mobile.view.rerender(
    <div style={{ paddingTop: "118px" }}>
      <LatestTurnSpacer
        scrollElement={scrollEl}
        conversationId="spacer-mobile-safe-area"
        blockCount={2}
        committedUserIds={new Set(["u1"])}
        hasCommittedAnchor
        anchorBubbles={anchorBubbles}
      />
    </div>,
  );
  // 874 - (678 - 118) - max(96, 118) - (828 - 678) = 874 - 560 - 118 - 150 = 46px
  expect(mobile.element.style.height).toBe("46px");

  // Desktop: paddingTop (80px) stays below default topGapPx (96px).
  const desktop = renderWithPadding("80px", "spacer-desktop-default", 1);
  vi.spyOn(desktop.element, "getBoundingClientRect").mockReturnValue({
    top: 678,
    bottom: 678,
  } as DOMRect);
  vi.spyOn(desktop.element.parentElement!, "getBoundingClientRect").mockReturnValue({
    bottom: 828,
  } as DOMRect);
  desktop.view.rerender(
    <div style={{ paddingTop: "80px" }}>
      <LatestTurnSpacer
        scrollElement={scrollEl}
        conversationId="spacer-desktop-default"
        blockCount={2}
        committedUserIds={new Set(["u1"])}
        hasCommittedAnchor
        anchorBubbles={anchorBubbles}
      />
    </div>,
  );
  // 874 - (678 - 118) - max(96, 80) - (828 - 678) = 874 - 560 - 96 - 150 = 68px
  expect(desktop.element.style.height).toBe("68px");
});

it("observes the content border box and re-measures on padding-only inset changes", () => {
  const callbacks: (() => void)[] = [];
  const observed: { target: Element; options?: ResizeObserverOptions }[] = [];
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: ResizeObserverCallback) {
        callbacks.push(() => callback([], this as unknown as ResizeObserver));
      }
      observe(target: Element, options?: ResizeObserverOptions) {
        observed.push({ target, options });
      }
      unobserve() {}
      disconnect() {}
    },
  );
  try {
    const scrollEl = document.createElement("div");
    scrollEl.dataset.testScroller = "";
    Object.defineProperty(scrollEl, "clientHeight", { value: 874 });
    document.body.append(scrollEl);

    const user = document.createElement("div");
    user.dataset.role = "user";
    user.dataset.userMessageId = "u1";
    vi.spyOn(user, "getBoundingClientRect").mockReturnValue({ top: 118 } as DOMRect);
    scrollEl.append(user);

    const anchorBubbles: Bubble[] = [
      { kind: "user", itemId: "u1", content: [{ type: "input_text", text: "first" }] },
    ];
    const view = render(
      <div style={{ paddingTop: "118px" }}>
        <LatestTurnSpacer
          scrollElement={scrollEl}
          conversationId="spacer-inset-update"
          committedUserIds={new Set(["u1"])}
          hasCommittedAnchor
          anchorBubbles={anchorBubbles}
        />
      </div>,
    );
    const element = view.container.querySelector<HTMLElement>("[aria-hidden]")!;
    const contentEl = element.parentElement!;
    expect(observed).toContainEqual({ target: contentEl, options: { box: "border-box" } });

    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
      top: 678,
      bottom: 678,
    } as DOMRect);
    vi.spyOn(contentEl, "getBoundingClientRect").mockReturnValue({ bottom: 828 } as DOMRect);
    contentEl.style.paddingTop = "118px";
    for (const cb of callbacks) cb();
    expect(element.style.height).toBe("46px");

    contentEl.style.paddingTop = "130px";
    for (const cb of callbacks) cb();
    expect(element.style.height).toBe("34px");
  } finally {
    vi.unstubAllGlobals();
  }
});
