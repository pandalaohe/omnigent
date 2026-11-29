// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { parseEvent } from "@/lib/sse";
import type { ConversationItem } from "@/lib/conversationItems";
import { McpAppCard, McpAppSendContext } from "./McpAppCard";

afterEach(cleanup);

describe("MCP App pilot", () => {
  it("shows a live or restored app and keeps a plain result on its original path", () => {
    const resource = { tool: "sample__status", html: "<button>Share status</button>" };
    const item = {
      id: "resource-one",
      response_id: "session-one",
      type: "resource_event",
      event_type: "session.resource.created",
      resource_type: "mcp_app",
      resource,
    };
    expect(parseEvent("response.output_item.done", { item })).toMatchObject({
      type: "mcp_app",
      app: resource,
    });
    const blocks = itemsToBlocks([item as unknown as ConversationItem]);
    expect(buildBubbles(blocks, null)).toMatchObject([
      { kind: "assistant", items: [{ kind: "mcp_app", app: resource }] },
    ]);
    expect(
      parseEvent("response.output_item.done", {
        item: { ...item, type: "function_call_output", call_id: "call-one", output: "Plain text" },
      }),
    ).toMatchObject({ type: "tool_result", callId: "call-one", output: "Plain text" });
  });

  it("only previews a valid message from its own initialized sandbox and sends on confirmation", async () => {
    const send = vi.fn(async (_text: string) => {});
    const html = "<button>Share status</button>";
    render(
      <McpAppSendContext.Provider value={send}>
        <McpAppCard tool="sample__status" html={html} />
      </McpAppSendContext.Provider>,
    );
    const frame = screen.getByTitle<HTMLIFrameElement>("MCP App");
    expect(frame.getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame.srcdoc).toContain("connect-src 'none'");
    expect(frame.srcdoc).toContain("frame-src data:");
    expect(frame.srcdoc).toContain("frame-src 'none'");
    expect(frame.srcdoc).not.toContain(html);
    const appWindow = frame.contentWindow!;
    const reply = vi.spyOn(appWindow, "postMessage").mockImplementation(() => {});
    const dispatch = (data: Record<string, unknown>, source = appWindow, origin = "null") =>
      act(() => {
        window.dispatchEvent(
          new MessageEvent("message", { data: { jsonrpc: "2.0", ...data }, source, origin }),
        );
      });

    const appMessage = {
      method: "ui/message",
      id: 2,
      params: { role: "user", content: [{ type: "text", text: "Sample status is healthy." }] },
    };
    dispatch({ method: "ui/notifications/sandbox-proxy-ready" }, window);
    expect(reply).not.toHaveBeenCalled();
    dispatch({ method: "ui/notifications/sandbox-proxy-ready" });
    expect(reply).toHaveBeenLastCalledWith(
      {
        jsonrpc: "2.0",
        method: "ui/notifications/sandbox-resource-ready",
        params: { html },
      },
      "*",
    );
    dispatch({
      method: "ui/initialize",
      id: 1,
      params: {
        protocolVersion: "2026-01-26",
        appInfo: { name: "Status", version: "1" },
        appCapabilities: {},
      },
    });
    dispatch(appMessage);
    expect(screen.queryByRole("button", { name: "Send to chat" })).toBeNull();
    dispatch({ method: "ui/notifications/initialized" });
    dispatch(appMessage, window);
    dispatch(appMessage, appWindow, "https://example.test");
    dispatch({ ...appMessage, params: { role: "assistant", content: appMessage.params.content } });
    dispatch({ ...appMessage, method: "tools/call" });
    expect(screen.queryByRole("button", { name: "Send to chat" })).toBeNull();

    dispatch(appMessage);
    expect(screen.getByText("Sample status is healthy.")).toBeTruthy();
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Send to chat" }));
    expect(send).toHaveBeenCalledExactlyOnceWith("Sample status is healthy.");
    await waitFor(() =>
      expect(reply).toHaveBeenLastCalledWith({ jsonrpc: "2.0", id: 2, result: {} }, "*"),
    );

    send.mockRejectedValueOnce(new Error("Runner did not accept the message"));
    dispatch({ ...appMessage, id: 3 });
    fireEvent.click(screen.getByRole("button", { name: "Send to chat" }));
    await waitFor(() =>
      expect(reply).toHaveBeenLastCalledWith(
        { jsonrpc: "2.0", id: 3, result: { isError: true } },
        "*",
      ),
    );
  });
});
