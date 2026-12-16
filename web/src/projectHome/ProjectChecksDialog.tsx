import { useState, type FormEvent, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Trash2Icon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Combobox } from "@/components/ui/combobox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { authenticatedFetch } from "@/lib/identity";
import { Link } from "@/lib/routing";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { commonTimezones, localTimezone } from "@/lib/timezones";

type Source = "ci" | "github";
type Target = "original" | "new_session" | "child";
type Status =
  | "pending"
  | "scheduled"
  | "delivering"
  | "queued"
  | "delivered"
  | "held"
  | "superseded"
  | "resolved"
  | "unconfirmed";

interface Arrangement {
  mode: "now" | "daily";
  target: Target;
  local_time?: string | null;
  timezone?: string | null;
  parent_session_id?: string | null;
}

interface Check {
  id: string;
  version: number;
  title: string;
  source: Source;
  url: string | null;
  revision: string;
  original_session_id: string;
  status: Status;
  reason: string | null;
  due_at: number | null;
  target_session_id: string | null;
  arrangement: Arrangement | null;
  excerpt: string;
}

interface Session {
  id: string;
  title: string | null;
  is_parent: boolean;
}

interface Inbox {
  checks: Check[];
  sessions: Session[];
  watches: { id: string; url: string; original_session_id: string; reason: string | null }[];
  defaults: Partial<Record<Source, Arrangement>>;
}

const sources: Record<Source, string> = { ci: "CI", github: "GitHub" };
const targets: Record<Target, string> = {
  original: "Original session",
  new_session: "New project session",
  child: "Child of an existing session",
};
const statuses: Record<Status, string> = {
  pending: "Pending",
  scheduled: "Scheduled",
  delivering: "Delivering",
  queued: "Input saved",
  delivered: "Delivered",
  held: "Needs attention",
  superseded: "Outdated",
  resolved: "Resolved",
  unconfirmed: "Delivery unconfirmed",
};
const reasons: Record<string, string> = {
  cold_original: "The original session is cold. Wake it once or choose a different destination.",
  source_unavailable: "The source session or its linked check is no longer available.",
  source_moved: "The source session moved to a different worktree.",
  checks_unavailable: "GitHub couldn’t confirm the current check result.",
  project_shared: "The project is shared. The check hasn’t been sent.",
  pr_closed: "Pull request closed",
  host_offline: "The host is offline.",
  head_mismatch: "The worktree no longer matches the check’s commit.",
  original_shared: "The original session is shared. Choose a private destination.",
  parent_forbidden: "The parent session is shared or inaccessible. Choose another parent.",
  admission_denied: "The check or its access changed. Refresh and review the arrangement.",
  delivery_unconfirmed: "Open the receiving session to check whether it got the input.",
};

function sessionTitle(id: string, sessions: Session[]) {
  return sessions.find((session) => session.id === id)?.title || "Session";
}

function describe(arrangement: Arrangement, sessions: Session[]) {
  const time =
    arrangement.mode === "daily"
      ? `Daily at ${arrangement.local_time} ${arrangement.timezone}`
      : "Now";
  const target = arrangement.parent_session_id
    ? `Child of ${sessionTitle(arrangement.parent_session_id, sessions)}`
    : targets[arrangement.target];
  return `${time} · ${target}`;
}

function SessionPicker({
  label,
  sessions,
  value,
  onChange,
}: {
  label: string;
  sessions: Session[];
  value: string;
  onChange: (id: string) => void;
}) {
  return (
    <div className="grid min-w-0 gap-1 text-sm">
      <span className="font-medium">{label}</span>
      <Combobox
        mode="select"
        aria-label={label}
        placeholder="Find a session"
        value={value}
        options={sessions.map((session) => ({
          key: session.id,
          label: session.title || "Untitled session",
        }))}
        onValueChange={onChange}
      />
    </div>
  );
}

const selectClass = "min-w-0 rounded-md border border-input bg-background px-2 py-1.5 text-sm";

