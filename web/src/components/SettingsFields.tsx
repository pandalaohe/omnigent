import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { ChevronRightIcon } from "lucide-react";
import { useInRouterContext } from "react-router-dom";

import { HelpTip } from "@/components/HelpTip";
import { Input } from "@/components/ui/input";
import { interfaceText } from "@/lib/interfaceText";
import { useLocation } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { parseSettingsHash } from "@/pages/settings/search/settingsControl";
import {
  SETTINGS_NO_TOOLTIP,
  useSettingsOwnership,
} from "@/pages/settings/search/settingsOwnership";

interface NumericFieldProps {
  value: number | null;
  min: number;
  max: number;
  ariaLabel: string;
  disabled: boolean;
  placeholder?: string;
  onClear?: () => void;
  onCommit: (value: number) => void;
}

/**
 * Numeric input with a local draft: only a valid in-range integer is
 * committed while typing; blur restores the last committed value. With
 * `onClear` an empty input is allowed and reports the clear; without it an
 * empty input is ignored exactly as before.
 */
export function NumericField({
  value,
  min,
  max,
  ariaLabel,
  disabled,
  placeholder,
  onClear,
  onCommit,
}: NumericFieldProps) {
  const ownership = useSettingsOwnership();
  const text = value === null ? "" : value.toString();
  const [draft, setDraft] = useState(text);

  useEffect(() => {
    setDraft(text);
  }, [text]);

  const update = (next: string) => {
    setDraft(next);
    if (next === "") {
      onClear?.();
      return;
    }
    if (!/^\d+$/.test(next)) return;
    const parsed = Number(next);
    if (parsed < min || parsed > max) return;
    onCommit(parsed);
  };

  return (
    <Input
      type="number"
      inputMode="numeric"
      min={min}
      max={max}
      step={1}
      {...ownership.control({ ...SETTINGS_NO_TOOLTIP, outside: { "aria-label": ariaLabel } })}
      disabled={disabled}
      placeholder={placeholder}
      value={draft}
      onChange={(event) => update(event.target.value)}
      onBlur={() => setDraft(text)}
      className="h-9 w-20"
    />
  );
}

export function SettingRow({
  label,
  hint,
  note,
  indent,
  children,
}: {
  label: string;
  hint?: ReactNode;
  note?: ReactNode;
  indent?: 1 | 2;
  children: ReactNode;
}) {
  return (
    <div
      data-slot="setting-row"
      className={cn(
        "flex max-w-2xl flex-wrap items-center justify-between gap-x-6 gap-y-2",
        indent === 1 && "pl-4 md:pl-6",
        indent === 2 && "pl-8 md:pl-12",
      )}
    >
      <div className="min-w-0">
        <div className="flex items-center gap-1.5">
          <span className="text-ui font-normal text-foreground md:font-medium">{label}</span>
          {hint != null && (
            <HelpTip
              label={interfaceText("settingsHelpAbout", { label })}
              className="size-11 md:size-4"
            >
              {hint}
            </HelpTip>
          )}
        </div>
        {note != null && <div className="text-sm text-muted-foreground">{note}</div>}
      </div>
      <div className="flex shrink-0 items-center gap-2">{children}</div>
    </div>
  );
}

/**
 * Shared L1 aligned form grid: every child `SettingsFormRow` uses `subgrid`
 * above 40rem on `@container/settings`, so labels share one `fit-content(14rem)`
 * track and controls start at the same x.
 */
export function SettingsFormGrid({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <div
      data-slot="settings-form-grid"
      className={cn(
        "grid min-w-0 grid-cols-1 gap-y-2.5 @[40rem]/settings:grid-cols-[fit-content(14rem)_minmax(0,1fr)] @[40rem]/settings:gap-x-4",
        className,
      )}
    >
      {children}
    </div>
  );
}

