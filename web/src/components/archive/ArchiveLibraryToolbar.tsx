import { Segmented } from "@/components/ui/segmented";
import {
  CalendarRangeIcon,
  CheckIcon,
  ChevronDownIcon,
  ChevronsUpDownIcon,
  RotateCcwIcon,
  SearchIcon,
} from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  ArchiveDateRangePicker,
  type ArchiveDatePreset,
} from "@/components/archive/ArchiveDateRangePicker";
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type {
  ArchivedConversationFilters,
  ArchivedDateField,
  ArchivedSearchScope,
  ArchivedSortField,
} from "@/hooks/useConversations";
import { archiveDateRangeBounds } from "@/lib/archiveDateRange";
import { cn } from "@/lib/utils";
import { ARCHIVED_SESSIONS_ENTRY } from "@/pages/settings/search/catalog/archived";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";

export interface ArchiveLibraryViewState {
  searchQuery: string;
  searchScope: ArchivedSearchScope;
  project?: string;
  hostId?: string;
  agentName?: string;
  dateField: ArchivedDateField;
  dateRange: string;
  agePreset: ArchiveDatePreset;
  sortField: ArchivedSortField;
  order: "asc" | "desc";
}

export interface ArchiveFilterOption {
  value: string;
  label: string;
  keywords?: string;
}

interface ArchiveLibraryToolbarProps {
  value: ArchiveLibraryViewState;
  ageReferenceSeconds?: number;
  projectOptions: ArchiveFilterOption[];
  hostOptions: ArchiveFilterOption[];
  agentOptions: ArchiveFilterOption[];
  onChange: (patch: Partial<ArchiveLibraryViewState>) => void;
  className?: string;
  inSettings?: boolean;
}

const FILTER_PARTS = {
  Project: { opener: "projectFilter", search: "projectQuery" },
  Host: { opener: "hostFilter", search: "hostQuery" },
  Agent: { opener: "agentFilter", search: "agentQuery" },
} as const;

export function parseArchiveDateRange(value: string): { after: number; before: number } | null {
  return archiveDateRangeBounds(value);
}

export function buildArchiveConversationFilters(
  value: ArchiveLibraryViewState,
  searchQuery: string,
  ageReferenceSeconds = Math.floor(Date.now() / 1000),
): ArchivedConversationFilters {
  const manualRange = archiveDateRangeBounds(value.dateRange);
  const agePreset = manualRange ? "any" : value.agePreset;
  return {
    searchQuery,
    searchScope: value.searchScope,
    project: value.project,
    hostId: value.hostId,
    agentName: value.agentName,
    dateField: value.dateField,
    dateRange: manualRange ? value.dateRange : "",
    sortField: value.sortField,
    agePreset,
    ...(agePreset === "any" ? {} : { ageReferenceSeconds }),
    order: value.order,
  };
}

