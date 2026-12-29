import { createContext, type ReactNode, useContext } from "react";

import type { RenderItem } from "@/lib/renderItems";

export type ElicitationRenderItem = Extract<RenderItem, { kind: "elicitation" }>;

/** Renders an interactive elicitation card only inside live chat transcripts. */
export type ElicitationCardRenderer = (item: ElicitationRenderItem) => ReactNode;

export const ElicitationCardContext = createContext<ElicitationCardRenderer | undefined>(undefined);

/** Returns the live elicitation card renderer, or `undefined` in read-only viewers. */
export function useElicitationCardRenderer(): ElicitationCardRenderer | undefined {
  return useContext(ElicitationCardContext);
}
