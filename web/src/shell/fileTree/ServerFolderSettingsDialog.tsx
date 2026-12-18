import { useEffect, useState } from "react";

import { HostBadgeMark } from "@/components/AgentBadge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useHostBadgePreferences } from "@/hooks/useHostBadgePreferences";
import { useHostColorPreferences } from "@/hooks/useHostColorPreferences";
import { useOptionalHosts } from "@/hooks/useHosts";
import {
  ServerFolderRevisionConflictError,
  useServerFolderSettings,
  useUpdateServerFolderSettings,
  type ServerFolderAccess,
} from "@/hooks/useServerFolders";
import { hostDisplayName, resolveHostBadge } from "@/lib/hostColors";
import { interfaceText } from "@/lib/interfaceText";
import { cn } from "@/lib/utils";

const ACCESS_OPTIONS: readonly ServerFolderAccess[] = ["none", "read", "write"];

function accessButtonLabel(level: ServerFolderAccess): string {
  switch (level) {
    case "none":
      return interfaceText("serverFolderPermNone");
    case "read":
      return interfaceText("serverFolderPermRead");
    case "write":
      return interfaceText("serverFolderPermWrite");
  }
}

export interface ServerFolderSettingsDialogProps {
  folderId: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function ServerFolderSettingsDialog({
  folderId,
  open,
  onOpenChange,
}: ServerFolderSettingsDialogProps) {
  const settingsQuery = useServerFolderSettings(folderId, open);
  const updateMutation = useUpdateServerFolderSettings(folderId);
  const { data: hosts = [] } = useOptionalHosts();
  const colorPreferences = useHostColorPreferences();
  const badgePreferences = useHostBadgePreferences();

  const [alias, setAlias] = useState("");
  const [hostAccess, setHostAccess] = useState<Record<string, ServerFolderAccess>>({});
  const [otherHosts, setOtherHosts] = useState<ServerFolderAccess>("none");
  const [conflictMessage, setConflictMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    const data = settingsQuery.data;
    if (!data || !open) return;
    setAlias(data.alias);
    setHostAccess(data.hosts);
    setOtherHosts(data.other_hosts);
    setConflictMessage(null);
    setErrorMessage(null);
  }, [settingsQuery.data, open]);

  const handleSave = async () => {
    const loaded = settingsQuery.data;
    if (!loaded) return;
    setConflictMessage(null);
    setErrorMessage(null);
    try {
      await updateMutation.mutateAsync({
        alias: alias.trim() || loaded.alias,
        hosts: hostAccess,
        other_hosts: otherHosts,
        revision: loaded.revision,
      });
      onOpenChange(false);
    } catch (error) {
      if (error instanceof ServerFolderRevisionConflictError) {
        setConflictMessage(error.message);
      } else {
        setErrorMessage(error instanceof Error ? error.message : String(error));
      }
    }
  };

  const knownHostIds = Array.from(
    new Set([...hosts.map((host) => host.host_id), ...Object.keys(hostAccess)]),
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg" data-testid="server-folder-settings-dialog">
        <DialogHeader>
          <DialogTitle>{interfaceText("serverFolderSettingsTitle")}</DialogTitle>
          <DialogDescription>{interfaceText("serverFolderSettingsNote")}</DialogDescription>
        </DialogHeader>

        {settingsQuery.isLoading ? (
          <p className="py-4 text-sm text-muted-foreground">Loading…</p>
        ) : settingsQuery.isError ? (
          <div className="space-y-2 py-2">
            <p className="text-sm text-destructive" role="alert">
              {interfaceText("serverFolderLoadFailed")}
            </p>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void settingsQuery.refetch()}
            >
              {interfaceText("serverFolderReload")}
            </Button>
          </div>
        ) : settingsQuery.data ? (
          <div className="space-y-4">
            <div className="space-y-1.5">
              <label
                htmlFor="server-folder-alias-input"
                className="block text-xs font-medium text-foreground"
              >
                {interfaceText("serverFolderAliasLabel")}
              </label>
              <input
                id="server-folder-alias-input"
                type="text"
                value={alias}
                onChange={(event) => setAlias(event.target.value)}
                className="h-8 w-full rounded-md border border-border bg-background px-2.5 text-sm text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs font-medium text-muted-foreground">
                <span>{interfaceText("serverFolderHostColumn")}</span>
                <span>{interfaceText("locationSharingSettings")}</span>
              </div>
              <div className="max-h-56 space-y-2 overflow-y-auto pr-1">
                {knownHostIds.map((id) => {
                  const hostObj = hosts.find((candidate) => candidate.host_id === id);
                  const displayName = hostDisplayName(id, hostObj);
                  const badge = resolveHostBadge(
                    id,
                    displayName,
                    hosts,
                    colorPreferences,
                    badgePreferences,
                  );
                  const value = hostAccess[id] ?? otherHosts;
                  return (
                    <div
                      key={id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 px-2.5 py-1.5"
                      data-testid="server-folder-host-row"
                      data-host-id={id}
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <HostBadgeMark badge={badge} size="sm" />
                        <span className="truncate text-sm text-foreground">{displayName}</span>
                      </div>
                      <div
                        className="flex items-center gap-1"
                        role="group"
                        aria-label={displayName}
                      >
                        {ACCESS_OPTIONS.map((option) => (
                          <button
                            key={option}
                            type="button"
                            aria-pressed={value === option}
                            onClick={() =>
                              setHostAccess((prev) => ({
                                ...prev,
                                [id]: option,
                              }))
                            }
                            className={cn(
                              "rounded border px-2 py-0.5 text-xs transition-colors",
                              value === option
                                ? "border-foreground bg-muted font-medium text-foreground"
                                : "border-border text-muted-foreground hover:text-foreground",
                            )}
                          >
                            {accessButtonLabel(option)}
                          </button>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-muted/30 px-2.5 py-2">
              <span className="text-xs font-medium text-foreground">
                {interfaceText("serverFolderOtherHostsLabel")}
              </span>
              <div
                className="flex items-center gap-1"
                role="group"
                aria-label={interfaceText("serverFolderOtherHostsLabel")}
              >
                {ACCESS_OPTIONS.map((option) => (
                  <button
                    key={option}
                    type="button"
                    aria-pressed={otherHosts === option}
                    onClick={() => setOtherHosts(option)}
                    className={cn(
                      "rounded border px-2 py-0.5 text-xs transition-colors",
                      otherHosts === option
                        ? "border-foreground bg-background font-medium text-foreground"
                        : "border-border text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {accessButtonLabel(option)}
                  </button>
                ))}
              </div>
            </div>

            {conflictMessage !== null && (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warning/50 bg-warning/10 px-2.5 py-2 text-xs text-foreground"
              >
                <span>
                  {interfaceText("serverFolderConflict")}
                  {conflictMessage ? ` (${conflictMessage})` : ""}
                </span>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={() => void settingsQuery.refetch()}
                >
                  {interfaceText("serverFolderReload")}
                </Button>
              </div>
            )}

            {errorMessage && (
              <p className="text-xs text-destructive" role="alert">
                {errorMessage}
              </p>
            )}
          </div>
        ) : null}

        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
            {interfaceText("locationCancel")}
          </Button>
          <Button
            type="button"
            disabled={!settingsQuery.data || updateMutation.isPending}
            onClick={() => void handleSave()}
          >
            {interfaceText("serverFolderSave")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
