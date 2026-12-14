import { useRef } from "react";
import { useRememberedPaneWidth } from "@/hooks/useRememberedPaneWidth";
import { t } from "./taskBoardText";

export function useTaskBoardPaneWidth(pane: "tasks" | "documents") {
  const container = useRef<HTMLDivElement>(null);
  const resize = useRememberedPaneWidth(
    {
      preference: pane === "tasks" ? "taskBoardTreeWidthPx" : "taskBoardDocsTreeWidthPx",
      defaultWidth: pane === "tasks" ? 300 : 272,
      minWidth: 200,
      maxWidth: 480,
      roomIn: () => 480,
      label: t("tree.resize"),
      keyboardStep: 16,
      largeKeyboardStep: 32,
    },
    container,
    null,
  );
  return { container, resize };
}
