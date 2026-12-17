import { ChevronDownIcon, ChevronRightIcon, SlidersHorizontalIcon } from "lucide-react";
import { Fragment, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { interfaceText as t } from "@/lib/interfaceText";
import { createStoredPreference } from "@/lib/storedChoicePreference";
import { cn } from "@/lib/utils";
import { PrimaryNavLink, type PrimaryNavLinkProps } from "./PrimaryNavLink";
import {
  SIDEBAR_ACTIVE_HIGHLIGHT,
  SIDEBAR_HOVER_HIGHLIGHT,
  SIDEBAR_ROW,
  SIDEBAR_ROW_MOBILE_INSET,
} from "./sidebarStyles";

type Item =
  | PrimaryNavLinkProps
  | (Pick<PrimaryNavLinkProps, "componentId" | "label" | "active" | "icon"> & {
      content: ReactNode;
    });

interface Preferences {
  alwaysShown: string[];
  defaultCollapsed: boolean;
  collapsed: boolean;
}

const desktopMenu = createStoredPreference<string>(
  "omnigent:primary-nav:desktop",
  (value) => value,
  "",
);
const mobileMenu = createStoredPreference<string>(
  "omnigent:primary-nav:mobile",
  (value) => value,
  "",
);

function readPreferences(raw: string, mobile: boolean): Preferences {
  const defaults = {
    alwaysShown: ["sidebar.new_chat", "sidebar.inbox"],
    defaultCollapsed: mobile,
    collapsed: mobile,
  };
  try {
    const value = raw && JSON.parse(raw);
    if (
      Array.isArray(value?.alwaysShown) &&
      value.alwaysShown.every((id: unknown) => typeof id === "string") &&
      typeof value.defaultCollapsed === "boolean" &&
      typeof value.collapsed === "boolean"
    )
      return value;
  } catch {
    // Ignore malformed preferences from an earlier visit.
  }
  return defaults;
}

export function PrimaryNavMenu({
  items,
  mobile,
  onNavigate,
}: {
  items: (Item | false | null | undefined)[];
  mobile: boolean;
  onNavigate: PrimaryNavLinkProps["onClick"];
}) {
  const store = mobile ? mobileMenu : desktopMenu;
  const raw = store.use();
  const [temporary, setTemporary] = useState<Preferences | null>(null);
  const prefs = useMemo(() => temporary ?? readPreferences(raw, mobile), [temporary, raw, mobile]);
  const [editing, setEditing] = useState(false);
  const settings = useRef<HTMLButtonElement>(null);
  const done = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  const listId = useId();
  const entries = items.filter((item): item is Item => Boolean(item));
  const isShown = (item: Item) => prefs.alwaysShown.includes(item.componentId);
  const visible = entries.filter(isShown);
  const folded = entries.filter((item) => !isShown(item));
  const current = prefs.collapsed && folded.find((item) => item.active);
  const Chevron = prefs.collapsed ? ChevronRightIcon : ChevronDownIcon;
  const title = mobile ? t("primaryMenuMobile") : t("primaryMenuDesktop");

  function update(change: (latest: Preferences) => Preferences) {
    // A different tab may have written since the last storage event.
    const next = change(temporary ?? readPreferences(store.read(), mobile));
    // A failed write makes this view temporary until remount. Never publish its
    // stale snapshot over choices another window saved during the outage.
    if (temporary || !store.write(JSON.stringify(next))) setTemporary(next);
  }

  useLayoutEffect(() => {
    if (editing) done.current?.focus();
    else if (restoreFocus.current) settings.current?.focus();
    restoreFocus.current = editing;
  }, [editing]);

  function row(item: Item) {
    return (
      <Fragment key={item.componentId}>
        {"content" in item ? item.content : <PrimaryNavLink {...item} onClick={onNavigate} />}
      </Fragment>
    );
  }

  const adjust = (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      ref={settings}
      title={title}
      aria-label={title}
      className="shrink-0 max-md:size-11"
      onClick={() => setEditing(true)}
    >
      <SlidersHorizontalIcon className="ui-icon text-muted-foreground" />
    </Button>
  );

  return (
    <div
      className={cn(
        "shrink-0 overflow-x-hidden overflow-y-auto overscroll-contain px-2 pt-2 max-md:pt-0",
        editing ? "max-h-[80%]" : "max-h-[60%]",
        SIDEBAR_ROW_MOBILE_INSET,
      )}
      data-testid="sidebar-primary-nav"
    >
      {/* Keep the space shelf's sync and live indicators mounted while folded. */}
      <div hidden={editing}>
        <div className="flex flex-col gap-px">
          {visible.map((item, i) =>
            !folded.length && i === 0 ? (
              <div key={item.componentId} className="flex items-center">
                <div className="min-w-0 flex-1">{row(item)}</div>
                {adjust}
              </div>
            ) : (
              row(item)
            ),
          )}
          {folded.length > 0 && (
            <>
              <div className="flex items-stretch">
                <Button
                  type="button"
                  variant="ghost"
                  aria-expanded={!prefs.collapsed}
                  aria-controls={listId}
                  className={cn(
                    SIDEBAR_ROW,
                    "min-w-0 flex-1 justify-start border-0 font-normal",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    current && SIDEBAR_ACTIVE_HIGHLIGHT,
                  )}
                  onClick={() => update((latest) => ({ ...latest, collapsed: !prefs.collapsed }))}
                >
                  <Chevron className="ui-icon shrink-0" />
                  {t("primaryMenuMore")}
                  {current && (
                    <span className="ml-auto truncate text-sm" title={current.label}>
                      {current.label}
                    </span>
                  )}
                  <span
                    className={cn(
                      "shrink-0 text-sm tabular-nums",
                      !current && "ml-auto text-muted-foreground",
                    )}
                  >
                    {folded.length}
                  </span>
                </Button>
                {adjust}
              </div>
              <div id={listId} hidden={prefs.collapsed}>
                <div className="flex flex-col gap-px">{folded.map(row)}</div>
              </div>
            </>
          )}
        </div>
      </div>
      {editing && (
        <div
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.stopPropagation();
              setEditing(false);
            }
          }}
        >
          <div className="sticky top-0 z-10 flex items-center justify-between bg-card-solid pl-2 text-ui font-medium">
            {title}
            <Button
              type="button"
              ref={done}
              variant="ghost"
              className="text-primary mobile-touch-target"
              onClick={() => setEditing(false)}
            >
              {t("primaryMenuDone")}
            </Button>
          </div>
          <p className="px-2 py-1 text-sm text-muted-foreground">{t("primaryMenuHint")}</p>
          {entries.map((item) => (
            <label
              key={item.componentId}
              className="flex min-h-9 cursor-pointer items-center gap-2 rounded-md px-2 text-ui hover:bg-muted max-md:min-h-11"
            >
              <input
                type="checkbox"
                className="size-4 shrink-0 accent-primary"
                checked={!isShown(item)}
                onChange={(event) =>
                  update((latest) => ({
                    ...latest,
                    alwaysShown: event.target.checked
                      ? latest.alwaysShown.filter((id) => id !== item.componentId)
                      : [...new Set([...latest.alwaysShown, item.componentId])],
                  }))
                }
              />
              <item.icon className="ui-icon shrink-0 text-muted-foreground" />
              <span className="truncate" title={item.label}>
                {item.label}
              </span>
            </label>
          ))}
          {folded.length > 0 && (
            <label className="flex min-h-11 cursor-pointer items-center gap-2 border-t px-2 text-ui">
              <input
                type="checkbox"
                className="size-4 shrink-0 accent-primary"
                checked={prefs.defaultCollapsed}
                onChange={(event) =>
                  update((latest) => ({
                    ...latest,
                    defaultCollapsed: event.target.checked,
                    collapsed: event.target.checked,
                  }))
                }
              />
              {t("primaryMenuDefault")}
            </label>
          )}
          <p role="status" className="p-2 text-sm text-muted-foreground">
            {t("primaryMenuCount", { folded: folded.length, visible: visible.length })}
          </p>
        </div>
      )}
      {temporary && (
        <p role="status" className="p-2 text-sm">
          {t("primaryMenuTemporary")}
        </p>
      )}
    </div>
  );
}
