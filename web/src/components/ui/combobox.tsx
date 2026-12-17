import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useCommandState } from "cmdk";
import { useSettingsOwnership } from "@/pages/settings/search/settingsOwnership";

import { Command, CommandItem, CommandList } from "./command";
import { Input } from "./input";
import { OverflowTooltip } from "./overflow-tooltip";
import { Popover, PopoverAnchor, PopoverContent } from "./popover";

export const COMBOBOX_OPTION_THRESHOLD = 5;

export interface ComboboxOption {
  key: string;
  label: string;
  description?: string;
  icon?: ReactNode;
  disabled?: boolean;
}

interface ComboboxProps {
  mode: "editable" | "select";
  options: readonly ComboboxOption[];
  value: string;
  onValueChange: (value: string) => void;
  onOpenChange?: (open: boolean) => void;
  onPick?: (option: ComboboxOption) => void;
  placeholder?: string;
  "aria-label": string;
  settingsRuntimeName?: string;
  settingsRowField?: string;
  emptyText?: (typed: string) => string;
  maxRendered?: number;
  autoOpen?: boolean;
  /** Wrap long option rows (description under the label) instead of cutting them off. */
  wrapOptions?: boolean;
  className?: string;
}

function ActiveOption({
  listId,
  onChange,
}: {
  listId?: string;
  onChange: (id: string | undefined) => void;
}) {
  const value = useCommandState((state) => state.value);
  useEffect(() => {
    onChange(
      listId
        ? document.getElementById(listId)?.querySelector('[cmdk-item][aria-selected="true"]')?.id
        : undefined,
    );
  }, [value, listId, onChange]);
  return null;
}

