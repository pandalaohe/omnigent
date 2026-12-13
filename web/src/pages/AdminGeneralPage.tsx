import { useState } from "react";
import {
  AlertTriangleIcon,
  ArchiveIcon,
  CheckIcon,
  EyeIcon,
  FolderIcon,
  PauseIcon,
  ShieldCheckIcon,
} from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { ProactiveAgentAdminControls } from "@/components/ProactiveAgentAdminControls";
import { ProactiveAgentSettingControl } from "@/components/ProactiveAgentSettingControl";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useProactiveAgentSettings } from "@/hooks/useProactiveAgentSettings";
import { useSharing, useSetSharing } from "@/hooks/useSharing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSingleUserMode, type SiblingSessionDestinations } from "@/lib/capabilities";
import { PROACTIVE_AGENT_DISPLAY_NAME } from "@/lib/proactiveInbox";
import { Link } from "@/lib/routing";
import {
  formatArchiveBytes,
  useInitializeSessionArchive,
  usePreviewSessionArchive,
  usePreviewSessionAutoArchive,
  useSessionArchive,
  useUpdateSessionArchiveMonths,
  useUpdateSessionAutoArchiveDays,
  type SessionArchiveEffectiveState,
  type SessionArchivePreview,
  type SessionAutoArchivePreview,
} from "@/lib/sessionArchiveApi";
import {
  ATTACHMENT_SIZE_LIMIT_ENTRY,
  NESTED_AGENT_DESTINATIONS_ENTRY,
  PROACTIVE_AGENT_WORKSPACE_ENTRY,
  SESSION_ARCHIVE_AUTO_ENTRY,
  SESSION_ARCHIVE_RETENTION_ENTRY,
} from "@/pages/settings/search/catalog/admin";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";

const BYTES_PER_MB = 1024 * 1024;
const MAX_ATTACHMENT_LIMIT_MB = 102_400;
const MAX_RETENTION_MONTHS = 120;
const MAX_AUTO_ARCHIVE_DAYS = 3650;

/** Short labels for the auto-archive exclusion buckets the preview counts. */
const AUTO_ARCHIVE_EXCLUSIONS: { key: string; label: string }[] = [
  { key: "busy", label: "running" },
  { key: "pending_prompt", label: "awaiting a reply" },
  { key: "scheduled_or_timer", label: "scheduled" },
  { key: "keep_warm", label: "kept warm" },
  { key: "pinned", label: "pinned or retained" },
  { key: "active_descendant", label: "with live children" },
];

/** One line describing what a preview would archive, in the row's own words. */
function describeAutoArchivePreview(preview: SessionAutoArchivePreview): string {
  const exclusions = AUTO_ARCHIVE_EXCLUSIONS.map(({ key, label }) => ({
    label,
    count: preview.excluded_counts[key] ?? 0,
  })).filter((entry) => entry.count > 0);
  const skipped = exclusions.length
    ? ` Saves ${exclusions.map((entry) => `${entry.count} ${entry.label}`).join(", ")}.`
    : "";
  const orphans =
    preview.orphaned_under_archived > 0
      ? ` ${preview.orphaned_under_archived} of them sit under an already archived parent.`
      : "";
  const truncated = preview.truncated ? " Counts cover the first rows scanned." : "";
  if (preview.total_count === 0) {
    return `Nothing is idle enough to archive today.${skipped}${orphans}${truncated}`;
  }
  return `Would archive ${preview.total_count} ${
    preview.total_count === 1 ? "session" : "sessions"
  } (${preview.top_level_count} top-level, ${preview.child_count} child).${skipped}${orphans}${truncated}`;
}

function archiveStateMeta(state: SessionArchiveEffectiveState): {
  label: string;
  className: string;
  icon: typeof ShieldCheckIcon;
} {
  if (state === "running") {
    return {
      label: "Running",
      className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
      icon: ShieldCheckIcon,
    };
  }
  if (state === "dry-run") {
    return {
      label: "Dry run",
      className: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-400",
      icon: EyeIcon,
    };
  }
  if (state === "blocked") {
    return {
      label: "Blocked",
      className: "border-destructive/40 bg-destructive/10 text-destructive",
      icon: AlertTriangleIcon,
    };
  }
  return {
    label: "Off",
    className: "border-border bg-muted/60 text-muted-foreground",
    icon: PauseIcon,
  };
}

