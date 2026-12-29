import type { ReactNode } from "react";

import { ElicitationCard } from "./ApprovalCard";
import { ElicitationCardContext, type ElicitationCardRenderer } from "./elicitationRendererContext";

const renderLiveElicitation: ElicitationCardRenderer = (item) => <ElicitationCard item={item} />;

/** Provides interactive approval/question card rendering for live chat transcripts. */
export function LiveElicitationProvider({ children }: { children: ReactNode }) {
  return (
    <ElicitationCardContext.Provider value={renderLiveElicitation}>
      {children}
    </ElicitationCardContext.Provider>
  );
}