function ArrangementForm({
  path,
  initial,
  sessions,
  source,
  onClose,
  onSubmit,
  busy,
}: {
  path: string;
  initial: Arrangement | null;
  sessions: Session[];
  source?: Source;
  onClose: () => void;
  onSubmit: (arrangement: Arrangement, saveDefault: boolean) => void;
  busy: boolean;
}) {
  const [mode, setMode] = useState(initial?.mode ?? "now");
  const [target, setTarget] = useState(initial?.target ?? "new_session");
  const [time, setTime] = useState(initial?.local_time ?? "09:00");
  const [timezone, setTimezone] = useState(initial?.timezone ?? localTimezone());
  const [parent, setParent] = useState(initial?.parent_session_id ?? "");
  const [saveDefault, setSaveDefault] = useState(false);
  const preview = useQuery({
    queryKey: ["project-check-schedule-preview", path, time, timezone],
    enabled: mode === "daily" && Boolean(time && timezone),
    retry: false,
    queryFn: async ({ signal }) => {
      const query = new URLSearchParams({ local_time: time, timezone });
      const response = await authenticatedFetch(`${path}/schedule-preview?${query}`, { signal });
      if (!response.ok) throw await apiErrorFromResponse(response);
      return (await response.json()) as { due_at: number };
    },
  });
  const nextRun =
    preview.data &&
    new Intl.DateTimeFormat(undefined, {
      dateStyle: "medium",
      timeStyle: "short",
      timeZone: timezone,
    }).format(preview.data.due_at * 1000);
  const parents = sessions.filter((session) => session.is_parent);
  const missing =
    (mode === "daily" && !nextRun) ||
    (target === "child" && !parents.some((session) => session.id === parent));
  function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || missing) return;
    onSubmit(
      {
        mode,
        target,
        local_time: mode === "daily" ? time : null,
        timezone: mode === "daily" ? timezone : null,
        parent_session_id: target === "child" ? parent : null,
      },
      saveDefault,
    );
  }
  return (
    <form onSubmit={submit} className="grid min-w-0 gap-3 rounded-md border bg-muted/30 p-3">
      <fieldset disabled={busy} className="grid min-w-0 gap-3">
        <div className="grid gap-2 sm:grid-cols-2">
          <label className="grid min-w-0 gap-1 text-sm font-medium">
            When
            <select
              className={selectClass}
              value={mode}
              onChange={(event) => setMode(event.target.value as Arrangement["mode"])}
            >
              <option value="now">Now</option>
              <option value="daily">Daily</option>
            </select>
          </label>
          <label className="grid min-w-0 gap-1 text-sm font-medium">
            Who handles it
            <select
              className={selectClass}
              value={target}
              onChange={(event) => setTarget(event.target.value as Target)}
            >
              {(Object.keys(targets) as Target[]).map((key) => (
                <option key={key} value={key}>
                  {targets[key]}
                </option>
              ))}
            </select>
          </label>
        </div>
        {target === "child" && (
          <SessionPicker
            label="Parent session"
            sessions={parents}
            value={parent}
            onChange={setParent}
          />
        )}
        {mode === "daily" && (
          <div className="grid min-w-0 gap-2 sm:grid-cols-2">
            <label className="grid min-w-0 gap-1 text-sm font-medium">
              Local time
              <Input
                type="time"
                value={time}
                onChange={(event) => setTime(event.target.value)}
                required
              />
            </label>
            <div className="grid min-w-0 gap-1 text-sm font-medium">
              <span>Time zone</span>
              <Combobox
                mode="select"
                aria-label="Time zone"
                value={timezone}
                onValueChange={setTimezone}
                options={commonTimezones(timezone).map((zone) => ({ key: zone, label: zone }))}
              />
            </div>
            <p role="status" className="text-sm text-muted-foreground sm:col-span-2">
              {nextRun
                ? `Next scheduled time ${nextRun} (${timezone})`
                : preview.isError
                  ? "Couldn’t preview the next scheduled time."
                  : "Checking the next scheduled time…"}
            </p>
          </div>
        )}
        {source && (
          <label className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={saveDefault}
              onChange={(event) => setSaveDefault(event.target.checked)}
            />
            Save as project default for {sources[source]}
          </label>
        )}
      </fieldset>
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button type="submit" size="sm" disabled={busy || missing}>
          Save arrangement
        </Button>
      </div>
    </form>
  );
}

function CheckRow({
  check,
  sessions,
  actions,
}: {
  check: Check;
  sessions: Session[];
  actions?: ReactNode;
}) {
  const due = check.due_at === null ? null : new Date(check.due_at * 1000).toLocaleString();
  return (
    <li
      className="grid min-w-0 gap-2 rounded-lg border p-3 text-sm"
      data-testid={`check-row-${check.id}`}
    >
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          {check.url ? (
            <a
              href={check.url}
              target="_blank"
              rel="noreferrer"
              className="break-words font-medium underline"
            >
              {check.title}
            </a>
          ) : (
            <strong className="break-words">{check.title}</strong>
          )}
          <p className="mt-0.5 text-xs text-muted-foreground">
            {sources[check.source]} ·{" "}
            <span title={check.revision}>{check.revision.slice(0, 12)}</span> ·{" "}
            {sessionTitle(check.original_session_id, sessions)}
          </p>
        </div>
        <Badge variant="outline" data-testid={`check-status-${check.id}`}>
          {statuses[check.status]}
        </Badge>
      </div>
      {check.arrangement && (
        <p className="break-words text-muted-foreground">
          {describe(check.arrangement, sessions)}
          {due && check.status === "scheduled" ? ` · ${due}` : ""}
        </p>
      )}
      {check.reason && (
        <p role="status" className="text-muted-foreground">
          {reasons[check.reason] ?? "This check needs attention."}
        </p>
      )}
      {check.target_session_id && (
        <Link className="underline" to={`/c/${encodeURIComponent(check.target_session_id)}`}>
          Open receiving session
        </Link>
      )}
      {check.excerpt && (
        <details className="min-w-0 text-muted-foreground">
          <summary className="cursor-pointer">Check output</summary>
          <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words text-xs">
            {check.excerpt}
          </pre>
        </details>
      )}
      {actions}
    </li>
  );
}