export function SettingsFormRow({
  label,
  htmlFor,
  description,
  descriptionId,
  kind = "inline",
  className,
  children,
}: {
  label: ReactNode;
  htmlFor?: string;
  description?: ReactNode;
  descriptionId?: string;
  kind?: "inline" | "block";
  className?: string;
  children: ReactNode;
}) {
  const labelNode =
    htmlFor !== undefined ? (
      <label htmlFor={htmlFor} className="block text-sm text-foreground wrap-anywhere">
        {label}
      </label>
    ) : (
      <span className="block text-sm text-foreground wrap-anywhere">{label}</span>
    );
  return (
    <div
      data-slot="settings-form-row"
      data-row-kind={kind}
      className={cn(
        "col-span-full min-w-0 text-sm",
        kind === "inline"
          ? "flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 @[40rem]/settings:grid @[40rem]/settings:grid-cols-subgrid @[40rem]/settings:items-center @[40rem]/settings:gap-x-4 @[40rem]/settings:gap-y-1"
          : "flex flex-col gap-1.5 @[40rem]/settings:grid @[40rem]/settings:grid-cols-subgrid @[40rem]/settings:items-start @[40rem]/settings:gap-x-4 @[40rem]/settings:gap-y-1",
        className,
      )}
    >
      <div
        data-slot="settings-form-label"
        className={cn(
          "min-w-0",
          kind === "inline" && "flex-1 @[40rem]/settings:flex-none",
          kind === "block" && "@[40rem]/settings:pt-2",
        )}
      >
        {labelNode}
        {description != null && (
          <p id={descriptionId} className="mt-0.5 text-xs text-muted-foreground wrap-anywhere">
            {description}
          </p>
        )}
      </div>
      <div
        data-slot="settings-form-control"
        className={cn(
          "min-w-0",
          kind === "inline"
            ? "flex max-w-full shrink-0 flex-wrap items-center gap-2 @[40rem]/settings:justify-start"
            : "w-full",
        )}
      >
        {children}
      </div>
    </div>
  );
}

function escapeSelectorId(value: string): string {
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
    return CSS.escape(value);
  }
  return value.replace(/["\\]/g, "\\$&");
}

function SettingsFoldHashWatcher({
  panelRef,
  onMatch,
}: {
  panelRef: RefObject<HTMLDivElement | null>;
  onMatch: () => void;
}) {
  const location = useLocation();
  const lastNavRef = useRef<string | null>(null);
  useEffect(() => {
    const navToken = `${location.key}:${location.hash}`;
    if (lastNavRef.current === navToken) return;
    lastNavRef.current = navToken;
    if (!location.hash) return;
    const target = parseSettingsHash(location.hash);
    const targetId = target?.id ?? location.hash.slice(1);
    if (!targetId) return;
    const panel = panelRef.current;
    if (!panel) return;
    const escaped = escapeSelectorId(targetId);
    const byId = document.getElementById(targetId);
    if (
      panel.id === targetId ||
      panel.querySelector(`[data-settings-item="${escaped}"]`) !== null ||
      (byId !== null && panel.contains(byId))
    ) {
      onMatch();
    }
  }, [location.key, location.hash, panelRef, onMatch]);
  return null;
}

/**
 * L3 collapsible disclosure whose children stay mounted while hidden so
 * Settings reveal and draft state survive collapsing.
 */
export function SettingsFold({
  id,
  summary,
  defaultOpen = false,
  forceOpen = false,
  className,
  contentClassName,
  testId,
  children,
}: {
  id?: string;
  summary: ReactNode;
  defaultOpen?: boolean;
  forceOpen?: boolean;
  className?: string;
  contentClassName?: string;
  testId?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const panelId = useId();
  const panelRef = useRef<HTMLDivElement>(null);
  const inRouter = useInRouterContext();
  const isOpen = open || forceOpen;
  const openFold = useCallback(() => setOpen(true), []);

  useEffect(() => {
    if (forceOpen) setOpen(true);
  }, [forceOpen]);

  return (
    <div
      id={id}
      data-slot="settings-fold"
      data-testid={testId}
      className={cn("min-w-0", className)}
    >
      {inRouter && <SettingsFoldHashWatcher panelRef={panelRef} onMatch={openFold} />}
      <button
        type="button"
        aria-expanded={isOpen}
        aria-controls={panelId}
        aria-disabled={forceOpen || undefined}
        onClick={() => {
          if (forceOpen) return;
          setOpen((current) => !current);
        }}
        className="flex min-h-8 w-full cursor-pointer items-center gap-2 rounded-md py-1 text-left text-ui font-medium text-foreground outline-none hover:text-foreground/80 focus-visible:ring-2 focus-visible:ring-ring aria-disabled:cursor-default"
      >
        <ChevronRightIcon
          aria-hidden
          className={cn(
            "size-4 shrink-0 text-muted-foreground transition-transform",
            isOpen && "rotate-90",
          )}
        />
        <span className="min-w-0 flex-1 wrap-anywhere">{summary}</span>
      </button>
      <div ref={panelRef} id={panelId} hidden={!isOpen} className={cn("pt-2", contentClassName)}>
        {children}
      </div>
    </div>
  );
}
