import { createContext, useContext } from "react";

/** Scoped portal mount root (e.g. a locally themed container overriding `:root` mode). */
export const PortalContainerContext = createContext<HTMLElement | null>(null);

export function usePortalContainer(): HTMLElement | null {
  return useContext(PortalContainerContext);
}
