import { useEffect, useRef } from "react";
import { toast } from "sonner";
import type { SessionTasksView } from "./useSessionTasks";
import { useTaskWaits } from "./useTaskWaits";
import "./taskFrames.css";

export function useTaskFrames(
  session: string | null,
  tasks: SessionTasksView,
  root?: HTMLElement | null,
) {
  const { waits, unavailable } = useTaskWaits(session, tasks);
  const targets = JSON.stringify(
    [...waits.values()].filter((wait) => wait.opened).map((wait) => wait.target),
  );
  const opened = useRef(new Set<string>());
  useEffect(() => {
    const anchors = new Set<string>(JSON.parse(targets));
    opened.current = anchors;
    if (!root || !anchors.size) return;
    const mark = (node: HTMLElement) => {
      if (node.dataset.messageId && anchors.has(node.dataset.messageId)) {
        node.dataset.taskWait = "Needs your action";
      }
    };
    const visit = (node: Node) => {
      if (!(node instanceof HTMLElement)) return;
      mark(node);
      node.querySelectorAll<HTMLElement>("[data-message-id]").forEach(mark);
    };
    visit(root);
    // Only visit inserted subtrees when virtualization remounts an older message.
    const observer = new MutationObserver((changes) => {
      for (const change of changes) change.addedNodes.forEach(visit);
    });
    observer.observe(root, { subtree: true, childList: true });
    return () => {
      observer.disconnect();
      root
        .querySelectorAll<HTMLElement>("[data-task-wait]")
        .forEach((node) => delete node.dataset.taskWait);
    };
  }, [root, targets]);
  return (target: string, element: Element | null, pageFailed = false) => {
    if (!opened.current.has(target)) return;
    if (element instanceof HTMLElement) {
      if (!element.hasAttribute("tabindex")) element.tabIndex = -1;
      element.focus({ preventScroll: true });
    } else if (pageFailed) {
      toast.error("Couldn't load older messages. Try again.");
    } else {
      unavailable(target);
      toast.error("Original message unavailable. Reply in chat or check your Inbox.");
    }
  };
}
