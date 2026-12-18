import { CheckIcon, ChevronDownIcon, PencilIcon, SettingsIcon, StarIcon } from "lucide-react";
import { type ReactNode, useMemo, useState } from "react";

import { HostBadgeMark, ServerFolderBadgeMark } from "@/components/AgentBadge";
import { Button } from "@/components/ui/button";
import { ContextMenu, ContextMenuTrigger } from "@/components/ui/context-menu";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { useHostBadgePreferences } from "@/hooks/useHostBadgePreferences";
import { useHostColorPreferences } from "@/hooks/useHostColorPreferences";
import { useOptionalHosts } from "@/hooks/useHosts";
import {
  useServerFolders,
  type ServerFolderAccess,
  type ServerFolderSummary,
} from "@/hooks/useServerFolders";
import {
  addFavorite,
  defaultAliasForPath,
  hostLocationAliasKey,
  isLocationFavorite,
  removeFavorite,
  setLocationAlias,
  truncateMiddlePath,
  useFileBrowserPreferences,
} from "@/lib/fileBrowserPreferences";
import { hostDisplayName, resolveHostBadge } from "@/lib/hostColors";
import { interfaceText } from "@/lib/interfaceText";
import {
  formatServerFolderPath,
  parseServerFolderPath,
  serverFolderDisplayPath,
} from "@/lib/serverFolderPaths";
import { cn } from "@/lib/utils";
import { breadcrumbSegments, workspaceFolderName } from "@/shell/breadcrumbPaths";

import { LocationTooltip } from "./LocationTooltip";
import { ServerFolderSettingsDialog } from "./ServerFolderSettingsDialog";

function effectiveServerAccess(folder: ServerFolderSummary): ServerFolderAccess | null {
  return folder.host_access ?? folder.other_hosts;
}

function serverAccessLabel(access: ServerFolderAccess | null): string {
  switch (access) {
    case "write":
      return interfaceText("locationAccessWrite");
    case "read":
      return interfaceText("locationAccessRead");
    default:
      return interfaceText("locationAccessNone");
  }
}

function serverAccessClass(access: ServerFolderAccess | null): string {
  switch (access) {
    case "write":
      return "bg-warning/15 text-foreground";
    case "read":
      return "bg-info/15 text-foreground";
    default:
      return "bg-muted text-muted-foreground";
  }
}

function isInsidePath(path: string, root: string | null): boolean {
  if (!root) return false;
  const cleanRoot = root.replace(/\/+$/, "");
  return path === cleanRoot || path.startsWith(`${cleanRoot}/`);
}

export interface FilesLocationDropdownProps {
  variant?: "tree" | "classic";
  currentHostId: string | null;
  workspaceRoot: string | null;
  browsed: string | null;
  canBrowseOutside: boolean;
  onSelectLocation: (nextBrowsed: string | null) => void;
  contextMenuContent?: ReactNode;
  triggerTestId?: string;
}