function FilterCombobox({
  label,
  allLabel,
  value,
  options,
  onChange,
  inSettings,
}: {
  label: keyof typeof FILTER_PARTS;
  allLabel: string;
  value?: string;
  options: ArchiveFilterOption[];
  onChange: (value: string | undefined) => void;
  inSettings: boolean;
}) {
  const [open, setOpen] = useState(false);
  const current = options.find((option) => option.value === value);
  const { opener, search } = FILTER_PARTS[label];
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="min-w-0 flex-1">
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant="outline"
                role="combobox"
                aria-label={`Filter archived sessions by ${label.toLowerCase()}`}
                {...(inSettings ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, opener) : {})}
                aria-expanded={open}
                className={cn(
                  "h-8 w-full min-w-0 justify-between gap-1 px-2 text-xs font-normal",
                  value && "border-primary/40 bg-primary/5",
                )}
              >
                <span className="truncate">{current?.label ?? value ?? allLabel}</span>
                <ChevronsUpDownIcon className="size-3 shrink-0 text-muted-foreground" />
              </Button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent>
          {label}: {current?.label ?? allLabel}. Open the list or type to fuzzy search; use ↑/↓ and
          Enter to confirm.
        </TooltipContent>
      </Tooltip>
      <PopoverContent
        {...(inSettings ? settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, opener) : {})}
        align="start"
        className="w-(--radix-popover-trigger-width) min-w-48 p-0"
      >
        <Command label={inSettings ? ARCHIVED_SESSIONS_ENTRY.parts[search] : undefined}>
          <CommandInput
            {...(inSettings ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, search) : {})}
            placeholder={`Search ${label.toLowerCase()}…`}
          />
          <CommandList>
            <CommandEmpty>No matching option.</CommandEmpty>
            <CommandItem
              value={allLabel}
              onSelect={() => {
                onChange(undefined);
                setOpen(false);
              }}
            >
              <CheckIcon
                className={cn("size-3.5", value === undefined ? "opacity-100" : "opacity-0")}
              />
              {allLabel}
            </CommandItem>
            {options.map((option) => (
              <CommandItem
                key={option.value}
                {...(inSettings ? settingsRuntimeChoiceProps(ARCHIVED_SESSIONS_ENTRY, opener) : {})}
                value={`${option.label} ${option.keywords ?? ""}`}
                onSelect={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
              >
                <CheckIcon
                  className={cn("size-3.5", option.value === value ? "opacity-100" : "opacity-0")}
                />
                <span className="truncate">{option.label}</span>
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

function sortLabel(value: ArchiveLibraryViewState): string {
  if (value.sortField === "title") return value.order === "asc" ? "Name A–Z" : "Name Z–A";
  return `${value.sortField === "created_at" ? "Created" : "Archived"} ${value.order === "desc" ? "↓" : "↑"}`;
}

export function ArchiveLibraryToolbar({
  value,
  ageReferenceSeconds,
  projectOptions,
  hostOptions,
  agentOptions,
  onChange,
  className,
  inSettings = false,
}: ArchiveLibraryToolbarProps) {
  const hasFilters = Boolean(
    value.searchQuery ||
    value.project ||
    value.hostId ||
    value.agentName ||
    value.dateRange ||
    value.agePreset !== "any",
  );

  return (
    <div className={cn("space-y-1.5 border-b p-2", className)}>
      <div className="flex min-w-0 items-center gap-1.5">
        <div className="relative min-w-0 flex-1">
          <SearchIcon className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            type="search"
            value={value.searchQuery}
            onChange={(event) => onChange({ searchQuery: event.target.value })}
            aria-label={
              value.searchScope === "title"
                ? "Search archived session titles"
                : "Search archived conversation content"
            }
            {...(inSettings
              ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "search", {
                  alternative: value.searchScope,
                })
              : {})}
            placeholder={
              value.searchScope === "title" ? "Search session titles…" : "Search messages…"
            }
            className="h-8 pl-8 text-xs"
          />
        </div>
        <Segmented
          {...(inSettings ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "scope") : {})}
          label="Archive search scope"
          value={value.searchScope}
          options={(["title", "content"] as const).map((scope) => ({
            value: scope,
            label: scope === "title" ? "Title" : "Content",
            title:
              scope === "title"
                ? "Search only session titles."
                : "Search message and response content, then open the exact matching window.",
          }))}
          onChange={(searchScope) => onChange({ searchScope, searchQuery: "" })}
        />
        <Popover>
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="shrink-0">
                <PopoverTrigger asChild>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-8 gap-1 px-2 text-ui font-normal"
                    aria-label={`Archive sort: ${sortLabel(value)}`}
                    {...(inSettings
                      ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "sort", {
                          runtime: sortLabel(value),
                        })
                      : {})}
                  >
                    {sortLabel(value)} <ChevronDownIcon className="size-3" />
                  </Button>
                </PopoverTrigger>
              </span>
            </TooltipTrigger>
            <TooltipContent>Sort by archive date, creation date, or session name.</TooltipContent>
          </Tooltip>
          <PopoverContent align="end" className="w-52 p-1">
            {(
              [
                ["archived_at", "Archive date"],
                ["created_at", "Create date"],
                ["title", "Name"],
              ] as const
            ).map(([field, label]) => (
              <Button
                key={field}
                type="button"
                variant="ghost"
                size="sm"
                className="w-full justify-start"
                onClick={() =>
                  onChange({ sortField: field, order: field === "title" ? "asc" : "desc" })
                }
              >
                <CheckIcon
                  className={cn(
                    "size-3.5",
                    value.sortField === field ? "opacity-100" : "opacity-0",
                  )}
                />
                {label}
              </Button>
            ))}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="w-full justify-start"
              onClick={() => onChange({ order: value.order === "asc" ? "desc" : "asc" })}
            >
              {value.sortField === "title"
                ? value.order === "asc"
                  ? "Switch to Z–A"
                  : "Switch to A–Z"
                : value.order === "desc"
                  ? "Switch to oldest first"
                  : "Switch to newest first"}
            </Button>
          </PopoverContent>
        </Popover>
      </div>

      <div className="flex min-w-0 items-center gap-1.5">
        <FilterCombobox
          inSettings={inSettings}
          label="Project"
          allLabel="All projects"
          value={value.project}
          options={projectOptions}
          onChange={(project) => onChange({ project })}
        />
        <FilterCombobox
          inSettings={inSettings}
          label="Host"
          allLabel="All hosts"
          value={value.hostId}
          options={hostOptions}
          onChange={(hostId) => onChange({ hostId })}
        />
        <FilterCombobox
          inSettings={inSettings}
          label="Agent"
          allLabel="All agents"
          value={value.agentName}
          options={agentOptions}
          onChange={(agentName) => onChange({ agentName })}
        />
        <Popover>
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="shrink-0">
                <PopoverTrigger asChild>
                  <Button
                    type="button"
                    variant="outline"
                    size="icon-sm"
                    className={cn(
                      "size-8",
                      (value.dateRange || value.agePreset !== "any") &&
                        "border-primary/40 bg-primary/5",
                    )}
                    aria-label="Filter archive by date"
                    {...(inSettings
                      ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "dateFilter")
                      : {})}
                  >
                    <CalendarRangeIcon className="size-3.5" />
                  </Button>
                </PopoverTrigger>
              </span>
            </TooltipTrigger>
            <TooltipContent>Filter by Created, Active, or Archived date.</TooltipContent>
          </Tooltip>
          <PopoverContent
            align="end"
            className="w-[calc(100vw-1rem)] max-w-[20rem] space-y-3 p-3"
            data-testid="archive-date-popover"
          >
            <Segmented
              label="Archive date dimension"
              value={value.dateField}
              stretch
              options={(
                [
                  ["created_at", "Created"],
                  ["active_at", "Active"],
                  ["archived_at", "Archived"],
                ] as const
              ).map(([field, label]) => ({ value: field, label }))}
              onChange={(dateField) => onChange({ dateField })}
            />
            <ArchiveDateRangePicker
              value={value.dateRange}
              onValueChange={(dateRange) => onChange({ dateRange })}
              agePreset={value.agePreset}
              ageReferenceSeconds={ageReferenceSeconds}
              onAgePresetChange={(agePreset) => onChange({ agePreset })}
              inlineCalendar
            />
          </PopoverContent>
        </Popover>
        {hasFilters && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                className="size-8 shrink-0 text-destructive"
                aria-label="Clear all archive filters"
                {...(inSettings
                  ? settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "clearFilters")
                  : {})}
                onClick={() =>
                  onChange({
                    searchQuery: "",
                    project: undefined,
                    hostId: undefined,
                    agentName: undefined,
                    dateRange: "",
                    agePreset: "any",
                  })
                }
              >
                <RotateCcwIcon className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Clear archive search and filters.</TooltipContent>
          </Tooltip>
        )}
      </div>
    </div>
  );
}
