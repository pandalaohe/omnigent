import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";

type HeaderControlsTarget = { element: HTMLDivElement; sessionId: string | null } | null;
type ShellHeaderSlotTarget = {
  element: HTMLDivElement;
  sessionId: string | null;
  sessionTitle: string | null;
} | null;

const MobileHeaderControlsContext = createContext<{
  target: HeaderControlsTarget;
  setTarget: (target: HeaderControlsTarget) => void;
  shellHeaderTarget: ShellHeaderSlotTarget;
  setShellHeaderTarget: (target: ShellHeaderSlotTarget) => void;
} | null>(null);

export function MobileHeaderControlsProvider({ children }: { children: ReactNode }) {
  const [target, setTarget] = useState<HeaderControlsTarget>(null);
  const [shellHeaderTarget, setShellHeaderTarget] = useState<ShellHeaderSlotTarget>(null);
  const value = useMemo(
    () => ({ target, setTarget, shellHeaderTarget, setShellHeaderTarget }),
    [target, shellHeaderTarget],
  );
  return (
    <MobileHeaderControlsContext.Provider value={value}>
      {children}
    </MobileHeaderControlsContext.Provider>
  );
}

export function PhoneShellHeaderSlot({
  sessionId,
  sessionTitle,
}: {
  sessionId: string | null;
  sessionTitle: string | null;
}) {
  const context = useContext(MobileHeaderControlsContext);
  const setShellHeaderTarget = context?.setShellHeaderTarget;
  const registerTarget = useCallback(
    (element: HTMLDivElement | null) =>
      setShellHeaderTarget?.(element ? { element, sessionId, sessionTitle } : null),
    [setShellHeaderTarget, sessionId, sessionTitle],
  );
  return (
    <div
      ref={registerTarget}
      data-session-id={sessionId}
      data-testid="phone-shell-header-slot"
      className="flex min-w-0 flex-1 items-center gap-1"
    />
  );
}

export function usePhoneShellHeaderSlot(sessionId: string | null) {
  const context = useContext(MobileHeaderControlsContext);
  const target = context?.shellHeaderTarget;
  if (!target || target.sessionId !== sessionId) return null;
  return target;
}

export function MobileHeaderControlsSlot({ sessionId }: { sessionId: string | null }) {
  const context = useContext(MobileHeaderControlsContext);
  const setTarget = context?.setTarget;
  const registerTarget = useCallback(
    (element: HTMLDivElement | null) => setTarget?.(element ? { element, sessionId } : null),
    [setTarget, sessionId],
  );
  return (
    <div
      ref={registerTarget}
      data-session-id={sessionId}
      data-testid="mobile-header-controls-slot"
      className="no-drag pointer-events-auto flex items-center empty:hidden max-md:gap-2"
    />
  );
}

export function MobileHeaderControlPortal({
  sessionId,
  children,
}: {
  sessionId: string | null;
  children: ReactNode;
}) {
  const context = useContext(MobileHeaderControlsContext);
  const isMobile = useIsMobileViewport();
  const target = context?.target;
  if (!isMobile || !target || target.sessionId !== sessionId) return children;
  return createPortal(children, target.element);
}
