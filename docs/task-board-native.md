# Native tasks, attention, and the schedule hub

Omnigent's Task board combines read-only external reports (see [Task board sources](task-board-sources.md)) with native tasks, a cross-source attention overlay, a batched schedule hub, and scheduled digests.

- **Native tasks** live under the reserved `native` source (`native/<uid>`) and can be created, updated, commented on, closed, and reopened from the web UI, REST API, or agent tools.
- **Attention overlay** attaches priority stars, watches, expected-by deadlines, snoozes, pinned notes, and checklists to any task (native or external) or session (`session:<id>`) without writing back to external trackers.
- **Attention schedule hub** batches reminders, condition triggers, stall nudges, star notices, and digests into per-session windows under hourly and daily wake caps, or delivers low-urgency updates as ride-along context on the next user turn.

---

## Feature flags and deployment configuration

Three deployment flags control availability in `config.yaml` and are advertised to clients via `GET /v1/info`:

| `config.yaml` key | Default | `GET /v1/info` field | Gate scope |
|---|---|---|---|
| `task_board.enabled` | `true` | `task_board_enabled` | External reports, Task board read routes, and the Task board page. |
| `task_board.native_attention` | `true` | `task_board_native_attention_enabled` | Native task CRUD, attention overlay, checklists, personal/project attention settings, and UI attention blocks. Requires `task_board.enabled: true`. |
| `attention_hub.enabled` | `true` | `attention_hub_enabled` | Unified schedule, reminders, merge suggestions/confirmation, dispatcher wakes/ride-alongs, and digests. Requires `task_board_native_attention_enabled: true`. |

```yaml
task_board:
  enabled: true
  native_attention: true
attention_hub:
  enabled: true
```

When a flag is disabled, its routes are not mounted, its background dispatcher does not run, and the web UI hides the corresponding controls and issues zero requests for them.

---

## References and addressing

Attention records, checklist items, reminders, and tool calls address items using a shared reference grammar (`1..320` characters):

| Form | Example | Target |
|---|---|---|
| `native/<uid>` | `native/n-42` | A native Omnigent task. |
| `<source_id>/<uid>` | `example-eng/eng-123` | A task pushed by an external source (`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`). |
| `session:<id>` | `session:37b15a8ddf9a48e48297735f74530d25` | An owned Omnigent session (normalized to 32-hex UUID). |
| `<uid>` (bare) | `n-42` | Accepted by `sys_task` (resolved against `native` on write actions, or paired with `source` on `get`). |

External tasks (`<source_id>/<uid>` where `<source_id> != "native"`) are read-only for task body mutations (`sys_task` write actions reject them), while `sys_attention` and `sys_schedule` work identically on native tasks, external tasks, and sessions.

---

## Native task lifecycle and close gate

Native tasks use the same JSCalendar `Task` representation as external tasks (`@type: "Task"`, `omnigent.ai:source: "native"`), with optimistic concurrency via `sequence` (`expected_sequence` on `PATCH`).

- **Owner (`owner`)**: `"user"` or `"session:<id>"`. When a native task's owner is explicitly `"user"`, the UI treats it as user-owned rather than falling back to historical `omnigent.ai:workedBy` sessions.
- **Auto-watch**: User-initiated creates, owner dispatches, and comments automatically enable `watch` according to personal `auto_watch` preferences (`created`, `dispatched`, `replied`, all `true` by default).
- **Close gate (`close_gate`)**: Configured per project under **Project settings → Task follow-through** (`off`, `remind` [default], or `block`) and enforced on `POST /v1/me/tasks/native/close` / `sys_task(action="close")`:
  - `off`: allows closing with unticked checklist lines without a reason.
  - `remind`: requires a non-empty `reason` when unticked checklist lines remain (`409 checklist_incomplete` if omitted).
  - `block`: refuses closing until every checklist line is ticked (`409 checklist_incomplete`).
- **Done-unticked nudge (`done_unticked_nudge`)**: Enabled by default per project. When `attention_hub_enabled` is on and a task closes as `done` with unticked checklist lines, the hub enqueues one `done_unticked` wake to the task's owner session.

---

## Attention overlay and settings

