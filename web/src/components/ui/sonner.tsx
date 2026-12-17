import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { Toaster as Sonner, type ToasterProps, useSonner } from "sonner";
import {
  CircleCheckIcon,
  InfoIcon,
  TriangleAlertIcon,
  OctagonXIcon,
  Loader2Icon,
} from "lucide-react";

const Toaster = ({ expand, mobileOffset, ...props }: ToasterProps) => {
  const theme = useResolvedThemeMode();
  const { toasts } = useSonner();
  const hasPersistentPrompt = toasts.some(
    (toast) => toast.dismissible === false && toast.duration === Number.POSITIVE_INFINITY,
  );

  return (
    <Sonner
      theme={theme}
      className="toaster group"
      icons={{
        success: <CircleCheckIcon className="size-4" />,
        info: <InfoIcon className="size-4" />,
        warning: <TriangleAlertIcon className="size-4" />,
        error: <OctagonXIcon className="size-4" />,
        loading: <Loader2Icon className="size-4 animate-spin" />,
      }}
      style={
        {
          "--normal-bg": "var(--card-solid)",
          "--normal-text": "var(--popover-foreground)",
          "--normal-border": "var(--border)",
          "--border-radius": "12px",
        } as React.CSSProperties
      }
      toastOptions={{
        classNames: {
          toast: "cn-toast",
        },
      }}
      {...props}
      mobileOffset={
        typeof mobileOffset === "number" || typeof mobileOffset === "string"
          ? mobileOffset
          : { top: "calc(var(--omnigent-safe-top) + 1rem)", ...mobileOffset }
      }
      expand={expand || hasPersistentPrompt}
    />
  );
};

export { Toaster };