type Edit = { check: Check } | { source: Source };
interface Write {
  path: string;
  method: "PUT" | "POST" | "DELETE";
  body?: unknown;
  done?: () => void;
}

export function ProjectChecksDialog({
  projectId,
  onClose,
}: {
  projectId: string;
  onClose: () => void;
}) {
  const cache = useQueryClient();
  const queryKey = ["project-checks", projectId];
  const path = `/v1/projects/${encodeURIComponent(projectId)}/checks`;
  const checks = useQuery({
    queryKey,
    retry: false,
    refetchInterval: 15_000,
    queryFn: async () => {
      const response = await authenticatedFetch(path);
      if (!response.ok) throw await apiErrorFromResponse(response);
      return (await response.json()) as Inbox;
    },
  });
  const write = useMutation({
    mutationFn: async ({ path: suffix, method, body }: Write) => {
      const response = await authenticatedFetch(`${path}${suffix}`, {
        method,
        ...(body === undefined
          ? {}
          : {
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            }),
      });
      if (!response.ok) throw await apiErrorFromResponse(response);
    },
    onSuccess: async (_, action) => {
      action.done?.();
      await cache.invalidateQueries({ queryKey });
    },
  });
  const [edit, setEdit] = useState<Edit | null>(null);
  const [watchSession, setWatchSession] = useState("");
  const [watchUrl, setWatchUrl] = useState("");
  const inbox = checks.data;
  const submit = (action: Write) => {
    if (!write.isPending) write.mutate(action);
  };
  const resetEdit = () => setEdit(null);
  const error = write.error || checks.error;
  const busy = write.isPending;

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent
        className="flex max-h-[85dvh] min-w-0 flex-col sm:max-w-2xl"
        data-testid="project-checks-dialog"
      >
        <DialogHeader>
          <DialogTitle>Project checks</DialogTitle>
          <DialogDescription>
            Choose when failed checks are handed off and which session receives them.
          </DialogDescription>
        </DialogHeader>
        {error && (
          <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-destructive">
            <span>
              {error instanceof Error ? error.message : "Couldn’t update project checks."}
            </span>
            {checks.isError && (
              <Button variant="outline" size="sm" onClick={() => void checks.refetch()}>
                Retry
              </Button>
            )}
          </div>
        )}
        {checks.isPending && (
          <p role="status" className="text-sm text-muted-foreground">
            Loading checks…
          </p>
        )}
        {inbox && (
          <div className="grid min-h-0 min-w-0 gap-5 overflow-y-auto pr-1">
            <section aria-label="Check inbox" className="grid gap-2">
              {inbox.checks.length === 0 ? (
                <p className="text-sm text-muted-foreground">No checks to show.</p>
              ) : (
                <ul className="grid min-w-0 gap-2">
                  {inbox.checks.map((check) => {
                    const checkPath = `/${encodeURIComponent(check.id)}`;
                    const active = edit && "check" in edit && edit.check.id === check.id;
                    const editable = ["pending", "scheduled", "held", "delivering"].includes(
                      check.status,
                    );
                    return (
                      <CheckRow
                        key={check.id}
                        check={check}
                        sessions={inbox.sessions}
                        actions={
                          <>
                            {editable && (
                              <div className="flex flex-wrap gap-2">
                                <Button
                                  variant="outline"
                                  size="sm"
                                  disabled={busy}
                                  onClick={() => setEdit({ check })}
                                  data-testid={`edit-arrangement-${check.id}`}
                                >
                                  Set arrangement
                                </Button>
                                {check.arrangement && (
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    disabled={busy}
                                    onClick={() =>
                                      submit({
                                        path: `${checkPath}/arrangement`,
                                        method: "PUT",
                                        body: { version: check.version, arrangement: null },
                                        done: resetEdit,
                                      })
                                    }
                                  >
                                    Clear arrangement
                                  </Button>
                                )}
                                {check.status === "held" && check.reason === "cold_original" && (
                                  <Button
                                    size="sm"
                                    disabled={busy}
                                    onClick={() =>
                                      submit({
                                        path: `${checkPath}/wake`,
                                        method: "POST",
                                        body: { version: check.version },
                                        done: resetEdit,
                                      })
                                    }
                                  >
                                    Wake original once
                                  </Button>
                                )}
                              </div>
                            )}
                            {active && editable && (
                              <ArrangementForm
                                key={check.id}
                                path={path}
                                initial={edit.check.arrangement}
                                sessions={inbox.sessions}
                                source={check.source}
                                busy={busy}
                                onClose={resetEdit}
                                onSubmit={(arrangement, saveDefault) =>
                                  submit({
                                    path: `${checkPath}/arrangement`,
                                    method: "PUT",
                                    body: {
                                      version: edit.check.version,
                                      arrangement,
                                      save_default: saveDefault,
                                    },
                                    done: resetEdit,
                                  })
                                }
                              />
                            )}
                          </>
                        }
                      />
                    );
                  })}
                </ul>
              )}
            </section>
            <section aria-label="Project defaults" className="grid gap-2">
              <h3 className="text-sm font-semibold">Project defaults</h3>
              {(["ci", "github"] as const).map((source) => {
                const value = inbox.defaults[source];
                const endpoint = `/defaults/${source}`;
                return (
                  <div key={source} className="grid min-w-0 gap-2 rounded-md border p-3 text-sm">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p>
                        <strong>{sources[source]}</strong> ·{" "}
                        {value ? describe(value, inbox.sessions) : "Only record failures"}
                      </p>
                      <div className="flex flex-wrap gap-2">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={busy}
                          onClick={() => setEdit({ source })}
                        >
                          Edit {sources[source]} default
                        </Button>
                        {value && (
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={busy}
                            onClick={() =>
                              submit({
                                path: endpoint,
                                method: "PUT",
                                body: { arrangement: null },
                                done: resetEdit,
                              })
                            }
                          >
                            Clear {sources[source]} default
                          </Button>
                        )}
                      </div>
                    </div>
                    {edit && "source" in edit && edit.source === source && (
                      <ArrangementForm
                        key={source}
                        path={path}
                        initial={value ?? null}
                        sessions={inbox.sessions}
                        busy={busy}
                        onClose={resetEdit}
                        onSubmit={(arrangement) =>
                          submit({
                            path: endpoint,
                            method: "PUT",
                            body: { arrangement },
                            done: resetEdit,
                          })
                        }
                      />
                    )}
                  </div>
                );
              })}
            </section>
            <section aria-label="GitHub watches" className="grid gap-2">
              <h3 className="text-sm font-semibold">GitHub watches</h3>
              {inbox.watches.map((watch) => (
                <div
                  key={watch.id}
                  className="flex min-w-0 items-center justify-between gap-2 rounded-md border p-2 text-sm"
                >
                  <div className="min-w-0">
                    <a
                      className="break-all underline"
                      href={watch.url}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {watch.url}
                    </a>
                    <p className="text-xs text-muted-foreground">
                      {sessionTitle(watch.original_session_id, inbox.sessions)}
                      {watch.reason ? ` · ${reasons[watch.reason] ?? "Watch unavailable"}` : ""}
                    </p>
                  </div>
                  <Button
                    size="icon-sm"
                    variant="ghost"
                    aria-label={`Remove watch for ${watch.url}`}
                    disabled={busy}
                    onClick={() =>
                      submit({ path: `/watches/${encodeURIComponent(watch.id)}`, method: "DELETE" })
                    }
                  >
                    <Trash2Icon />
                  </Button>
                </div>
              ))}
              {inbox.sessions.length ? (
                <form
                  className="grid min-w-0 items-end gap-2 sm:grid-cols-[1fr_1fr_auto]"
                  onSubmit={(event) => {
                    event.preventDefault();
                    if (watchUrl.trim() && watchSession)
                      submit({
                        path: "/watches",
                        method: "POST",
                        body: { original_session_id: watchSession, url: watchUrl.trim() },
                        done: () => setWatchUrl(""),
                      });
                  }}
                >
                  <SessionPicker
                    label="Original session"
                    sessions={inbox.sessions}
                    value={watchSession}
                    onChange={setWatchSession}
                  />
                  <label className="grid min-w-0 gap-1 text-sm font-medium">
                    Linked pull request URL
                    <Input
                      type="url"
                      required
                      value={watchUrl}
                      onChange={(event) => setWatchUrl(event.target.value)}
                    />
                  </label>
                  <Button
                    size="sm"
                    type="submit"
                    variant="outline"
                    disabled={busy || !watchSession || !watchUrl.trim()}
                  >
                    Add watch
                  </Button>
                </form>
              ) : (
                <p className="text-sm text-muted-foreground">
                  Link a GitHub pull request to a project session to start a watch.
                </p>
              )}
            </section>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