### Attention fields per reference

| Field | Range / Values | Notes |
|---|---|---|
| `star` | `-1`, `0`, `1` | `1` boosts priority (sorted first in Routes lanes without changing lane urgency rank); `-1` demotes and suppresses stall/stuck/watched alerts. Agent `sys_attention(action="star")` requires a non-empty `reason`. |
| `watch` | `true` / `false` | Optional `watch_reason`: `created`, `dispatched`, `replied`, `manual`. Watched stalled/overdue open tasks roll into the top-band **Waiting** count and sidebar badge. |
| `expected_by` | UTC epoch seconds (`0 <= t < 253402300800`) or `null` | Falls back to `created + expected_default_hours` for age-chip tone (`normal`, `x1` >= 1× expected, `x2` >= 2× expected). |
| `snooze_until` | UTC epoch seconds or `null` | Suppresses watched/overdue/stalled surfaces and digests until expiry. Set `snooze_on_activity: true` to clear automatically on new activity. |
| `pinned_note` | String (`<= 2000` chars) or `null` | Displayed prominently in the task detail drawer with actor attribution. |
| `checklist` | Up to 50 lines per ref (`<= 300` chars/line) | Supports `add`, `tick` (optional `evidence <= 500` chars), `untick`, and `remove`. Closed tasks with unticked lines show a warning badge in History. |

### Personal settings (`Reminders and digests`)

Stored in user preferences under the `attention` namespace (`PATCH /v1/me/preferences/attention`) and edited in **Settings → Reminders and digests** or **Task board → Settings**:

