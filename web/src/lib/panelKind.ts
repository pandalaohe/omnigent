// Content kinds for the desktop right Workspace rail and pure classification
// from the rail's active view.

import { isImageFile, isModelFile, isPdfFile } from "@/shell/codeViewerHelpers";
import type { RightRailTab } from "@/shell/railTabs";
import type { WorkspaceActiveView } from "@/shell/workspaceActiveView";
import { isVideoFile } from "@/lib/video";

export const PANEL_KINDS = [
  "files",
  "changes",
  "github",
  "tasks",
  "subagents",
  "archive",
  "content-search",
  "sidechat",
  "terminal",
  "file",
  "html",
  "pdf",
  "media",
  "browser",
  "gadget",
] as const;

export type PanelKind = (typeof PANEL_KINDS)[number];

export type PanelKindFamily = "normal" | "wide" | "browser";

const PANEL_KIND_SET: ReadonlySet<string> = new Set(PANEL_KINDS);

export const PANEL_KIND_LABELS: Readonly<Record<PanelKind, string>> = {
  files: "Files",
  changes: "Changes",
  github: "Pull Requests",
  tasks: "Tasks",
  subagents: "Agents",
  archive: "Archive",
  "content-search": "Go to file",
  sidechat: "Side chat",
  terminal: "Shell",
  file: "File",
  html: "HTML preview",
  pdf: "PDF",
  media: "Media",
  browser: "Browser",
  gadget: "Gadget",
};

export function isPanelKind(value: unknown): value is PanelKind {
  return typeof value === "string" && PANEL_KIND_SET.has(value);
}

/** Fallback width family for a panel kind when the kind has no remembered width of its own. */
export function panelKindFamily(kind: PanelKind): PanelKindFamily {
  switch (kind) {
    case "browser":
    case "gadget":
      return "browser";
    case "file":
    case "html":
    case "pdf":
    case "media":
      return "wide";
    default:
      return "normal";
  }
}

/** Whether `kind` displays wide content whose middle column stays locked on window resize. */
export function isWidePanelKind(kind: PanelKind): boolean {
  return panelKindFamily(kind) !== "normal";
}

/** Classify an opened file path and active surface into its document/media panel kind. */
export function classifyFilePanelKind(
  path: string,
  options?: { contentType?: string | null; htmlPreview?: boolean },
): "html" | "pdf" | "media" | "file" {
  if (options?.htmlPreview) return "html";
  const contentType = options?.contentType;
  if (isPdfFile(path, contentType)) return "pdf";
  if (
    isImageFile(path, contentType) ||
    isVideoFile(path, contentType) ||
    isModelFile(path, contentType)
  ) {
    return "media";
  }
  return "file";
}

export interface ClassifyWorkspacePanelInput {
  pending: boolean;
  previousKind: PanelKind | null;
  rightRailTab: RightRailTab | null;
  activeView: WorkspaceActiveView;
  fileContentType?: string | null;
  htmlPreview?: boolean;
}

/**
 * Pure classifier over WorkspacePanel's render precedence.
 * Pending preserves the previous kind; empty returns null.
 */
export function classifyWorkspacePanelKind({
  pending,
  previousKind,
  rightRailTab,
  activeView,
  fileContentType,
  htmlPreview,
}: ClassifyWorkspacePanelInput): PanelKind | null {
  if (pending) return previousKind;
  if (activeView.terminalKey !== null) return "terminal";
  if (activeView.filePath !== null) {
    return classifyFilePanelKind(activeView.filePath, {
      contentType: fileContentType,
      htmlPreview,
    });
  }
  if (rightRailTab === "archive") return "archive";
  switch (activeView.scope) {
    case "sidechat":
      return "sidechat";
    case "browser":
      return "browser";
    case "github":
      return "github";
    case "tasks":
      return "tasks";
    case "subagents":
      return "subagents";
    case "empty":
      return null;
    case "content-search":
      return "content-search";
    case "files":
      return activeView.flat ? "changes" : "files";
  }
}
