import { afterEach, describe, expect, it } from "vitest";
import {
  MESSAGE_QUERY_PARAM,
  MESSAGE_REQUEST_PARAM,
  buildMessageDeepLink,
  buildSessionMessageDeepLink,
  findMessageElement,
  messageDeepLinkParams,
} from "./messageDeepLink";

afterEach(() => {
  document.body.innerHTML = "";
});

describe("buildMessageDeepLink", () => {
  it("targets the bubble's segment under the current mount", () => {
    const url = new URL(buildMessageDeepLink("msg", "https://app.example/embed/c/a?debug=1", "b"));
    expect(url.pathname).toBe("/embed/c/b");
    expect(url.searchParams.get("debug")).toBe("1");
    expect(url.searchParams.get("message")).toBe("msg");
  });
  it("sets ?message= on the session URL and preserves other params", () => {
    const link = buildMessageDeepLink(
      "msg_abc",
      "https://app.example/c/conv_1?debug=1&file=README.md",
    );
    const url = new URL(link);
    expect(url.pathname).toBe("/c/conv_1");
    expect(url.searchParams.get(MESSAGE_QUERY_PARAM)).toBe("msg_abc");
    expect(url.searchParams.get("debug")).toBe("1");
    expect(url.searchParams.get("file")).toBe("README.md");
  });

  it("replaces an existing message param", () => {
    const link = buildMessageDeepLink("msg_new", "https://app.example/c/conv_1?message=msg_old");
    expect(new URL(link).searchParams.get(MESSAGE_QUERY_PARAM)).toBe("msg_new");
  });
});

describe("buildSessionMessageDeepLink", () => {
  it("always points at the target session path even when called from task board", () => {
    window.history.replaceState({}, "", "/frame/task-board#tab=routes");
    const link = buildSessionMessageDeepLink("conv 1", "msg_42", "https://app.example");
    const url = new URL(link);
    expect(url.origin).toBe("https://app.example");
    expect(url.pathname).toBe("/c/conv%201");
    expect(url.searchParams.get(MESSAGE_QUERY_PARAM)).toBe("msg_42");
    expect(url.hash).toBe("");
  });
  it("rebased mount prefix is preserved when rebasePath is supplied", () => {
    window.history.replaceState({}, "", "/mount/frame/task-board#tab=routes");
    const link = buildSessionMessageDeepLink("conv 1", "msg_42", {
      origin: "https://app.example",
      rebasePath: (path) => `/mount${path}`,
    });
    const url = new URL(link);
    expect(url.origin).toBe("https://app.example");
    expect(url.pathname).toBe("/mount/c/conv%201");
    expect(url.searchParams.get(MESSAGE_QUERY_PARAM)).toBe("msg_42");
    expect(url.hash).toBe("");
  });
});

describe("findMessageElement", () => {
  it("returns the element stamped with data-message-id", () => {
    document.body.innerHTML = `<div data-message-id="m1">hi</div>`;
    expect(findMessageElement("m1")?.textContent).toBe("hi");
    expect(findMessageElement("missing")).toBeNull();
  });
});

describe("messageDeepLinkParams", () => {
  it("names the message and marks each request, so asking again scrolls again", () => {
    const first = messageDeepLinkParams(new URLSearchParams("panel=tasks"), "journal-e2");
    expect(first.get(MESSAGE_QUERY_PARAM)).toBe("journal-e2");
    expect(first.get("panel")).toBe("tasks");
    expect(first.get(MESSAGE_REQUEST_PARAM)).toMatch(/^\d+$/);
  });

  it("finds the newest of several markers with one ID", () => {
    document.body.innerHTML = `<div data-message-id="todo-7-started">old</div><div data-message-id="todo-7-started">new</div>`;
    expect(findMessageElement("todo-7-started")?.textContent).toBe("new");
  });
});
