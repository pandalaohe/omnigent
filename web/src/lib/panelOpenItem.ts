import type { ConversationItem } from "@/lib/conversationItems";
import { isRecord } from "@/lib/toolValue";

/** The path accepted by the artifact open route, with the host base made explicit. */
export function panelOpenPath(value: unknown, base?: unknown): string | null {
  if (typeof value !== "string" || value.includes("\\") || value.includes("\0")) {
    return null;
  }
  const absolute = base === "host" || value.startsWith("/");
  const path = absolute ? value.replace(/^\/+/, "") : value;
  if (path.split("/").some((segment) => !segment || segment === "." || segment === "..")) {
    return null;
  }
  return absolute ? `/${path}` : path;
}

export function panelOpenItemPath(item: ConversationItem): string | null {
  if (
    item.type !== "resource_event" ||
    !("event_type" in item) ||
    item.event_type !== "artifact.open_request" ||
    !("resource_type" in item) ||
    item.resource_type !== "panel_open" ||
    !("resource" in item) ||
    !isRecord(item.resource)
  ) {
    return null;
  }
  return panelOpenPath(item.resource.path);
}
