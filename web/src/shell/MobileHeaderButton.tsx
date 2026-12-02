import { createContext, forwardRef, useContext, type ComponentPropsWithoutRef } from "react";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import { Button } from "@/components/ui/button";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { cn } from "@/lib/utils";

type MobileHeaderSurface = "glass" | "flat";

const MobileHeaderButtonGroupContext = createContext(false);

export function MobileHeaderButtonGroup({
  children,
  className,
  surface = "glass",
  ...props
}: ComponentPropsWithoutRef<"div"> & {
  surface?: MobileHeaderSurface;
}) {
  const isMobile = useIsMobileViewport();
  const isFlat = surface === "flat";
  return (
    <MobileHeaderButtonGroupContext.Provider value={isMobile}>
      <div
        {...props}
        data-mobile-header-group=""
        data-mobile-header-surface={surface}
        className={cn(
          className,
          isMobile &&
            (isFlat
              ? "relative flex h-9 items-center px-0 [&:not(:has(button))]:hidden"
              : "relative isolate h-9 rounded-[18px] px-1.5 [&:not(:has(button))]:hidden"),
        )}
      >
        {isMobile && !isFlat && <OmniGlassSurface borderRadius={18} className="-z-10" />}
        {children}
      </div>
    </MobileHeaderButtonGroupContext.Provider>
  );
}

/** Keep the native button as the Radix trigger and layer glass behind its icon. */
export const MobileHeaderButton = forwardRef<
  HTMLButtonElement,
  Omit<ComponentPropsWithoutRef<typeof Button>, "asChild"> & {
    glass?: boolean;
    /** Size to the content (with a 44px touch target) for triggers that hold more than one icon. */
    fit?: boolean;
  }
>(function MobileHeaderButton(
  { children, className, size, variant, glass = true, fit = false, ...props },
  ref,
) {
  const isMobile = useIsMobileViewport();
  const grouped = useContext(MobileHeaderButtonGroupContext);
  return (
    <Button
      {...props}
      ref={ref}
      size={isMobile ? "icon" : size}
      variant={isMobile ? "ghost" : variant}
      className={cn(
        className,
        // Standalone 36px circles keep a 44px hit area via ::after; grouped buttons keep a
        // distinct 44px horizontal box with vertical-only ::after expansion so adjacent taps never overlap.
        isMobile &&
          cn(
            "relative min-h-0! min-w-0! rounded-full border-none bg-transparent p-0 shadow-none [--icon-container-default:18px] hover:bg-transparent active:transform-none! aria-expanded:bg-transparent dark:hover:bg-transparent after:pointer-events-auto after:absolute after:content-['']",
            grouped ? "h-8! w-11! after:-inset-y-1.5 after:inset-x-0" : "size-9! after:-inset-1",
          ),
        isMobile &&
          fit &&
          "h-8! w-auto! min-w-11! max-w-none shrink-0 gap-1 px-1.5 after:-inset-y-1.5 after:inset-x-0",
      )}
    >
      {isMobile ? (
        <>
          <span className={cn("relative z-10 flex items-center justify-center", fit && "gap-1")}>
            {children}
          </span>
          {glass && !grouped && <OmniGlassSurface width={36} height={36} borderRadius={18} />}
        </>
      ) : (
        children
      )}
    </Button>
  );
});
