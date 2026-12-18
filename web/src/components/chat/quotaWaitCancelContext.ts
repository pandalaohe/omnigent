import { createContext, type ReactNode, useContext } from "react";

/** Renders the interactive cancel-wait control only inside live chat transcripts. */
export type QuotaWaitCancelRenderer = (conversationId: string, quotaCutId: string) => ReactNode;

export const QuotaWaitCancelContext = createContext<QuotaWaitCancelRenderer | undefined>(undefined);

/** Returns the live-chat cancel-wait renderer, or `undefined` in read-only viewers. */
export function useQuotaWaitCancelRenderer(): QuotaWaitCancelRenderer | undefined {
  return useContext(QuotaWaitCancelContext);
}