| Setting | Default | Bounds | Purpose |
|---|---|---|---|
| `timezone` | `"UTC"` | Valid IANA timezone | Wall-clock basis for quiet hours and digest RRULEs. |
| `auto_watch` | `{created: true, dispatched: true, replied: true}` | Per-key booleans | Auto-watch rules on user task actions. Supports nested partial patches. |
| `window_minutes` | `30` | `1..60` | Batching slot size for non-decision wakes. |
| `wake_cap_hour` | `2` | `1..60` | Max wake batches per session per hour (counted per distinct `batch_id`, not per item). |
| `wake_cap_day` | `20` | `1..1440` | Max wake batches per session per day. |
| `quiet_hours` | `{enabled: false, start: "22:00", end: "08:00"}` | `HH:MM` (24-hour) | Defers non-decision wakes and user Inbox deliveries until quiet hours end. Supports nested partial patches. |
| `digests` | `[]` | Up to 20 digests | Scheduled digest definitions (see [Digests](#digests)). |

### Project settings (`Task follow-through`)

Stored under project `config.orchestration.attention` (`PATCH /v1/projects/{project_id}/attention` and `POST /v1/projects/{project_id}/attention/coordinator`) and edited in **Project settings → Task follow-through**:

| Setting | Default | Bounds | Purpose |
|---|---|---|---|
| `coordinator_session_id` | `null` | Owned live root session ID or `null` | Receives project star notices and star lists. Managed via `claim` / `release` (never via general settings patch). Cleared automatically if the coordinator session is archived; follows `omnigent.succeeded_by` chains on read. |
| `expected_default_hours` | `24` | `1..8760` | Fallback expected duration for tasks without an explicit `expected_by`. |
| `stall_after_minutes` | `120` | `0..525600` (`0` disables) | Idle threshold before enqueuing a stall nudge. |
| `max_nudges` | `2` | `0..100` | Maximum stall nudges per task. |
| `close_gate` | `"remind"` | `off` \| `remind` \| `block` | Checklist enforcement when closing native tasks. |
| `done_unticked_nudge` | `true` | Boolean | Enqueue one wake when a task closes `done` with unticked checklist items. |

---

## Attention schedule hub, reminders, and merge

### Reminder schedule forms (`when`)

Every reminder (`POST /v1/me/schedule/reminders` or `sys_schedule(action="add")`) targets `"user"` or `"session:<id>"`, carries `text` (`1..1000` chars), optional `ref`, and one of five `when` forms:

| Form | Shape | Rules |
|---|---|---|
| One-time | `{"at": <epoch_sec \| ISO-8601>}` | Fires once at the specified UTC timestamp. |
| Interval | `{"every_minutes": <int>}` | Repeats every `30..525600` minutes. |
| Calendar RRULE | `{"rrule": "<RFC 5545>", "timezone"?: "<IANA>"}` | Repeats per RRULE in `timezone` (default `"UTC"`); must have at least one upcoming occurrence. |
| Condition | `{"condition": <Condition>, "repeat"?: bool}` | Fires when the condition becomes true. |
| Condition + interval | `{"condition": <Condition>, "every_minutes": <int>, "repeat"?: bool}` | Re-checks / reminds on interval (`30..525600` min) while condition applies. |

Supported `<Condition>` objects:
- `{"kind": "item_closed", "ref": "<item_ref>"}`
- `{"kind": "checklist_complete", "ref": "<item_ref>"}`
- `{"kind": "item_progress", "ref": "<item_ref>", "state": "needs-action"|"in-process"|"completed"|"cancelled"|"failed"}`
- `{"kind": "session_archived", "session": "<session_id>"}`
- `{"kind": "session_idle", "session": "<session_id>", "minutes": <15..525600>}`

Pausing a reminder sets `active: false` via `PATCH /v1/me/schedule/reminders?id=<id>`; pass `include_inactive=true` on `GET /v1/me/schedule` to keep paused reminders visible for resuming. Partial `PATCH` updates preserve untouched `when` fields (such as stored RRULE timezones or `item_progress` conditions).

### Delivery, batching, caps, and ride-alongs

- **Window batching**: Non-decision deliveries snap `window_at` up to the next `window_minutes` boundary and merge into one wake message per target session. Multiple items in one batch count as **one** wake against `wake_cap_hour` and `wake_cap_day` (tracked via `batch_id`).
- **Idle gate & urgency**:
  - `normal` wakes wait while a session is busy or cold (`runner_online is False`) and retry with backoff (`60s`, `300s`, `900s`, `3600s`, max 5 attempts; non-decision pending deliveries expire after 24 hours).
  - `decision` wakes bypass window batching, quiet hours, and caps, and can launch a cold session.
- **Ride-along context (`mode="ride_along"`)**: Low-urgency updates (such as star notices and post-compaction star lists for root sessions) attach as `[System: attention context]` to the next eligible user message instead of waking an idle session.
  - On SDK, ACP, and Pi runners, the block is appended as a trailing `input_text` block on the runner payload (never stored in the chat bubble).
  - On native terminal harnesses, prefix injection with `pending_inputs` transcript restoration is enabled for verified harnesses (`claude-native`, `codex-native`); ride-alongs wait on other native harnesses.
  - Ride-alongs are skipped on peer messages, side chats, workflow runs/answers, slash/shell commands, and runtime notices.
- **Retention**: Terminal deliveries and inactive reminders are retained for 30 days; attention events are retained for 365 days (up to 500 events per ref).

### Unified schedule (`Next up`) and explicit timer merge

`GET /v1/me/schedule` merges attention reminders, attention deliveries, and continue-mode scheduled tasks (`reminder`, `timer`, `automation`) into one chronological `items` list. Runner-memory flows (`excluded_sources: ["flows"]`) are not listed.

- Creating a reminder within 15 minutes of an existing mergeable scheduled task returns `merge_suggestions` inline.
- Users and agents can also inspect candidates explicitly via `POST /v1/me/schedule/suggest` (`sys_schedule(action="suggest")`) and confirm conversion via `POST /v1/me/schedule/merge` (`sys_schedule(action="merge", ids=[...])`, 1–50 IDs).
- Merging is **never automatic**: agents must show `merge_suggestions` to the user before calling `merge`. Each confirmed merge atomically converts the scheduled task into an attention reminder and records a `kind="merge"` delivery entry visible in the Task board **Log** under **Reminders**.

---

## Digests

Personal digests (`digests` in personal attention settings, up to 20 per owner) run on the attention dispatcher using RFC 5545 RRULEs (`schedule: {rrule, timezone}`) and evaluate committed task-board snapshots across seven reasons:

`starred`, `watched`, `stalled`, `overdue`, `waiting_on_me`, `closed`, `stuck`

Key properties of each digest definition:
- `id` (`1..128` chars), `name` (`1..200` chars), `schedule` (`{rrule, timezone}`), `include` (`1..7` unique reasons).
- `scope`: optional `{projects: string[], sources: string[]}` (empty arrays mean all).
- `target`: `"user"` (delivers to the user's Inbox as a system-origin item, up to 12 KiB Markdown with `+N more` truncation, outside the per-session Inbox cap), `"coordinator:<project_id>"`, or `"session:<session_id>"` (delivers a <= 1000-char hub wake summary).
- `session_kind`: `"all"` (default), `"root"`, or `"child"`.
- `unseen_only` (default `true`): includes only reasons whose start timestamp is strictly newer than `last_run_at` (with per-source `partial_cutoffs` preserved if a snapshot source was mid-staging).
- `skip_empty` (default `true`), `max_items` (`1..200`, default `30`), `paused` (default `false`).
- **Read-only preview**: `POST /v1/me/digests/preview` (or `sys_digest(action="preview")`) renders a saved digest by `id` or an unsaved draft `digest` without advancing `last_run_at` or `next_run_at`.
- **Atomic single-ID edits**: `PATCH /v1/me/preferences/attention` accepts `attention_digest_upsert` or `attention_digest_delete` under the server preferences lock so concurrent edits to one digest never overwrite another.

---

## Web UI surfaces

All surfaces below appear only when `task_board_native_attention_enabled` (and `attention_hub_enabled` for schedule/digest controls) is `true`:

- **Sidebar badge & Task board top band**: The **Waiting** count folds in watched stalled/overdue open tasks, displays `+N watched stalled or overdue` and `Cleared since yesterday`, and shares the exact waiting count with the sidebar Task board badge via shared React Query caches (no duplicate WebSocket).
- **Filter bar & Routes**: Adds the **Watching** toggle, paginated **Load more attention items** button, row glyphs (star `+1`/`-1`, age chip, checklist `done/total`, reminder count), star-prioritized row sorting within lanes, quick-add bar (Enter to create), expandable native create form (validating <= 50 checklist lines, <= 300 chars/line, and epoch bounds before POST, with partial-commit retry), and per-project `+` buttons.
- **Task detail side panel**: Adds star/watch/pin/close/reopen controls, owner selector, expected-by and snooze controls, inline close-gate dialog, checklist editor with inline completion evidence, reminder CRUD (including paused reminders and inline merge suggestions), attention activity feed, and queue-mode feedback box to the owner session.
- **Sessions → `Next up`**: Displays upcoming reminders, pending/deferred deliveries, wake caps (`X/h · Y/d`), and **Check mergeable timers** → **Merge into window** confirmation.
- **Log → `Reminders` filter**: Displays scheduled delivery events (`reminder_pending`, `reminder_deferred`, `reminder_delivered`, `reminder_expired`, `reminder_failed`, `reminder_merged`) with pagination.
- **History**: Displays a warning badge on closed tasks with unticked checklist lines and preserves archive-only related tasks in the detail side panel.
- **Settings**: Personal **Reminders and digests** (including the **Add morning digest** preset and live read-only **Preview**) and **Project settings → Task follow-through**.

---

## REST API reference

All routes are scoped to the authenticated owner (`Authorization: Bearer <token>`, or unauthenticated in local single-user mode).

### Native tasks & attention (`task_board_native_attention_enabled`)

| Method & Route | Purpose | `tasks` API key scope |
|---|---|---|
| `POST /v1/me/tasks/native` | Create a native task (`title`, optional `description`, `progress`, `keywords`, `relatedTo`, `links`, `group`, `owner`). | Allowed |
| `PATCH /v1/me/tasks/native?uid=<uid>` | Update native task fields (optional `expected_sequence` CAS). | Allowed |
| `POST /v1/me/tasks/native/comment?uid=<uid>` | Append a comment (`{text}`) to a native task. | Allowed |
| `POST /v1/me/tasks/native/close?uid=<uid>` | Close a native task (`{disposition: "done"\|"cancelled"\|"duplicate", reason?}`); enforces project `close_gate`. | Allowed |
| `POST /v1/me/tasks/native/reopen?uid=<uid>` | Reopen a closed native task. | Allowed |
| `GET /v1/me/tasks/attention` | List attention records (`filter`, `project`, `cursor`, `limit=1..1000`). | Allowed |
| `GET /v1/me/tasks/attention/item?ref=<ref>` | Read one attention record, its events, and `effective_expected_by`. | Allowed |
| `PATCH /v1/me/tasks/attention/item?ref=<ref>` | Update `star`, `reason`, `watch`, `watch_reason`, `expected_by`, `snooze_until`, `snooze_on_activity`, `pinned_note`. | Allowed |
| `POST /v1/me/tasks/attention/checklist?ref=<ref>` | Add a checklist line (`{text}`). | Allowed |
| `PATCH /v1/me/tasks/attention/checklist?ref=<ref>&line=<id>` | Tick/untick a checklist line (`{done, evidence?}`). | Allowed |
| `DELETE /v1/me/tasks/attention/checklist?ref=<ref>&line=<id>` | Remove a checklist line. | Allowed |
| `GET /v1/me/attention/settings` | Read effective personal and project attention settings (`?project=<id>` or `?ref=<ref>`). | Login / agent only |
| `PATCH /v1/me/preferences/attention` | Update personal attention settings (`{value: {...}}`) or atomically upsert/delete one digest (`attention_digest_upsert` / `attention_digest_delete`). Agent callers must be root sessions. | Login / root agent only |
| `PATCH /v1/projects/{project_id}/attention` | Update project attention settings (`expected_default_hours`, `stall_after_minutes`, `max_nudges`, `close_gate`, `done_unticked_nudge`). | Login / root agent only |
| `POST /v1/projects/{project_id}/attention/coordinator` | Claim or release project coordinator (`{action: "claim"\|"release", session_id?}`). | Login / root agent only |

### Schedule hub & digests (`attention_hub_enabled`)

| Method & Route | Purpose | `tasks` API key scope |
|---|---|---|
| `GET /v1/me/schedule` | Unified schedule (`target`, `include_history`, `include_inactive`, `history_offset`). Returns `reminders`, `deliveries`, `items`, `window_minutes`, `excluded_sources`, and optional `has_more_history`. | Allowed |
| `POST /v1/me/schedule/reminders` | Create a reminder (`{target, text, when, ref?}`); returns `{reminder, merge_suggestions}`. | Login / agent only |
| `PATCH /v1/me/schedule/reminders?id=<id>` | Partially update `target`, `text`, `when`, `ref`, or `active`. | Login / agent only |
| `DELETE /v1/me/schedule/reminders?id=<id>` | Cancel/delete a reminder. | Login / agent only |
| `POST /v1/me/schedule/suggest` | Compute merge suggestions (`{target?}`) returning `merge_suggestions`, `other_mergeable`, `non_mergeable`. | Login / agent only |
| `POST /v1/me/schedule/merge` | Convert 1–50 user-confirmed scheduled task IDs (`{ids}`) into attention reminders; returns `{merged, skipped}`. | Login / agent only |
| `POST /v1/me/digests/preview` | Read-only digest preview (`?id=<digest_id>` or `{digest: {...}}`). | Login / agent only |

---

## Agent / MCP tool reference

All four tools are registered under the default-on `tool_groups.task_board` agent tool group.

| Tool | Read actions (`ToolKind.READ`) | Write actions (`ToolKind.OTHER`) | Root-session only actions | MCP catalog tier |
|---|---|---|---|---|
| `sys_task` | `get`, `list` | `create`, `update`, `comment`, `close`, `reopen` | None | Core |
| `sys_attention` | `list`, `settings_get`, `coordinator_get` | `star`, `watch`, `expect`, `snooze`, `pin`, `check`, `settings_update`, `coordinator_claim`, `coordinator_release` | `settings_update`, `coordinator_claim`, `coordinator_release` | Core |
| `sys_schedule` | `list`, `suggest` | `add`, `update`, `cancel`, `merge` | None | Optional |
| `sys_digest` | `list`, `preview` | `upsert`, `delete` (`internal-operational`: denied in `plan`, no approval card in `ask`/`accept-edits`/`auto`/`full`) | `upsert`, `delete` | Optional |

### `sys_task`

Create, inspect, list, update, comment on, close, or reopen task-board items. `get` and `list` read both native and external items; write actions target native tasks only.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `create` | `title` (`1..500`) | `description` (`<= 20000`), `progress` (`needs-action`\|`in-process`), `keywords` (`{label: true}`), `relatedTo`, `links`, `project` (`<= 64`) **or** `group` (`{id, name?}`), `owner` (`user`\|`session:<id>`) |
| `get` | `ref` (task ref, not `session:`) | `source` (used with bare UID) |
| `list` | — | `project`, `source`, `state` (`open`\|`closed`\|`all`), `label`, `owner`, `text`, `limit` (`1..500`) |
| `update` | `ref` + at least one field | `title`, `description`, `progress`, `keywords`, `relatedTo`, `links`, `project` **or** `group`, `owner` (nullable fields accept `null` to clear), `expected_sequence` (`>= 0`) |
| `comment` | `ref`, `text` (`1..2000`) | — |
| `close` | `ref`, `disposition` (`done`\|`cancelled`\|`duplicate`) | `reason` (`<= 2000`; required under `close_gate="remind"` when unticked checklist lines remain) |
| `reopen` | `ref` | — |

### `sys_attention`

Manage task/session attention metadata, checklists, settings, and project coordinator roles.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `star` | `ref`, `star` (`-1`\|`0`\|`1`), `reason` (`1..500`) | — |
| `watch` | `ref`, `watch` (`bool`) | `watch_reason` (`created`\|`dispatched`\|`replied`\|`manual`) |
| `expect` | `ref`, `expected_by` (UTC epoch seconds or `null`) | — |
| `snooze` | `ref` + (`snooze_until` or `snooze_on_activity`) | `snooze_until` (UTC epoch seconds or `null`), `snooze_on_activity` (`bool`) |
| `pin` | `ref`, `pinned_note` (`<= 2000` or `null`) | — |
| `check` | `ref`, `op` (`add`\|`tick`\|`untick`\|`remove`) | `op="add"`: `text` (`1..300`); `op="tick"`: `line` (`1..128`), optional `evidence` (`<= 500` or `null`); `op="untick"\|"remove"`: `line` |
| `list` | — | Either `ref` alone, **or** any combination of `filter` (`starred`\|`watched`\|`stalled`\|`overdue`\|`waiting_on_me`\|`closed_unticked`\|`stuck`), `project`, `cursor`, `limit` (`1..1000`) |
| `settings_get` | — | `project`, `ref` |
| `settings_update` *(root-only)* | `scope` (`personal`\|`project`), `settings` (non-empty object), `reason` (`1..500`) | `project` (required when `scope="project"`, forbidden for `personal`; cannot set `coordinator_session_id`) |
| `coordinator_get` | `project` | — |
| `coordinator_claim` *(root-only)* | `project` | — (claims for the calling root session) |
| `coordinator_release` *(root-only)* | `project` | — |

### `sys_schedule`

List, create, update, cancel, suggest, or merge attention schedule reminders.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `list` | — | `target` (`user`\|`session:<id>`) |
| `add` | `text` (`1..1000`), `when` (one of the 5 `when` objects) | `target` (defaults to calling session), `ref` |
| `update` | `id` (`1..64`) + at least one field | `target`, `text`, `when`, `ref`, `active` (`bool`) |
| `cancel` | `id` | — |
| `suggest` | — | `target` |
| `merge` | `ids` (1–50 user-confirmed scheduled task IDs) | — |

### `sys_digest`

List, upsert, delete, or preview scheduled attention digests stored in personal attention settings.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `list` | — | — |
| `upsert` *(root-only)* | `digest` (complete `DigestSettings` object: `id`, `name`, `schedule`, `include`, `target`, optional `scope`, `session_kind`, `unseen_only`, `skip_empty`, `max_items`, `paused`) | — |
| `delete` *(root-only)* | `id` (`1..128`) | — |
| `preview` | `id` or `digest` (or both) | — (strictly read-only) |
