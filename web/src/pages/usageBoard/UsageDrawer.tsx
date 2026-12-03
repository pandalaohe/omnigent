import { useEffect, useRef, useState, type ReactNode } from "react";
import * as DialogPrimitive from "radix-ui/dialog";
import { XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { usePortalContainer } from "@/components/ui/portalContainer";
import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import { useUsageThemeScope } from "./usageThemeScope";

interface UsageDrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  theme?: "dark" | "light";
  testId: string;
  title: ReactNode;
  description: string;
  closeLabel: string;
  fallbackFocus: string;
  actions?: ReactNode;
  children: ReactNode;
}

function useIsDesktopDrawer(): boolean {
  const [desktop, setDesktop] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(min-width: 1024px)").matches
      : true,
  );

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const query = window.matchMedia("(min-width: 1024px)");
    const update = () => setDesktop(query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);

  return desktop;
}

export function UsageDrawer({
  open,
  onOpenChange,
  theme,
  testId,
  title,
  description,
  closeLabel,
  fallbackFocus,
  actions,
  children,
}: UsageDrawerProps) {
  const isDesktop = useIsDesktopDrawer();
  const portalContainer = usePortalContainer();
  const themeScope = useUsageThemeScope(theme);
  const swipeStartX = useRef<number | null>(null);
  const isOpenRef = useRef(open);
  isOpenRef.current = open;
  const wasOpenRef = useRef(false);
  const shouldRestoreFocusRef = useRef(false);
  const openerRef = useRef<HTMLElement | null>(null);

  // Capture whichever element triggered the URL-driven drawer on open so close
  // restores focus once without losing the reference if `modal` swaps mid-open.
  if (open && !wasOpenRef.current && typeof document !== "undefined") {
    shouldRestoreFocusRef.current = true;
    const active = document.activeElement;
    openerRef.current = active instanceof HTMLElement && active !== document.body ? active : null;
  }
  wasOpenRef.current = open;

  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange} modal={!isDesktop}>
      <DialogPrimitive.Portal container={portalContainer ?? getEmbedRoot() ?? undefined}>
        {!isDesktop && open ? <DialogPrimitive.Overlay className="usage-drawer-backdrop" /> : null}
        <DialogPrimitive.Content
          data-testid={testId}
          className={cn("usage-drawer usage-palette", theme)}
          data-theme={themeScope.dataTheme}
          style={themeScope.style}
          onInteractOutside={(event) => {
            if (isDesktop) event.preventDefault();
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            // Restore focus at most once per actual close even if an unmount/remount
            // cleanup fires alongside closing across the 1024px breakpoint.
            if (isOpenRef.current || !shouldRestoreFocusRef.current) return;
            shouldRestoreFocusRef.current = false;
            const target =
              openerRef.current && openerRef.current.isConnected
                ? openerRef.current
                : document.querySelector<HTMLElement>(fallbackFocus);
            target?.focus();
            openerRef.current = null;
          }}
        >
          <div
            className="usage-drawer-header"
            onPointerDown={(event) => {
              swipeStartX.current = event.clientX;
            }}
            onPointerUp={(event) => {
              const startX = swipeStartX.current;
              swipeStartX.current = null;
              if (startX !== null && event.clientX - startX > 48) {
                onOpenChange(false);
              }
            }}
            onPointerCancel={() => {
              swipeStartX.current = null;
            }}
          >
            <div>
              <DialogPrimitive.Title className="text-base font-semibold">
                {title}
              </DialogPrimitive.Title>
              <DialogPrimitive.Description className="sr-only">
                {description}
              </DialogPrimitive.Description>
            </div>
            <div className="flex items-center gap-1">
              {actions}
              <DialogPrimitive.Close asChild>
                <Button type="button" variant="ghost" size="icon" aria-label={closeLabel}>
                  <XIcon className="size-4" aria-hidden="true" />
                </Button>
              </DialogPrimitive.Close>
            </div>
          </div>

          <div className="usage-drawer-body">{children}</div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}
