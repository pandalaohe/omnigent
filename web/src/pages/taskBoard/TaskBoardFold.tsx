import { useState, type ReactNode } from "react";
import "./taskBoardCard.css";

/** Open folds by id, so a fold stays as the user left it when the card re-renders or reopens. */
const openFolds = new Map<string, boolean>();

/**
 * A collapsible block: the whole summary row toggles it (at least 34 px high). A `lazy` body
 * mounts only while open, so a closed fold that reads data costs no reads.
 */
export function TaskBoardFold({
  id,
  summary,
  defaultOpen = false,
  className = "",
  lazy = false,
  children,
}: {
  id: string;
  summary: ReactNode;
  defaultOpen?: boolean;
  className?: string;
  lazy?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(() => openFolds.get(id) ?? defaultOpen);
  return (
    <details
      className={`tb-fold-block ${className}`.trim()}
      open={open}
      onToggle={(event) => {
        const next = event.currentTarget.open;
        openFolds.set(id, next);
        setOpen(next);
      }}
    >
      <summary>{summary}</summary>
      {(open || !lazy) && <div className="tb-fold-body">{children}</div>}
    </details>
  );
}
