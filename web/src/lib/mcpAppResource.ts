import { isRecord } from "./toolValue";

export interface McpAppResource {
  tool: string;
  html: string;
}

function mcpAppResource(value: unknown): McpAppResource | null {
  if (!isRecord(value)) return null;
  const { tool, html } = value;
  if (
    typeof tool !== "string" ||
    !tool ||
    tool.length > 256 ||
    typeof html !== "string" ||
    !html ||
    new TextEncoder().encode(html).byteLength > 128 * 1024
  ) {
    return null;
  }
  return { tool, html };
}

export function mcpAppFromItem(item: Record<string, unknown>) {
  return item.type === "resource_event" &&
    item.event_type === "session.resource.created" &&
    item.resource_type === "mcp_app"
    ? mcpAppResource(item.resource)
    : null;
}
