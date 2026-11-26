import { createContext, useContext, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { isRecord } from "@/lib/toolValue";
import { MCP_APP_VERSION, mcpAppSandboxDocument } from "./mcpAppSandbox";

type RequestId = number | string;
interface Draft {
  id: RequestId;
  text: string;
}
const PROXY_READY = "ui/notifications/sandbox-proxy-ready";

export const McpAppSendContext = createContext<((text: string) => Promise<void>) | null>(null);

function requestId(value: unknown): RequestId | null {
  if (typeof value === "string" && value.length > 0 && value.length <= 128) return value;
  return typeof value === "number" && Number.isSafeInteger(value) ? value : null;
}

function messageText(params: unknown): string | null {
  if (!isRecord(params) || params.role !== "user" || !Array.isArray(params.content)) return null;
  if (params.content.length < 1 || params.content.length > 8) return null;
  const parts: string[] = [];
  for (const part of params.content) {
    if (!isRecord(part) || part.type !== "text" || typeof part.text !== "string") return null;
    if (part.text.length > 2000) return null;
    parts.push(part.text);
  }
  const text = parts.join("\n").trim();
  return text && text.length <= 2000 ? text : null;
}

export function McpAppCard({ tool, html }: { tool: string; html: string }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const draftRef = useRef<Draft | null>(null);
  const submitting = useRef(false);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [sending, setSending] = useState(false);
  const [failed, setFailed] = useState(false);
  const [height, setHeight] = useState(220);
  const send = useContext(McpAppSendContext);
  const canSend = send !== null;
  const sendRef = useRef(send);
  useLayoutEffect(() => {
    sendRef.current = send;
    if (!send) {
      draftRef.current = null;
      setDraft(null);
    }
  }, [send]);
  const srcDoc = useMemo(() => mcpAppSandboxDocument(window.location.origin), []);

  function reply(id: RequestId, body: Record<string, unknown>) {
    frame.current?.contentWindow?.postMessage({ jsonrpc: "2.0", id, ...body }, "*");
  }

  useLayoutEffect(() => {
    let mounted = false;
    let negotiating = false;
    let initialized = false;
    function receive(event: MessageEvent<unknown>) {
      const source = frame.current?.contentWindow;
      const data = event.data;
      if (
        !source ||
        event.source !== source ||
        event.origin !== "null" ||
        !isRecord(data) ||
        data.jsonrpc !== "2.0" ||
        typeof data.method !== "string"
      ) {
        return;
      }
      if (!mounted && data.method === PROXY_READY && data.id === undefined) {
        mounted = true;
        source.postMessage(
          {
            jsonrpc: "2.0",
            method: "ui/notifications/sandbox-resource-ready",
            params: { html },
          },
          "*",
        );
        return;
      }
      if (!mounted) return;
      const id = requestId(data.id);
      if (data.method === "ui/initialize" && id !== null) {
        if (
          negotiating ||
          initialized ||
          !isRecord(data.params) ||
          !isRecord(data.params.appCapabilities) ||
          !isRecord(data.params.appInfo) ||
          typeof data.params.appInfo.name !== "string" ||
          typeof data.params.appInfo.version !== "string" ||
          data.params.protocolVersion !== MCP_APP_VERSION
        ) {
          reply(id, { error: { code: -32602, message: "Invalid initialization" } });
          return;
        }
        negotiating = true;
        reply(id, {
          result: {
            protocolVersion: MCP_APP_VERSION,
            hostInfo: { name: "Omnigent", version: "1.0.0" },
            hostCapabilities: sendRef.current ? { message: { text: {} } } : {},
            hostContext: { displayMode: "inline", availableDisplayModes: ["inline"] },
          },
        });
        return;
      }
      if (data.method === "ui/notifications/initialized" && data.id === undefined) {
        if (negotiating) initialized = true;
        return;
      }
      if (!initialized) return;
      if (
        data.method === "ui/notifications/size-changed" &&
        data.id === undefined &&
        isRecord(data.params) &&
        typeof data.params.height === "number" &&
        Number.isFinite(data.params.height)
      ) {
        setHeight(Math.max(80, Math.min(800, Math.ceil(data.params.height))));
        return;
      }
      if (id === null) return;
      if (data.method === "ping") {
        reply(id, { result: {} });
        return;
      }
      if (data.method !== "ui/message" || !sendRef.current) {
        reply(id, { error: { code: -32601, message: "Method unavailable" } });
        return;
      }
      const text = messageText(data.params);
      if (text === null || draftRef.current !== null) {
        reply(id, { result: { isError: true } });
        return;
      }
      const next = { id, text };
      draftRef.current = next;
      setFailed(false);
      setDraft(next);
    }
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [html]);

  function finish(current: Draft, isError: boolean) {
    reply(current.id, { result: isError ? { isError: true } : {} });
    draftRef.current = null;
    setDraft(null);
  }

  async function submit() {
    const current = draftRef.current;
    const sendMessage = sendRef.current;
    if (!sendMessage || !current || submitting.current) return;
    submitting.current = true;
    setSending(true);
    try {
      await sendMessage(current.text);
      finish(current, false);
    } catch {
      setFailed(true);
      finish(current, true);
    } finally {
      submitting.current = false;
      setSending(false);
    }
  }

  return (
    <section className="not-prose w-full min-w-0 overflow-hidden rounded-md border">
      <div className="truncate border-b px-3 py-2 text-sm font-medium">{tool}</div>
      <iframe
        ref={frame}
        title="MCP App"
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        srcDoc={srcDoc}
        className="block w-full border-0"
        style={{ height }}
      />
      {draft && canSend && (
        <div className="space-y-2 border-t p-3 text-sm">
          <p className="whitespace-pre-wrap break-words">{draft.text}</p>
          <div className="flex flex-wrap gap-2">
            <Button size="sm" disabled={sending} onClick={() => void submit()}>
              Send to chat
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={sending}
              onClick={() => finish(draft, true)}
            >
              Dismiss
            </Button>
          </div>
        </div>
      )}
      {failed && (
        <p role="status" className="px-3 py-2 text-sm text-muted-foreground">
          Could not send the MCP App message.
        </p>
      )}
    </section>
  );
}