export function FilesLocationDropdown({
  variant = "tree",
  currentHostId,
  workspaceRoot,
  browsed,
  canBrowseOutside,
  onSelectLocation,
  contextMenuContent,
  triggerTestId,
}: FilesLocationDropdownProps) {
  const [open, setOpen] = useState(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [aliasDraft, setAliasDraft] = useState("");
  const [settingsFolderId, setSettingsFolderId] = useState<string | null>(null);

  const { data: hosts = [] } = useOptionalHosts();
  const colorPreferences = useHostColorPreferences();
  const badgePreferences = useHostBadgePreferences();
  const fileBrowserPreferences = useFileBrowserPreferences();
  const activeServerPath = parseServerFolderPath(browsed);
  const { data: serverFolders = [] } = useServerFolders(
    currentHostId,
    open || activeServerPath !== null,
  );

  const normalizedHostId = currentHostId?.trim() || "local";
  const currentHostObj = hosts.find((candidate) => candidate.host_id === normalizedHostId);
  const currentHostName = hostDisplayName(normalizedHostId, currentHostObj);
  const currentHostBadge = resolveHostBadge(
    normalizedHostId,
    currentHostName,
    hosts,
    colorPreferences,
    badgePreferences,
  );

  const activeServerFolder = activeServerPath
    ? serverFolders.find((folder) => folder.id === activeServerPath.folderId)
    : undefined;

  const away = browsed !== null && browsed !== workspaceRoot;
  const effectiveLocation = browsed ?? workspaceRoot ?? "";
  const customCurrentAlias =
    effectiveLocation && !activeServerPath
      ? fileBrowserPreferences.aliases[hostLocationAliasKey(normalizedHostId, effectiveLocation)]
      : activeServerPath
        ? fileBrowserPreferences.aliases[
            hostLocationAliasKey(
              normalizedHostId,
              formatServerFolderPath(activeServerPath.folderId, activeServerPath.relativePath),
            )
          ]
        : undefined;

  const triggerLabel = useMemo(() => {
    if (customCurrentAlias) return customCurrentAlias;
    if (activeServerPath) {
      if (!activeServerPath.relativePath) {
        return activeServerFolder?.alias ?? activeServerPath.folderId;
      }
      return (
        breadcrumbSegments(activeServerPath.relativePath).at(-1)?.label ?? activeServerPath.folderId
      );
    }
    if (browsed === null) return workspaceFolderName(workspaceRoot);
    return breadcrumbSegments(browsed).at(-1)?.label ?? browsed;
  }, [activeServerFolder?.alias, activeServerPath, browsed, customCurrentAlias, workspaceRoot]);

  const tooltipFullPath = activeServerPath
    ? serverFolderDisplayPath(
        formatServerFolderPath(activeServerPath.folderId, activeServerPath.relativePath),
        activeServerFolder?.alias,
      )
    : (browsed ?? workspaceRoot ?? triggerLabel);

  const tooltipHostLine = activeServerPath
    ? `${interfaceText("locationServerSource")} · ${currentHostName}`
    : interfaceText("locationHostLine", { host: currentHostName });

  const tooltipAccessLine = activeServerFolder
    ? interfaceText("locationHostAccessLine", {
        access: serverAccessLabel(effectiveServerAccess(activeServerFolder)),
      })
    : null;

  // Group favorites by host id with the current session host first.
  const favoriteGroups = useMemo(() => {
    const grouped = new Map<string, typeof fileBrowserPreferences.favorites>();
    for (const item of fileBrowserPreferences.favorites) {
      const list = grouped.get(item.hostId) ?? [];
      list.push(item);
      grouped.set(item.hostId, list);
    }
    return Array.from(grouped.entries()).sort(([hostA], [hostB]) => {
      if (hostA === normalizedHostId && hostB !== normalizedHostId) return -1;
      if (hostB === normalizedHostId && hostA !== normalizedHostId) return 1;
      const nameA = hostDisplayName(
        hostA,
        hosts.find((candidate) => candidate.host_id === hostA),
      );
      const nameB = hostDisplayName(
        hostB,
        hosts.find((candidate) => candidate.host_id === hostB),
      );
      return nameA.localeCompare(nameB);
    });
  }, [fileBrowserPreferences.favorites, hosts, normalizedHostId]);

  const startAliasEdit = (
    section: "current" | "fav",
    hostId: string,
    path: string,
    currentValue: string,
  ) => {
    const key = hostLocationAliasKey(hostId, path);
    setEditingKey(`${section}:${key}`);
    setAliasDraft(currentValue);
  };

  const commitAliasEdit = (hostId: string, path: string) => {
    setLocationAlias(hostId, path, aliasDraft);
    setEditingKey(null);
  };

  const triggerElement =
    variant === "tree" ? (
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`${triggerLabel} — ${tooltipFullPath}`}
        data-testid={triggerTestId ?? "browse-location-menu-trigger"}
        onClick={() => setOpen((prev) => !prev)}
        className={cn(
          "flex min-w-0 flex-1 items-center gap-1 rounded px-1 py-0.5 text-left text-ui outline-none hover:bg-muted/70 focus-visible:ring-2 focus-visible:ring-ring",
          away ? "text-foreground" : "text-muted-foreground",
        )}
      >
        {activeServerPath ? (
          <ServerFolderBadgeMark size="sm" />
        ) : (
          <HostBadgeMark badge={currentHostBadge} size="sm" />
        )}
        <span className="min-w-0 flex-1 truncate">{triggerLabel}</span>
        <ChevronDownIcon className="size-3 shrink-0 text-muted-foreground" aria-hidden />
      </button>
    ) : (
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={interfaceText("locationCurrentSession")}
        data-testid={triggerTestId ?? "files-location-dropdown-trigger"}
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-1.5 text-xs text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
      >
        {activeServerPath ? (
          <ServerFolderBadgeMark size="sm" />
        ) : (
          <HostBadgeMark badge={currentHostBadge} size="sm" />
        )}
        <ChevronDownIcon className="size-3 shrink-0" aria-hidden />
      </button>
    );

  const triggerWithContextMenu = contextMenuContent ? (
    <ContextMenu>
      <ContextMenuTrigger asChild>{triggerElement}</ContextMenuTrigger>
      {contextMenuContent}
    </ContextMenu>
  ) : (
    triggerElement
  );

  const wrappedTrigger = (
    <LocationTooltip
      fullPath={tooltipFullPath}
      hostLine={tooltipHostLine}
      accessLine={tooltipAccessLine}
      className={variant === "tree" ? "min-w-0 flex-1" : "shrink-0"}
    >
      {triggerWithContextMenu}
    </LocationTooltip>
  );

  const workspaceRootKey = workspaceRoot
    ? hostLocationAliasKey(normalizedHostId, workspaceRoot)
    : null;
  const workspaceCustomAlias = workspaceRootKey
    ? fileBrowserPreferences.aliases[workspaceRootKey]
    : undefined;
  const workspaceIsFavorite = workspaceRoot
    ? isLocationFavorite(fileBrowserPreferences, normalizedHostId, workspaceRoot)
    : false;
  const browsedHostFolder =
    browsed && !activeServerPath && browsed !== workspaceRoot ? browsed : null;
  const browsedHostFavorite = browsedHostFolder
    ? isLocationFavorite(fileBrowserPreferences, normalizedHostId, browsedHostFolder)
    : false;

  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverAnchor asChild>
          <span className={variant === "tree" ? "flex min-w-0 flex-1" : "inline-flex shrink-0"}>
            {wrappedTrigger}
          </span>
        </PopoverAnchor>
        <PopoverContent
          side="bottom"
          align="start"
          data-testid="files-location-dropdown-content"
          className="max-h-[70vh] w-72 max-w-[calc(100vw-24px)] overflow-y-auto p-1.5 text-sm"
        >
          {/* Group 1: Current session */}
          {(workspaceRoot || browsedHostFolder) && (
            <div className="px-2 py-1 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
              {interfaceText("locationCurrentSession")}
            </div>
          )}
          {workspaceRoot ? (
            <div className="rounded-md px-1.5 py-1 hover:bg-muted/60">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => {
                    onSelectLocation(null);
                    setOpen(false);
                  }}
                  className="flex min-w-0 flex-1 items-center gap-2 text-left"
                >
                  <HostBadgeMark badge={currentHostBadge} size="sm" />
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium text-foreground">
                      {workspaceCustomAlias ?? workspaceFolderName(workspaceRoot)}
                    </div>
                    <div className="truncate font-mono text-[11px] text-muted-foreground">
                      {truncateMiddlePath(workspaceRoot)}
                    </div>
                  </div>
                  {!away && <CheckIcon className="size-3.5 shrink-0 text-primary" aria-hidden />}
                </button>
                <button
                  type="button"
                  aria-label={
                    workspaceIsFavorite
                      ? interfaceText("locationUnstar")
                      : interfaceText("locationStar")
                  }
                  onClick={() =>
                    workspaceIsFavorite
                      ? removeFavorite(normalizedHostId, workspaceRoot)
                      : addFavorite(normalizedHostId, workspaceRoot)
                  }
                  className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                >
                  <StarIcon
                    className={cn("size-3.5", workspaceIsFavorite && "fill-current text-warning")}
                  />
                </button>
                <button
                  type="button"
                  aria-label={interfaceText("locationEditAlias")}
                  onClick={() =>
                    startAliasEdit(
                      "current",
                      normalizedHostId,
                      workspaceRoot,
                      workspaceCustomAlias ?? "",
                    )
                  }
                  className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                >
                  <PencilIcon className="size-3" />
                </button>
              </div>
              {editingKey === `current:${workspaceRootKey}` && (
                <div className="mt-1.5 flex items-center gap-1">
                  <input
                    type="text"
                    autoFocus
                    value={aliasDraft}
                    onChange={(event) => setAliasDraft(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") commitAliasEdit(normalizedHostId, workspaceRoot);
                      if (event.key === "Escape") setEditingKey(null);
                    }}
                    placeholder={interfaceText("locationAliasPlaceholder")}
                    className="h-6 min-w-0 flex-1 rounded border border-border bg-background px-1.5 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  />
                  <Button
                    type="button"
                    size="xs"
                    onClick={() => commitAliasEdit(normalizedHostId, workspaceRoot)}
                  >
                    {interfaceText("locationSaveAlias")}
                  </Button>
                </div>
              )}
            </div>
          ) : null}

          {browsedHostFolder ? (
            <div className="mt-1 flex items-center justify-between gap-2 rounded-md border border-dashed border-border/80 px-2 py-1 text-xs">
              <span className="min-w-0 flex-1 truncate font-mono text-muted-foreground">
                {truncateMiddlePath(browsedHostFolder, 24)}
              </span>
              <button
                type="button"
                aria-label={
                  browsedHostFavorite
                    ? interfaceText("locationUnstar")
                    : interfaceText("locationStar")
                }
                onClick={() =>
                  browsedHostFavorite
                    ? removeFavorite(normalizedHostId, browsedHostFolder)
                    : addFavorite(normalizedHostId, browsedHostFolder)
                }
                className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-xs text-foreground hover:bg-muted"
              >
                <StarIcon
                  className={cn("size-3", browsedHostFavorite && "fill-current text-warning")}
                />
                <span>
                  {browsedHostFavorite
                    ? interfaceText("locationUnstar")
                    : interfaceText("locationStar")}
                </span>
              </button>
            </div>
          ) : null}

          {/* Group 2: Favorites grouped per host */}
          <div
            className={cn(
              "px-2 py-1 text-[11px] font-medium tracking-wide text-muted-foreground uppercase",
              (workspaceRoot || browsedHostFolder) && "mt-2 border-t border-border pt-1.5",
            )}
          >
            {interfaceText("locationFavorites")}
          </div>
          {favoriteGroups.length === 0 ? (
            <p className="px-2 py-1 text-xs text-muted-foreground">
              {interfaceText("locationEmptyFavorites")}
            </p>
          ) : (
            favoriteGroups.map(([hostId, items]) => {
              const isCurrentHost = hostId === normalizedHostId;
              const hostObj = hosts.find((candidate) => candidate.host_id === hostId);
              const hostName = hostDisplayName(hostId, hostObj);
              const hostBadge = resolveHostBadge(
                hostId,
                hostName,
                hosts,
                colorPreferences,
                badgePreferences,
              );
              return (
                <div
                  key={hostId}
                  className="mt-1 space-y-0.5"
                  data-testid={`favorites-host-${hostId}`}
                >
                  <div className="flex items-center gap-1.5 px-2 py-0.5 text-xs text-muted-foreground">
                    <HostBadgeMark badge={hostBadge} size="sm" />
                    <span className="truncate font-medium">{hostName}</span>
                  </div>
                  {items.map((fav) => {
                    const key = hostLocationAliasKey(fav.hostId, fav.path);
                    const customAlias = fileBrowserPreferences.aliases[key];
                    const title = customAlias ?? defaultAliasForPath(fav.path);
                    const isInside = isInsidePath(fav.path, workspaceRoot);
                    const clickable = isCurrentHost && (isInside || canBrowseOutside);
                    const selected = isCurrentHost && (browsed ?? workspaceRoot) === fav.path;
                    return (
                      <div key={key} className="rounded-md px-1.5 py-1 hover:bg-muted/60">
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={!clickable}
                            aria-disabled={!clickable || undefined}
                            onClick={() => {
                              if (!clickable) return;
                              onSelectLocation(fav.path === workspaceRoot ? null : fav.path);
                              setOpen(false);
                            }}
                            className={cn(
                              "flex min-w-0 flex-1 flex-col text-left",
                              !clickable && "cursor-not-allowed opacity-55",
                            )}
                          >
                            <div className="flex items-center gap-1.5">
                              <span className="truncate font-medium text-foreground">{title}</span>
                              {selected && (
                                <CheckIcon className="size-3.5 shrink-0 text-primary" aria-hidden />
                              )}
                            </div>
                            <span className="truncate font-mono text-[11px] text-muted-foreground">
                              {truncateMiddlePath(fav.path)}
                            </span>
                            {!isCurrentHost && (
                              <span className="truncate text-[11px] text-muted-foreground">
                                {interfaceText("locationOtherHostHint")}
                              </span>
                            )}
                          </button>
                          <button
                            type="button"
                            aria-label={`${interfaceText("locationEditAlias")} ${title}`}
                            onClick={() =>
                              startAliasEdit("fav", fav.hostId, fav.path, customAlias ?? "")
                            }
                            className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                          >
                            <PencilIcon className="size-3" />
                          </button>
                          <button
                            type="button"
                            aria-label={`${interfaceText("locationUnstar")} ${title}`}
                            onClick={() => removeFavorite(fav.hostId, fav.path)}
                            className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                          >
                            <StarIcon className="size-3.5 fill-current text-warning" />
                          </button>
                        </div>
                        {editingKey === `fav:${key}` && (
                          <div className="mt-1.5 flex items-center gap-1">
                            <input
                              type="text"
                              autoFocus
                              value={aliasDraft}
                              onChange={(event) => setAliasDraft(event.target.value)}
                              onKeyDown={(event) => {
                                if (event.key === "Enter") commitAliasEdit(fav.hostId, fav.path);
                                if (event.key === "Escape") setEditingKey(null);
                              }}
                              placeholder={interfaceText("locationAliasPlaceholder")}
                              className="h-6 min-w-0 flex-1 rounded border border-border bg-background px-1.5 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            />
                            <Button
                              type="button"
                              size="xs"
                              onClick={() => commitAliasEdit(fav.hostId, fav.path)}
                            >
                              {interfaceText("locationSaveAlias")}
                            </Button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              );
            })
          )}

          {/* Group 3: Server shared folders */}
          <div className="mt-2 border-t border-border pt-1.5 px-2 py-1 text-[11px] font-medium tracking-wide text-muted-foreground uppercase">
            {interfaceText("locationServerFolders")}
          </div>
          {serverFolders.length === 0 ? (
            <p className="px-2 py-1 text-xs text-muted-foreground">
              {interfaceText("locationEmptyServerFolders")}
            </p>
          ) : (
            <div className="space-y-0.5">
              {serverFolders.map((folder) => {
                const targetPath = formatServerFolderPath(folder.id);
                const selected =
                  activeServerPath?.folderId === folder.id && !activeServerPath.relativePath;
                const rowAccess = effectiveServerAccess(folder);
                const accessText = serverAccessLabel(rowAccess);
                return (
                  <div
                    key={folder.id}
                    className="flex items-center gap-1 rounded-md px-1.5 py-1 hover:bg-muted/60"
                    data-testid={`server-folder-row-${folder.id}`}
                  >
                    <button
                      type="button"
                      disabled={!folder.abilities.read}
                      aria-disabled={!folder.abilities.read || undefined}
                      onClick={() => {
                        if (!folder.abilities.read) return;
                        onSelectLocation(targetPath);
                        setOpen(false);
                      }}
                      className={cn(
                        "flex min-w-0 flex-1 items-center gap-2 text-left",
                        !folder.abilities.read && "cursor-not-allowed opacity-55",
                      )}
                    >
                      <ServerFolderBadgeMark size="sm" />
                      <span className="min-w-0 flex-1 truncate font-medium text-foreground">
                        {folder.alias}
                      </span>
                      <span
                        className={cn(
                          "shrink-0 rounded px-1.5 py-0.5 text-[11px] font-medium",
                          serverAccessClass(rowAccess),
                        )}
                      >
                        {accessText}
                      </span>
                      {selected && (
                        <CheckIcon className="size-3.5 shrink-0 text-primary" aria-hidden />
                      )}
                    </button>
                    {folder.abilities.manage && (
                      <button
                        type="button"
                        aria-label={`${folder.alias} ${interfaceText("locationSharingSettings")}`}
                        onClick={() => {
                          setOpen(false);
                          setSettingsFolderId(folder.id);
                        }}
                        className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <SettingsIcon className="size-3.5" />
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </PopoverContent>
      </Popover>

      {settingsFolderId !== null && (
        <ServerFolderSettingsDialog
          folderId={settingsFolderId}
          open
          onOpenChange={(nextOpen) => {
            if (!nextOpen) setSettingsFolderId(null);
          }}
        />
      )}
    </>
  );
}