export function Combobox({
  mode,
  options,
  value,
  onValueChange,
  onOpenChange,
  onPick,
  placeholder,
  "aria-label": label,
  settingsRuntimeName,
  settingsRowField,
  emptyText,
  maxRendered = 50,
  autoOpen = false,
  wrapOptions = false,
  className,
}: ComboboxProps) {
  const settings = useSettingsOwnership();
  const selectedLabel =
    mode === "editable" ? value : (options.find((o) => o.key === value)?.label ?? "");
  const [typed, setTyped] = useState(selectedLabel);
  const [filtering, setFiltering] = useState(false);
  const [open, setOpen] = useState(autoOpen);
  const reportedOpen = useRef(false);
  useEffect(() => {
    if (reportedOpen.current !== open) {
      reportedOpen.current = open;
      onOpenChange?.(open);
    }
  }, [open, onOpenChange]);
  const [active, setActive] = useState("");
  const [activeId, setActiveId] = useState<string>();
  const input = useRef<HTMLInputElement>(null);
  const original = useRef(value);
  const editing = useRef(false);
  const [listId, setListId] = useState<string>();
  const bindList = useCallback((node: HTMLDivElement | null) => {
    setListId(node?.querySelector("[cmdk-list]")?.id);
  }, []);
  const customKey = useId();

  useEffect(() => {
    if (!editing.current) setTyped(selectedLabel);
  }, [selectedLabel]);
  useEffect(() => {
    if (autoOpen) input.current?.focus();
  }, [autoOpen]);

  const query = filtering ? typed.toLocaleLowerCase() : "";
  const matches = options
    .filter((o) => `${o.label} ${o.description ?? ""}`.toLocaleLowerCase().includes(query))
    .sort(
      (a, b) =>
        Number(b.label.toLocaleLowerCase().startsWith(query)) -
        Number(a.label.toLocaleLowerCase().startsWith(query)),
    );
  const visible = matches.slice(0, Math.max(1, maxRendered));
  const custom =
    mode === "editable" &&
    typed.trim() !== "" &&
    !options.some((o) => o.label.toLocaleLowerCase() === typed.toLocaleLowerCase());

  function finish(next: string, option?: ComboboxOption) {
    editing.current = false;
    setFiltering(false);
    setTyped(option?.label ?? next);
    onValueChange(next);
    if (option) onPick?.(option);
    setOpen(false);
  }

  function dismiss() {
    setFiltering(false);
    if (!editing.current) return;
    if (mode === "editable") finish(typed);
    else {
      editing.current = false;
      setTyped(selectedLabel);
      setOpen(false);
    }
  }

  const inputField = (
    <Input
      ref={input}
      role="combobox"
      {...(settingsRuntimeName === undefined
        ? { "aria-label": label }
        : settings.control({
            name: { runtime: settingsRuntimeName },
            title: "",
            outside: { "aria-label": label },
          }))}
      aria-autocomplete="list"
      data-settings-row-field={settingsRowField}
      aria-expanded={open}
      aria-controls={open ? listId : undefined}
      aria-activedescendant={open ? activeId : undefined}
      placeholder={placeholder}
      value={typed}
      onFocus={() => {
        original.current = value;
        editing.current = true;
      }}
      onClick={() => setOpen(true)}
      onChange={(event) => {
        editing.current = true;
        setFiltering(true);
        setTyped(event.target.value);
        setActive("");
        setOpen(true);
      }}
      onBlur={dismiss}
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing) {
          event.stopPropagation();
          return;
        }
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          if (open) {
            setOpen(false);
            setFiltering(false);
            if (mode === "select") {
              setTyped(selectedLabel);
              editing.current = false;
            }
          } else if (mode === "editable") finish(original.current);
        } else if ((event.key === "ArrowDown" || event.key === "ArrowUp") && !open) {
          event.preventDefault();
          event.stopPropagation();
          setOpen(true);
        } else if (event.key === "Enter" && (!open || !active)) {
          event.preventDefault();
          event.stopPropagation();
          if (mode === "editable") finish(typed);
        }
      }}
    />
  );

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          setFiltering(false);
          dismiss();
        }
        setOpen(next);
      }}
    >
      <Command shouldFilter={false} value={active} onValueChange={setActive} className={className}>
        <ActiveOption listId={open ? listId : undefined} onChange={setActiveId} />
        <PopoverAnchor asChild>
          {wrapOptions ? (
            <div className="flex w-full min-w-0">
              <OverflowTooltip text={typed} suppressed={open}>
                {inputField}
              </OverflowTooltip>
            </div>
          ) : (
            inputField
          )}
        </PopoverAnchor>
        <PopoverContent
          {...(settingsRuntimeName !== undefined ? settings.overlay() : {})}
          align="start"
          className={
            wrapOptions
              ? "w-[max(var(--radix-popover-trigger-width),16rem)] max-w-[calc(100vw-1rem)] gap-0 p-0"
              : "w-[var(--radix-popover-trigger-width)] min-w-48 gap-0 p-0"
          }
          onOpenAutoFocus={(event) => event.preventDefault()}
          onCloseAutoFocus={(event) => event.preventDefault()}
          onInteractOutside={(event) => {
            if (event.target === input.current) event.preventDefault();
          }}
          onEscapeKeyDown={(event) => event.preventDefault()}
          onMouseDown={(event) => event.preventDefault()}
        >
          <div ref={bindList}>
            <CommandList>
              {visible.map((option) => (
                <CommandItem
                  {...(settingsRuntimeName !== undefined ? settings.runtimeChoice() : {})}
                  key={option.key}
                  value={option.key}
                  disabled={option.disabled}
                  title={
                    wrapOptions
                      ? option.description
                        ? `${option.label} — ${option.description}`
                        : option.label
                      : undefined
                  }
                  className={wrapOptions ? "[&>svg:last-child]:hidden" : undefined}
                  onSelect={() => finish(mode === "editable" ? option.label : option.key, option)}
                >
                  {option.icon}
                  {wrapOptions ? (
                    <span className="flex min-w-0 flex-col break-words [overflow-wrap:anywhere]">
                      <span>{option.label}</span>
                      {option.description && (
                        <span className="text-muted-foreground">{option.description}</span>
                      )}
                    </span>
                  ) : (
                    <>
                      <span className="truncate">{option.label}</span>
                      {option.description && (
                        <span className="truncate text-muted-foreground">{option.description}</span>
                      )}
                    </>
                  )}
                </CommandItem>
              ))}
              {custom && (
                <CommandItem
                  {...(settingsRuntimeName !== undefined ? settings.runtimeChoice() : {})}
                  value={customKey}
                  onSelect={() => finish(typed)}
                >
                  Use &quot;{typed}&quot; as typed
                </CommandItem>
              )}
              {matches.length === 0 && !custom && (
                <div className="p-2 text-muted-foreground">
                  {emptyText?.(typed) ?? "No matches"}
                </div>
              )}
            </CommandList>
          </div>
          {matches.length > visible.length && (
            <div className="border-t px-2 py-1 text-muted-foreground">
              Showing {visible.length} of {matches.length} — keep typing
            </div>
          )}
        </PopoverContent>
      </Command>
    </Popover>
  );
}
