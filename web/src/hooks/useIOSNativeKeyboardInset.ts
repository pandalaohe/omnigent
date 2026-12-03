import { useEffect, useState } from "react";
import {
  getIOSKeyboardViewportHeight,
  isIOSShell,
  onNativeKeyboardViewportChanged,
} from "@/lib/nativeBridge";

const KEYBOARD_INSET_THRESHOLD_PX = 80;
// Docked keyboards exceed floating tablet toolbars (e.g. ~149px on iPad).
const FALLBACK_KEYBOARD_OPEN_THRESHOLD_PX = 160;
const PINCH_ZOOM_SCALE_EPSILON = 1.05;

function useKeyboardInset(enabled: boolean, fallbackThresholdPx: number): number {
  const [inset, setInset] = useState(0);

  useEffect(() => {
    if (!enabled) {
      setInset(0);
      return;
    }

    const sync = () => {
      setInset(getViewportKeyboardInset(fallbackThresholdPx));
    };

    const unsubscribe = onNativeKeyboardViewportChanged(sync);
    sync();
    window.visualViewport?.addEventListener("resize", sync);
    window.visualViewport?.addEventListener("scroll", sync);
    window.addEventListener("resize", sync);
    window.addEventListener("orientationchange", sync);
    window.addEventListener("focusin", sync, true);
    window.addEventListener("focusout", sync, true);

    return () => {
      unsubscribe();
      window.visualViewport?.removeEventListener("resize", sync);
      window.visualViewport?.removeEventListener("scroll", sync);
      window.removeEventListener("resize", sync);
      window.removeEventListener("orientationchange", sync);
      window.removeEventListener("focusin", sync, true);
      window.removeEventListener("focusout", sync, true);
    };
  }, [enabled, fallbackThresholdPx]);

  return inset;
}

export function useIOSNativeKeyboardInset(enabled = true): number {
  return useKeyboardInset(enabled && isIOSShell(), KEYBOARD_INSET_THRESHOLD_PX);
}

/** True when a docked software keyboard is reserving viewport height below the shell. */
export function useViewportKeyboardOpen(enabled = true): boolean {
  return useKeyboardInset(enabled, FALLBACK_KEYBOARD_OPEN_THRESHOLD_PX) > 0;
}

function getViewportKeyboardInset(fallbackThresholdPx: number): number {
  if (typeof window === "undefined") return 0;
  const layoutBottom = window.innerHeight;
  const nativeHeight = getIOSKeyboardViewportHeight();
  if (nativeHeight !== null) {
    return Math.max(0, Math.round(layoutBottom - nativeHeight));
  }
  const viewport = window.visualViewport;
  if (!viewport) return 0;

  // Fixed overlays sit outside the resized app shell. Reserve only the docked
  // keyboard's footprint, using WebKit's viewport on web and older native shells.
  // Under pinch-zoom, scale visualViewport.height back to layout pixels so zoom
  // alone reads 0 while a keyboard opened while zoomed still reports its height.
  const scale = viewport.scale && viewport.scale > 0 ? viewport.scale : 1;
  const visibleBottom =
    scale > PINCH_ZOOM_SCALE_EPSILON
      ? viewport.height * scale
      : viewport.offsetTop + viewport.height;
  const inset = Math.max(0, Math.round(layoutBottom - visibleBottom));
  return inset > fallbackThresholdPx ? inset : 0;
}