function formatLimitMb(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || bytes <= 0) return "0";
  // Never round a small positive byte cap down to "0" (which means unlimited).
  return String(Math.max(1, Math.round(bytes / BYTES_PER_MB)));
}

const AGENT_DESTINATIONS: {
  id: SiblingSessionDestinations;
  label: string;
  description: string;
}[] = [
  {
    id: "current_host",
    label: "Current host only",
    description: "New agents must run on the same host as the session they are added from.",
  },
  {
    id: "current_host_or_new_sandbox",
    label: "Current host or new sandbox",
    description: "New agents can use the current host or start in a fresh managed sandbox.",
  },
  {
    id: "any_host",
    label: "Any available host",
    description:
      "New agents can use the current host, another connected host, or a fresh managed sandbox.",
  },
];

export function AdminGeneralPage() {
  const info = useServerInfo();
  const isAdmin = useIsAdmin();
  const canManage = isSingleUserMode(info) || isAdmin;
  const nestedAgentsEnabled = info !== "loading" && info.sibling_sessions === true;
  const attachmentsConfigurable =
    info !== "loading" && info.attachment_oversize_to_filesystem === true;
  const sessionArchiveAvailable = info !== "loading" && info.session_archive_available === true;
  const { available: advisorAvailable, settings: advisorSettings } = useProactiveAgentSettings();
  const {
    data: sharing,
    error: sharingError,
    isLoading,
  } = useSharing({ enabled: canManage && (nestedAgentsEnabled || attachmentsConfigurable) });
  const {
    data: sessionArchive,
    error: sessionArchiveError,
    isLoading: sessionArchiveLoading,
  } = useSessionArchive({ enabled: canManage && sessionArchiveAvailable });
  const setSharing = useSetSharing();
  const updateRetentionMonths = useUpdateSessionArchiveMonths();
  const initializeArchive = useInitializeSessionArchive();
  const previewArchive = usePreviewSessionArchive();
  const updateAutoArchiveDays = useUpdateSessionAutoArchiveDays();
  const previewAutoArchive = usePreviewSessionAutoArchive();
  const [destinationError, setDestinationError] = useState<string | null>(null);
  const [draftLimitMb, setDraftLimitMb] = useState<string | null>(null);
  const [limitError, setLimitError] = useState<string | null>(null);
  const [limitSaved, setLimitSaved] = useState(false);
  const [draftRetentionMonths, setDraftRetentionMonths] = useState<string | null>(null);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [archiveSaved, setArchiveSaved] = useState(false);
  const [archivePreview, setArchivePreview] = useState<SessionArchivePreview | null>(null);
  const [draftAutoTopDays, setDraftAutoTopDays] = useState<string | null>(null);
  const [draftAutoChildDays, setDraftAutoChildDays] = useState<string | null>(null);
  const [autoError, setAutoError] = useState<string | null>(null);
  const [autoSaved, setAutoSaved] = useState(false);
  const [autoPreview, setAutoPreview] = useState<SessionAutoArchivePreview | null>(null);
  const destinations = sharing?.sibling_session_destinations ?? "any_host";
  const destination = AGENT_DESTINATIONS.find((option) => option.id === destinations);
  const serverLimitMb = formatLimitMb(
    sharing?.attachment_max_file_bytes !== undefined
      ? sharing.attachment_max_file_bytes
      : info !== "loading"
        ? info.attachment_limits?.file_bytes
        : undefined,
  );
  const limitValue = draftLimitMb ?? serverLimitMb;
  const isLimitDirty = draftLimitMb !== null && draftLimitMb.trim() !== serverLimitMb;
  const limitEditable = sharing?.attachment_max_file_bytes_editable === true;
  const showAttachmentLimit =
    attachmentsConfigurable &&
    sharing !== undefined &&
    sharing.attachment_max_file_bytes_editable !== undefined;
  const serverRetentionMonths =
    sessionArchive !== undefined ? String(sessionArchive.retention_months) : "0";
  const retentionValue = draftRetentionMonths ?? serverRetentionMonths;
  const isRetentionDirty =
    draftRetentionMonths !== null && draftRetentionMonths.trim() !== serverRetentionMonths;
  const maxRetentionMonths = sessionArchive?.retention_months_max ?? MAX_RETENTION_MONTHS;
  const autoArchive = sessionArchive?.auto_archive;
  const autoTopValue = draftAutoTopDays ?? (autoArchive ? String(autoArchive.days) : "0");
  const autoChildValue = draftAutoChildDays ?? (autoArchive ? String(autoArchive.child_days) : "0");
  const isAutoDirty =
    (draftAutoTopDays !== null &&
      autoArchive !== undefined &&
      draftAutoTopDays.trim() !== String(autoArchive.days)) ||
    (draftAutoChildDays !== null &&
      autoArchive !== undefined &&
      draftAutoChildDays.trim() !== String(autoArchive.child_days));
  const maxAutoDays = autoArchive?.max_days ?? MAX_AUTO_ARCHIVE_DAYS;
  const autoArchiveAvailable = autoArchive !== undefined && autoArchive.state !== "unavailable";

  function saveRetentionMonths() {
    if (!sessionArchive || updateRetentionMonths.isPending || !isRetentionDirty) return;
    const trimmed = retentionValue.trim();
    if (!/^\d+$/.test(trimmed)) {
      setArchiveError("Enter a whole number of months (0 to disable).");
      return;
    }
    const months = Number.parseInt(trimmed, 10);
    if (!Number.isSafeInteger(months) || months < 0 || months > maxRetentionMonths) {
      setArchiveError(`Enter a window between 0 and ${maxRetentionMonths} months.`);
      return;
    }
    setArchiveError(null);
    setArchiveSaved(false);
    setArchivePreview(null);
    updateRetentionMonths.mutate(months, {
      onSuccess: () => {
        setDraftRetentionMonths(null);
        setArchiveSaved(true);
      },
      onError: (error) => setArchiveError(error.message),
    });
  }

  function handleInitializeArchive() {
    if (!sessionArchive?.can_initialize || initializeArchive.isPending) return;
    setArchiveError(null);
    initializeArchive.mutate(undefined, {
      onError: (error) => setArchiveError(error.message),
    });
  }

  function handlePreviewArchive() {
    if (previewArchive.isPending) return;
    setArchiveError(null);
    const trimmed = retentionValue.trim();
    const candidate = /^\d+$/.test(trimmed) ? Number.parseInt(trimmed, 10) : undefined;
    previewArchive.mutate(candidate, {
      onSuccess: (result) => setArchivePreview(result),
      onError: (error) => setArchiveError(error.message),
    });
  }

  function saveAutoArchiveDays() {
    if (!autoArchive || updateAutoArchiveDays.isPending || !isAutoDirty) return;
    const top = autoTopValue.trim();
    const child = autoChildValue.trim();
    if (!/^\d+$/.test(top) || !/^\d+$/.test(child)) {
      setAutoError("Enter whole days for both windows (0 turns a tier off).");
      return;
    }
    const days = Number.parseInt(top, 10);
    const childDays = Number.parseInt(child, 10);
    if (days > maxAutoDays || childDays > maxAutoDays) {
      setAutoError(`Enter between 0 and ${maxAutoDays} days.`);
      return;
    }
    // Save only the windows the admin changed, so an untouched tier keeps
    // following its config default instead of freezing today's value.
    const update: { days?: number; childDays?: number } = {};
    if (top !== String(autoArchive.days)) update.days = days;
    if (child !== String(autoArchive.child_days)) update.childDays = childDays;
    if (update.days === undefined && update.childDays === undefined) return;
    setAutoError(null);
    setAutoSaved(false);
    setAutoPreview(null);
    updateAutoArchiveDays.mutate(update, {
      onSuccess: () => {
        setDraftAutoTopDays(null);
        setDraftAutoChildDays(null);
        setAutoSaved(true);
      },
      onError: (error) => setAutoError(error.message),
    });
  }

  function handlePreviewAutoArchive() {
    if (previewAutoArchive.isPending || !autoArchive) return;
    setAutoError(null);
    const parsed = (value: string): number | undefined =>
      /^\d+$/.test(value.trim()) ? Number.parseInt(value.trim(), 10) : undefined;
    previewAutoArchive.mutate(
      { days: parsed(autoTopValue), childDays: parsed(autoChildValue), limit: 50 },
      {
        onSuccess: (result) => setAutoPreview(result),
        onError: (error) => setAutoError(error.message),
      },
    );
  }

  function chooseDestinations(value: SiblingSessionDestinations) {
    if (
      value === destinations ||
      !sharing?.sibling_session_destinations_editable ||
      setSharing.isPending
    )
      return;
    setDestinationError(null);
    setSharing.mutate(
      { sibling_session_destinations: value },
      { onError: (error) => setDestinationError(error.message) },
    );
  }

  function saveAttachmentLimit() {
    if (!limitEditable || setSharing.isPending || !isLimitDirty) return;
    const trimmed = limitValue.trim();
    if (!/^\d+$/.test(trimmed)) {
      setLimitError("Enter a whole number of MB (0 for unlimited).");
      return;
    }
    const mb = Number.parseInt(trimmed, 10);
    if (!Number.isSafeInteger(mb) || mb < 0 || mb > MAX_ATTACHMENT_LIMIT_MB) {
      setLimitError(`Enter a limit between 0 and ${MAX_ATTACHMENT_LIMIT_MB} MB.`);
      return;
    }
    setLimitError(null);
    setLimitSaved(false);
    setSharing.mutate(
      { attachment_max_file_bytes: mb === 0 ? 0 : mb * BYTES_PER_MB },
      {
        onSuccess: () => {
          setDraftLimitMb(null);
          setLimitSaved(true);
        },
        onError: (error) => setLimitError(error.message),
      },
    );
  }

  if (
    !nestedAgentsEnabled &&
    !advisorAvailable &&
    !attachmentsConfigurable &&
    !sessionArchiveAvailable
  ) {
    return null;
  }
  return (
    <PageScroll maxWidthClassName="max-w-4xl" contentClassName="px-4 md:px-8" extraBottom="2.5rem">
      <h1 className="text-2xl font-medium">Admin settings</h1>
      <p className="mt-1 mb-6 text-sm text-muted-foreground">Server-wide settings for all users.</p>
      {!canManage ? (
        <p className="text-ui text-muted-foreground">
          You don't have permission to manage server settings.
        </p>
      ) : (
        <>
          {(isLoading || sessionArchiveLoading) && (
            <p className="text-ui text-muted-foreground">Loading...</p>
          )}
          {advisorAvailable && advisorSettings?.can_manage_workspace !== false && (
            <SettingsGroup
              title={PROACTIVE_AGENT_DISPLAY_NAME}
              testId="settings-group-admin-proactive-agent"
            >
              <ProactiveAgentSettingControl
                scope="workspace"
                entry={PROACTIVE_AGENT_WORKSPACE_ENTRY}
              >
                <div className="border-t border-border pt-4">
                  <ProactiveAgentAdminControls />
                </div>
              </ProactiveAgentSettingControl>
            </SettingsGroup>
          )}
          {nestedAgentsEnabled && sharing && (
            <SettingsGroup title="Nested agents" testId="settings-group-agent-destinations">
              <SettingsItem
                entry={NESTED_AGENT_DESTINATIONS_ENTRY}
                className="flex flex-col gap-3 md:flex-row-reverse md:items-start md:gap-6"
              >
                <Select
                  value={destinations}
                  onValueChange={(value) => chooseDestinations(value as SiblingSessionDestinations)}
                  disabled={!sharing.sibling_session_destinations_editable || setSharing.isPending}
                  componentId="settings.admin.agent_destinations"
                  valueHasNoPii
                >
                  <SelectTrigger
                    {...settingsControlProps(NESTED_AGENT_DESTINATIONS_ENTRY)}
                    className="w-full shrink-0 md:w-64"
                  >
                    <SelectValue>{destination?.label ?? destinations}</SelectValue>
                  </SelectTrigger>
                  <SelectContent
                    {...settingsOverlayProps(NESTED_AGENT_DESTINATIONS_ENTRY)}
                    position="popper"
                    align="end"
                    className="w-[30rem] max-w-[calc(100vw-2rem)]"
                  >
                    {AGENT_DESTINATIONS.filter(
                      (option) =>
                        sharing.sibling_session_destinations_options?.includes(option.id) ?? true,
                    ).map((option) => (
                      <SelectItem key={option.id} value={option.id} textValue={option.label}>
                        <span className="flex flex-col gap-1">
                          <span className="font-medium">{option.label}</span>
                          <span className="text-sm leading-normal whitespace-normal text-muted-foreground">
                            {option.description}
                          </span>
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <div className="min-w-0 flex-1 md:pt-1">
                  <SettingsEntryLabel
                    entry={NESTED_AGENT_DESTINATIONS_ENTRY}
                    description={destination?.description}
                  />
                </div>
              </SettingsItem>
            </SettingsGroup>
          )}
          {showAttachmentLimit && (
            <SettingsGroup title="Attachments" testId="settings-group-admin-attachments">
              <SettingsItem
                entry={ATTACHMENT_SIZE_LIMIT_ENTRY}
                className="flex flex-col gap-3 md:flex-row-reverse md:items-start md:gap-6"
              >
                <div className="flex shrink-0 items-center gap-2">
                  <Input
                    {...settingsControlProps(ATTACHMENT_SIZE_LIMIT_ENTRY)}
                    type="number"
                    min={0}
                    max={MAX_ATTACHMENT_LIMIT_MB}
                    step={1}
                    inputMode="numeric"
                    value={limitValue}
                    onChange={(event) => {
                      setDraftLimitMb(event.target.value);
                      setLimitError(null);
                      setLimitSaved(false);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        saveAttachmentLimit();
                      }
                    }}
                    disabled={!limitEditable || setSharing.isPending}
                    className="w-28"
                  />
                  <span className="text-sm text-muted-foreground">MB</span>
                  <Button
                    {...settingsControlProps(ATTACHMENT_SIZE_LIMIT_ENTRY, "save")}
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={saveAttachmentLimit}
                    disabled={!limitEditable || setSharing.isPending || !isLimitDirty}
                  >
                    Save
                  </Button>
                  {limitSaved && (
                    <span role="status" className="text-sm text-muted-foreground">
                      Saved
                    </span>
                  )}
                </div>
                <div className="min-w-0 flex-1 md:pt-1">
                  <SettingsEntryLabel entry={ATTACHMENT_SIZE_LIMIT_ENTRY} />
                </div>
              </SettingsItem>
            </SettingsGroup>
          )}
          {sessionArchiveAvailable && sessionArchive && (
            <SettingsGroup title="Session archive" testId="settings-group-admin-session-archive">
              <SettingsItem entry={SESSION_ARCHIVE_RETENTION_ENTRY} className="flex flex-col gap-4">
                <div className="flex flex-col gap-3 md:flex-row-reverse md:items-start md:gap-6">
                  <div className="flex flex-wrap shrink-0 items-center gap-2">
                    <Input
                      {...settingsControlProps(SESSION_ARCHIVE_RETENTION_ENTRY)}
                      type="number"
                      min={0}
                      max={maxRetentionMonths}
                      step={1}
                      inputMode="numeric"
                      value={retentionValue}
                      onChange={(event) => {
                        setDraftRetentionMonths(event.target.value);
                        setArchiveError(null);
                        setArchiveSaved(false);
                      }}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") {
                          event.preventDefault();
                          saveRetentionMonths();
                        }
                      }}
                      disabled={updateRetentionMonths.isPending}
                      className="w-24"
                    />
                    <span className="text-sm text-muted-foreground">months</span>
                    <Button
                      {...settingsControlProps(SESSION_ARCHIVE_RETENTION_ENTRY, "save")}
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={saveRetentionMonths}
                      disabled={updateRetentionMonths.isPending || !isRetentionDirty}
                    >
                      Save
                    </Button>
                    {archiveSaved && (
                      <span
                        role="status"
                        className="inline-flex items-center gap-1 text-sm text-muted-foreground"
                      >
                        <CheckIcon className="h-3.5 w-3.5" />
                        Saved
                      </span>
                    )}
                  </div>
                  <div className="min-w-0 flex-1 md:pt-1">
                    <SettingsEntryLabel entry={SESSION_ARCHIVE_RETENTION_ENTRY} />
                    {sessionArchive.cutoff_iso && (
                      <p className="mt-1 text-xs text-muted-foreground">
                        Live cutoff: <span className="font-mono">{sessionArchive.cutoff_iso}</span>
                      </p>
                    )}
                  </div>
                </div>

                <div className="space-y-2.5 border-t border-border pt-3">
                  <div className="flex flex-wrap items-center gap-2">
                    {(() => {
                      const badge = archiveStateMeta(sessionArchive.state);
                      const StateIcon = badge.icon;
                      return (
                        <span
                          data-testid="session-archive-state-badge"
                          className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 text-xs font-medium ${badge.className}`}
                        >
                          <StateIcon className="h-3.5 w-3.5 shrink-0" />
                          {badge.label}
                        </span>
                      );
                    })()}
                    <div
                      className="flex min-w-0 max-w-full items-center gap-1.5 text-xs text-muted-foreground"
                      title={sessionArchive.archive_dir ?? "Not configured in config.yaml"}
                    >
                      <FolderIcon className="h-3.5 w-3.5 shrink-0" />
                      <span className="min-w-0 truncate font-mono">
                        {sessionArchive.archive_dir ?? "Folder not configured"}
                      </span>
                    </div>
                    {sessionArchive.free_bytes !== null && (
                      <span className="text-xs text-muted-foreground">
                        {formatArchiveBytes(sessionArchive.free_bytes)} free
                      </span>
                    )}
                  </div>

                  {sessionArchive.state === "blocked" && sessionArchive.blocked_detail && (
                    <p role="status" className="text-xs text-destructive">
                      {sessionArchive.blocked_detail}
                    </p>
                  )}

                  {sessionArchive.last_run && (
                    <p className="text-xs text-muted-foreground">
                      Last run ({sessionArchive.last_run.mode}):{" "}
                      {sessionArchive.last_run.trees_packed ?? 0} packed,{" "}
                      {sessionArchive.last_run.sessions_deleted ?? 0} sessions deleted
                      {(sessionArchive.last_run.errors ?? 0) > 0
                        ? `, ${sessionArchive.last_run.errors} errors`
                        : ""}
                    </p>
                  )}

                  {archivePreview && (
                    <p
                      role="status"
                      data-testid="session-archive-preview-result"
                      className="text-xs text-foreground"
                    >
                      Preview:{" "}
                      {archivePreview.tree_count === 0
                        ? "No eligible session trees"
                        : `${archivePreview.tree_count} ${archivePreview.tree_count === 1 ? "tree" : "trees"} (${archivePreview.session_count} ${archivePreview.session_count === 1 ? "session" : "sessions"}) eligible`}
                      {archivePreview.cutoff_iso
                        ? ` before ${archivePreview.cutoff_iso.slice(0, 10)} UTC`
                        : ""}
                    </p>
                  )}

                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    {sessionArchive.can_initialize && (
                      <Button
                        {...settingsControlProps(SESSION_ARCHIVE_RETENTION_ENTRY, "initialize")}
                        type="button"
                        size="sm"
                        variant="default"
                        onClick={handleInitializeArchive}
                        disabled={initializeArchive.isPending}
                      >
                        {initializeArchive.isPending ? "Initializing..." : "Initialize"}
                      </Button>
                    )}
                    <Button
                      {...settingsControlProps(SESSION_ARCHIVE_RETENTION_ENTRY, "preview")}
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={handlePreviewArchive}
                      disabled={previewArchive.isPending}
                    >
                      {previewArchive.isPending ? "Previewing..." : "Preview"}
                    </Button>
                    <Button
                      {...settingsControlProps(SESSION_ARCHIVE_RETENTION_ENTRY, "browse")}
                      asChild
                      type="button"
                      size="sm"
                      variant="outline"
                    >
                      <Link to="/settings/cold-archive">
                        <ArchiveIcon className="mr-1.5 h-3.5 w-3.5" />
                        Browse cold archive
                        {sessionArchive.months.length > 0
                          ? ` (${sessionArchive.months.length})`
                          : ""}
                      </Link>
                    </Button>
                  </div>
                </div>
              </SettingsItem>
              {autoArchiveAvailable && (
                <SettingsItem entry={SESSION_ARCHIVE_AUTO_ENTRY} className="flex flex-col gap-4">
                  <div className="flex flex-col gap-3 md:flex-row-reverse md:items-start md:gap-6">
                    <div className="flex flex-col gap-2 md:w-56 md:shrink-0">
                      <div className="flex items-center gap-2">
                        <Input
                          {...settingsControlProps(SESSION_ARCHIVE_AUTO_ENTRY, "top-days")}
                          type="number"
                          min={0}
                          max={maxAutoDays}
                          step={1}
                          inputMode="numeric"
                          value={autoTopValue}
                          onChange={(event) => {
                            setDraftAutoTopDays(event.target.value);
                            setAutoError(null);
                            setAutoSaved(false);
                          }}
                          disabled={updateAutoArchiveDays.isPending}
                          className="w-20"
                        />
                        <span className="text-sm text-muted-foreground">top-level days</span>
                      </div>
                      <div className="flex items-center gap-2">
                        <Input
                          {...settingsControlProps(SESSION_ARCHIVE_AUTO_ENTRY, "child-days")}
                          type="number"
                          min={0}
                          max={maxAutoDays}
                          step={1}
                          inputMode="numeric"
                          value={autoChildValue}
                          onChange={(event) => {
                            setDraftAutoChildDays(event.target.value);
                            setAutoError(null);
                            setAutoSaved(false);
                          }}
                          disabled={updateAutoArchiveDays.isPending}
                          className="w-20"
                        />
                        <span className="text-sm text-muted-foreground">child days</span>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          {...settingsControlProps(SESSION_ARCHIVE_AUTO_ENTRY, "save")}
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={saveAutoArchiveDays}
                          disabled={updateAutoArchiveDays.isPending || !isAutoDirty}
                        >
                          Save idle windows
                        </Button>
                        <Button
                          {...settingsControlProps(SESSION_ARCHIVE_AUTO_ENTRY, "preview")}
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={handlePreviewAutoArchive}
                          disabled={previewAutoArchive.isPending}
                        >
                          {previewAutoArchive.isPending ? "Checking..." : "Preview idle archive"}
                        </Button>
                        {autoSaved && (
                          <span
                            role="status"
                            className="inline-flex items-center gap-1 text-sm text-muted-foreground"
                          >
                            <CheckIcon className="h-3.5 w-3.5" />
                            Saved
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="min-w-0 flex-1 md:pt-1">
                      <SettingsEntryLabel entry={SESSION_ARCHIVE_AUTO_ENTRY} />
                      <p className="mt-1 text-xs text-muted-foreground">
                        {autoArchive.state === "off"
                          ? "Off: nothing is archived automatically."
                          : autoArchive.dry_run
                            ? "Dry run: candidates are logged and counted, nothing is archived."
                            : "On: idle sessions are archived on the hourly sweep."}
                      </p>
                    </div>
                  </div>
                  {autoError && (
                    <p role="alert" className="text-xs text-destructive">
                      {autoError}
                    </p>
                  )}
                  {autoPreview && (
                    <p
                      role="status"
                      data-testid="session-auto-archive-preview-result"
                      className="text-xs text-foreground"
                    >
                      {describeAutoArchivePreview(autoPreview)}
                    </p>
                  )}
                </SettingsItem>
              )}
            </SettingsGroup>
          )}
          {(limitError ||
            destinationError ||
            sharingError ||
            archiveError ||
            sessionArchiveError) && (
            <div
              role="alert"
              className="mt-3 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
            >
              {limitError ??
                destinationError ??
                sharingError?.message ??
                archiveError ??
                sessionArchiveError?.message}
            </div>
          )}
        </>
      )}
    </PageScroll>
  );
}
