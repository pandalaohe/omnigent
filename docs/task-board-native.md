# Native tasks, attention, and the schedule hub

Omnigent's Task board combines read-only external reports (see [Task board sources](task-board-sources.md)) with native tasks, a cross-source attention overlay, a batched schedule hub, and scheduled digests.

- **Native tasks** live under the reserved `native` source (`native/<uid>`) and can be created, updated, commented on, closed, and reopened via REST or agent tools (with quick-add, expanded create, owner assignment, close, and reopen in the web UI; native comments are exposed through REST and `sys_task`).
- **Attention overlay** attaches priority stars, watches, expected-by deadlines, snoozes, pinned notes, and checklists to tasks (native or external) and sessions (`session:<id>`) without writing back to external trackers.
- **Attention schedule hub** batches reminders, condition triggers, stall nudges, star notices, and digests into per-session windows under hourly and daily wake caps, or delivers low-urgency updates as ride-along context on the next eligible user turn.

---

## Feature flags and deployment configuration

Three deployment flags control availability in `config.yaml` and are advertised to clients via `GET /v1/info`:

| `config.yaml` key | Default | `GET /v1/info` field | Gate scope |
|---|---|---|---|
| `task_board.enabled` | `true` | `task_board_enabled` | External reports, Task board read routes, and the Task board page. |
| `task_board.native_attention` | `true` | `task_board_native_attention_enabled` | Native task CRUD, attention overlay, checklists, personal/project attention settings, and UI attention blocks. Requires `task_board.enabled: true`. |
| `attention_hub.enabled` (or `attention_hub: false`) | `true` | `attention_hub_enabled` | Unified schedule, reminders, merge suggestions/confirmation, dispatcher wakes/ride-alongs, and digest preview/execution. Requires `task_board_native_attention_enabled: true`. |

```yaml
task_board:
  enabled: true
  native_attention: true
attention_hub:
  enabled: true # or `attention_hub: false` shorthand
```

When a flag is disabled, its dedicated routes are not mounted, its background dispatcher does not run, and the web UI hides the corresponding controls and issues zero requests for them. One route exception applies to user preferences: the generic `PATCH /v1/me/preferences/{namespace}` endpoint remains mounted, returning `404` for the `attention` namespace when `task_board.native_attention` is disabled, while still allowing digest definitions in `attention` preferences to be edited when only `attention_hub` is disabled (no digest dispatcher or preview route runs while the hub is off).

---

## References and addressing

Attention records, checklist items, reminders, and tool calls share a reference grammar (`1..320` characters total; UIDs up to `255` characters), with operation-specific resolution rules:

| Form | Example | Resolution & constraints |
|---|---|---|
| `native/<uid>` | `native/n-42` | Qualified native task ref (`uid` `1..255` chars). Required for native task mutations (`sys_task` also accepts bare UIDs and resolves them to `native`). |
| `<source_id>/<uid>` | `example-eng/eng-123` | Qualified external task ref (`source_id` matches `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`, `uid` `1..255` chars). Read-only for `sys_task` writes; supported by `sys_attention` and reminder conditions (`item_closed`, `item_progress`, `checklist_complete`). |
| `session:<id>` | `session:37b15a8ddf9a48e48297735f74530d25` | Session reference; parser normalizes valid UUIDs to 32-hex. Reminder delivery targets (`target="session:<id>"`) separately verify that the session exists and is owned by the caller (and live on create). |
| `<uid>` (bare) | `n-42` | `sys_task` write actions target `native/<uid>`. `sys_task(action="get")` and `sys_attention` resolve an unambiguous bare UID across stored tasks (or use `source` on `sys_task get`); ambiguous bare UIDs require a qualified `<source_id>/<uid>` ref. |

External tasks (`<source_id> != "native"`) are read-only for task body writes (`sys_task` rejects mutations on external refs). Condition evaluators for `item_closed` and `item_progress` evaluate qualified `<source_id>/<uid>` task refs.

---

## Native task lifecycle and close gate

Native tasks use the same JSCalendar `Task` representation as external tasks (`@type: "Task"`, `omnigent.ai:source: "native"`), with optimistic concurrency via `sequence` (`expected_sequence` on `PATCH`).

- **Owner (`owner`)**: `"user"` or `"session:<id>"` (must reference a live owned session when set). When a native task's owner is explicitly `"user"`, the UI treats it as user-owned rather than falling back to historical `omnigent.ai:workedBy` sessions.
- **Auto-watch**: User-initiated creates, owner dispatches, and comments automatically enable `watch` according to personal `auto_watch` preferences (`created`, `dispatched`, `replied`, all `true` by default).
- **Close gate (`close_gate`)**: Configured per project under **Project settings → Task follow-through** (`off`, `remind` [default], or `block`) and enforced on `POST /v1/me/tasks/native/close` / `sys_task(action="close")`:
  - `off`: allows closing with unticked checklist lines without a reason.
  - `remind`: requires a non-empty `reason` when unticked checklist lines remain (`409 checklist_incomplete` if omitted).
  - `block`: refuses closing until every checklist line is ticked (`409 checklist_incomplete`).
- **Done-unticked nudge (`done_unticked_nudge`)**: Enabled by default per project. When `attention_hub_enabled` is on and a task (native or external report) completes with unticked checklist lines, the producer enqueues at most one `done_unticked` wake per completed item — skipping demoted items (`star == -1`) and items with a recorded close-reason event. It requires a live recipient session and falls back from the current owner to a previous live worker session if needed.

---

## Attention overlay and settings

### Attention fields per reference

| Field | Range / Values | Notes |
|---|---|---|
| `star` | `-1`, `0`, `1` | `1` boosts priority (sorted first inside Routes lanes without distorting lane urgency rank); `-1` demotes and suppresses stall/stuck/watched alerts and done-unticked nudges. Agent `sys_attention(action="star")` requires a non-empty `reason`. |
| `watch` | `true` / `false` | Optional `watch_reason`: `created`, `dispatched`, `replied`, `manual` (on REST attention PATCH, `watch_reason` takes effect when sent with `watch`). Watched stalled/overdue open tasks roll into the top-band **Waiting** count and sidebar badge. |
| `expected_by` | UTC epoch seconds (`0 <= t < 253402300800`) or `null` | For native tasks without an explicit `expected_by`, effective deadline falls back to `created + expected_default_hours`. External tasks can derive it from JSCalendar `due` and `timeZone`. Drives age-chip tone (`normal`, `x1` >= 1× expected, `x2` >= 2× expected). |
| `snooze_until` | UTC epoch seconds (`0 <= t < 253402300800`) or `null` | Stored `snooze_until` suppresses the board's Waiting rollup and stall nudges while active. With `snooze_on_activity: true`, new activity can lift snooze suppression during digest evaluation; snoozed items can still match a digest's `starred` or `watched` reason. |
| `pinned_note` | String (`<= 2000` chars) or `null` | Displayed in the task detail drawer with actor attribution. |
| `checklist` | Up to 50 lines per ref (`<= 300` chars/line) | Supports `add`, `tick` (optional `evidence <= 500` chars), `untick`, and `remove`. Closed tasks with unticked lines show a warning badge in History. |

### Personal settings (`Reminders and digests`)

Stored in user preferences under the `attention` namespace (`PATCH /v1/me/preferences/attention`) and edited in **Settings → Task board → Reminders and digests** or **Task board → Settings**:

| Setting | Default | Bounds | Purpose |
|---|---|---|---|
| `timezone` | `"UTC"` | Valid IANA timezone | Wall-clock basis for quiet hours (each digest carries its own `schedule.timezone`, defaulting to `"UTC"`). |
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
| `coordinator_session_id` | `null` | Owned live root session ID or `null` | Receives project star notices and star lists. Settings reads return the stored ID; successor chains (`omnigent.succeeded_by`) are followed when routing notifications, and archiving clears the marker when its successor chain ends archived. Managed via `claim` / `release` (never via general settings patch): a user claim requires `session_id` for a live owned root session in that project, while an agent can release only its own coordinator marker. |
| `expected_default_hours` | `24` | `1..8760` | Fallback expected duration for native tasks without an explicit `expected_by`. |
| `stall_after_minutes` | `120` | `0..525600` (`0` disables) | Idle threshold before enqueuing a stall nudge. |
| `max_nudges` | `2` | `0..100` | Maximum stall nudges per task. |
| `close_gate` | `"remind"` | `off` \| `remind` \| `block` | Checklist enforcement when closing native tasks. |
| `done_unticked_nudge` | `true` | Boolean | Enable the conditional done-unticked wake when a completed item still has unticked checklist lines. |

---

## Attention schedule hub, reminders, and merge

### Reminder schedule forms (`when`)

Each owner may hold up to **200 active reminders**. A reminder (`POST /v1/me/schedule/reminders` or `sys_schedule(action="add")`) targets `"user"` or `"session:<id>"` (owned live session on create), carries `text` (`1..1000` chars), optional `ref` (`<= 320` chars), and one of five `when` forms:

| Form | Shape | Rules |
|---|---|---|
| One-time | `{"at": <epoch_sec \| ISO-8601>}` | UTC epoch seconds (`0 <= t < 253402300800`) or timezone-aware ISO-8601 timestamp; fires once. |
| Interval | `{"every_minutes": <int>}` | Repeats every `30..525600` minutes. |
| Calendar RRULE | `{"rrule": "<RFC 5545>", "timezone"?: "<IANA>"}` | `rrule` `1..1000` chars; `timezone` defaults to `"UTC"`; must have at least one upcoming occurrence. |
| Condition | `{"condition": <Condition>, "repeat"?: bool}` | Fires when the condition becomes true (`repeat` defaults to `false`). |
| Condition + interval | `{"condition": <Condition>, "every_minutes": <int>, "repeat"?: bool}` | Re-evaluates on interval (`30..525600` min; `repeat` defaults to `false`). |

Supported `<Condition>` objects:
- `{"kind": "item_closed", "ref": "<source_id>/<uid>"}`
- `{"kind": "checklist_complete", "ref": "<ref>"}`
- `{"kind": "item_progress", "ref": "<source_id>/<uid>", "state": "needs-action"|"in-process"|"completed"|"cancelled"|"failed"}`
- `{"kind": "session_archived", "session": "<session_id>"}`
- `{"kind": "session_idle", "session": "<session_id>", "minutes": <15..525600>}`

On `PATCH /v1/me/schedule/reminders?id=<id>`, omitting `when` preserves the stored schedule unchanged, while supplying `when` replaces the whole `when` object (so an RRULE update that omits `timezone` resets it to `"UTC"`). `DELETE /v1/me/schedule/reminders?id=<id>` deactivates the reminder (`active: false`) and returns the deactivated reminder object; pass `include_inactive=true` on `GET /v1/me/schedule` to include paused/inactive reminders.

### Delivery, batching, caps, and ride-alongs

- **Window batching**: Non-decision wake deliveries snap `window_at` up to the next `window_minutes` boundary and merge into one wake message per target session. Multiple items delivered together count as **one** wake against `wake_cap_hour` and `wake_cap_day` (tracked via `batch_id`).
- **Deferral, retries, and urgency**:
  - Busy sessions defer both `normal` and `decision` wakes until idle.
  - Cold/offline (`runner_online is False`) sessions defer `normal` wakes without consuming a retry attempt; `decision` wakes bypass window batching, quiet hours, and caps, and can launch a cold session.
  - Failed dispatches retry with backoff (`60s`, `300s`, `900s`, `3600s`, max 5 attempts).
  - Non-decision pending deliveries expire after 24 hours (measured from `due_at` for normal wakes and from `created_at` for ride-alongs).
- **Star notices vs ride-along context (`mode="ride_along"`)**:
  - Star-change notices are enqueued as `normal` wakes.
  - Root-session star lists (enqueued on session creation, compaction, and token-drop observation) use `mode="ride_along"` (bypassing window rounding) and attach as `[System: attention context]` to the next eligible user message instead of waking an idle session.
  - On SDK, ACP, and Pi runners, the block is appended as a trailing `input_text` block on the runner payload (never stored in the chat bubble).
  - On native terminal harnesses, prefix injection with `pending_inputs` transcript restoration is enabled for verified harnesses (`claude-native`, `codex-native`); ride-alongs wait on other native harnesses.
  - Ride-along eligibility skips peer messages, side chats, multi-member sessions, meta messages, messages without text, workflow runs/answers, slash/shell commands, and runtime notices.
- **Retention**: Terminal deliveries and inactive reminders are retained for 30 days; user-facing attention events are retained for 365 days (up to 500 events per ref).

### Unified schedule (`Next up`) and explicit timer merge

`GET /v1/me/schedule` merges attention reminders, attention deliveries, active continue-mode scheduled tasks (`reminder`, `timer`, `automation`), and (when filtered to a session `target`) child check-in follow-ups into one chronological `items` list. Runner-memory flows (`excluded_sources: ["flows"]`) are not listed.

- Creating a reminder compares same-target timers and reminders within 15 minutes against both the reminder's `due_at` and its rounded `window_at`, returning inline `merge_suggestions`.
- Callers can inspect candidates explicitly via `POST /v1/me/schedule/suggest` (`sys_schedule(action="suggest")`) and confirm conversion via `POST /v1/me/schedule/merge` (`sys_schedule(action="merge", ids=[...])`, 1–50 IDs).
- Merging is **never automatic**: agents must show `merge_suggestions` to the user before calling `merge`. Confirmed IDs can still be returned in `skipped` (for example repeating timers shorter than 30 minutes or with fractional-minute intervals). Each merged item atomically converts the scheduled task into an attention reminder and records a `kind="merge"` delivery entry visible in the Task board **Log** under **Reminders**.

---

## Digests

Personal digests (`digests` in personal attention settings, up to 20 per owner) run on the attention dispatcher using RFC 5545 RRULEs and evaluate committed task-board snapshots across seven reasons:

`starred`, `watched`, `stalled`, `overdue`, `waiting_on_me`, `closed`, `stuck`

Key properties of each digest definition:
- `id` (`1..128` chars), `name` (`1..200` chars).
- `schedule`: `{rrule: string (1..1000 chars), timezone?: IANA (default "UTC")}`.
- `include`: `1..7` unique reasons.
- `scope`: optional `{projects: string[], sources: string[]}` (up to 100 project IDs of `1..128` chars each, and up to 64 source IDs of `1..64` chars each; empty arrays mean all).
- `target`: `"user"` (delivers to the user's Inbox as a system-origin item, up to 12 KiB Markdown with `+N more` truncation, outside the per-session Inbox cap), `"coordinator:<project_uuid>"`, or `"session:<session_uuid>"` (valid UUIDs required; delivers a <= 1000-char hub wake summary).
- `session_kind`: `"all"` (default), `"root"`, or `"child"`.
- `unseen_only` (default `true`): when a prior cutoff (`last_run_at` / per-source `partial_cutoffs`) exists, includes only reasons whose start timestamp is strictly newer than the cutoff; preserves per-source `partial_cutoffs` if a snapshot source was mid-staging.
- `skip_empty` (default `true`), `max_items` (`1..200`, default `30`), `paused` (default `false`).
- **Read-only preview**: `POST /v1/me/digests/preview` (or `sys_digest(action="preview")`) accepts a saved digest query `id`, a draft `digest` body, or both, and renders without advancing `last_run_at` or `next_run_at`.
- **Atomic single-ID edits**: `PATCH /v1/me/preferences/attention` accepts `value: {}` (or another personal attention object without `digests`) alongside **exactly one** of `attention_digest_upsert` or `attention_digest_delete`, executed atomically under the server preferences lock.

---

## Web UI surfaces

All surfaces below appear only when `task_board_native_attention_enabled` (and `attention_hub_enabled` for schedule/digest controls) is `true`:

- **Sidebar badge & Task board top band**: The **Waiting** count folds in watched stalled/overdue open tasks and displays `+N watched stalled or overdue` and `Cleared since yesterday`. The sidebar Task board badge and the top band compute their waiting counts independently using the same shared helper and shared React Query cache inputs (no duplicate WebSocket).
- **Filter bar & Routes**: Adds the **Watching** toggle, paginated **Load more attention items** button, row glyphs (star `+1`/`-1`, age chip, checklist `done/total`, reminder count), star-prioritized row sorting within lanes, quick-add bar (Enter to create), expandable native create form (validating <= 50 checklist lines, <= 300 chars/line, and epoch bounds before POST, with partial-commit retry), and per-project `+` buttons.
- **Task detail side panel**: Adds star/watch/pin/close/reopen controls, owner selector (task-edit control on native tasks), expected-by and snooze controls, inline close-gate dialog, checklist editor with inline completion evidence, reminder CRUD (including paused reminders and inline merge suggestions), attention activity feed, and a feedback box that queues a message directly to the owner session (native task comments use REST/`sys_task`).
- **Sessions → `Next up`**: Displays upcoming reminders, pending/deferred deliveries, wake caps (`X/h · Y/d`), and **Check mergeable timers** → **Merge into window** confirmation.
- **Log → `Reminders` filter**: Displays scheduled delivery events (`reminder_pending`, `reminder_deferred`, `reminder_delivered`, `reminder_expired`, `reminder_failed`, `reminder_merged`), paginating the first fetched 200-delivery schedule-history page locally.
- **History**: Displays a warning badge on closed tasks with unticked checklist lines and preserves archive-only related tasks in the detail side panel.
- **Settings**: Personal **Settings → Task board → Reminders and digests** (also shown under **Task board → Settings**, including the **Add morning digest** preset and live read-only **Preview**) and **Project settings → Task follow-through**.

---

## REST API reference

All routes are scoped to the authenticated owner (`Authorization: Bearer <token>`, or unauthenticated in local single-user mode).

### Native tasks & attention (`task_board_native_attention_enabled`)

| Method & Route | Purpose | `tasks` API key scope |
|---|---|---|
| `POST /v1/me/tasks/native` | Create a native task (`title`, optional `description`, `progress`, `keywords`, `relatedTo`, `links`, `group` with non-blank `id <= 64`, `owner` `"user"` or live owned `"session:<id>"`). | Allowed |
| `PATCH /v1/me/tasks/native?uid=<uid>` | Update native task fields (optional `expected_sequence` CAS). | Allowed |
| `POST /v1/me/tasks/native/comment?uid=<uid>` | Append a comment (`{text}`) to a native task. | Allowed |
| `POST /v1/me/tasks/native/close?uid=<uid>` | Close a native task (`{disposition: "done"\|"cancelled"\|"duplicate", reason?}`); enforces project `close_gate`. | Allowed |
| `POST /v1/me/tasks/native/reopen?uid=<uid>` | Reopen a closed native task. | Allowed |
| `GET /v1/me/tasks/attention` | List attention records (`filter`, `project`, `cursor`, `limit=1..1000`). | Allowed |
| `GET /v1/me/tasks/attention/item?ref=<ref>` | Read one attention record, its events, and `effective_expected_by`. | Allowed |
| `PATCH /v1/me/tasks/attention/item?ref=<ref>` | Update `star` (with optional `reason` accompanying a star change), `watch` (with optional `watch_reason` taking effect alongside `watch`), `expected_by`, `snooze_until`, `snooze_on_activity`, `pinned_note`. | Allowed |
| `POST /v1/me/tasks/attention/checklist?ref=<ref>` | Add a checklist line (`{text}`). | Allowed |
| `PATCH /v1/me/tasks/attention/checklist?ref=<ref>&line=<id>` | Tick/untick a checklist line (`{done, evidence?}`). | Allowed |
| `DELETE /v1/me/tasks/attention/checklist?ref=<ref>&line=<id>` | Remove a checklist line. | Allowed |
| `GET /v1/me/attention/settings` | Read effective personal and project attention settings (`project` selects project settings; `ref` adds the item's attention record; both may be passed). | Login / agent only |
| `PATCH /v1/me/preferences/attention` | Update personal attention settings (`{value: {...}}`) or atomically upsert/delete one digest (`value: {}` without `digests` + exactly one of `attention_digest_upsert` or `attention_digest_delete`). | Login / root agent only |
| `PATCH /v1/projects/{project_id}/attention` | Update project attention settings (`expected_default_hours`, `stall_after_minutes`, `max_nudges`, `close_gate`, `done_unticked_nudge`). | Login / root agent only |
| `POST /v1/projects/{project_id}/attention/coordinator` | Claim or release project coordinator (`{action: "claim"\|"release", session_id?}`). User claim requires `session_id` for a live owned root session in that project; an agent can release only its own marker. | Login / root agent only |

### Schedule hub & digests (`attention_hub_enabled`)

| Method & Route | Purpose | `tasks` API key scope |
|---|---|---|
| `GET /v1/me/schedule` | Unified schedule (`target`, `include_history`, `include_inactive`, `history_offset=0..10000` over 200-delivery history pages). Returns `target`, `reminders`, `deliveries`, `items`, `window_minutes`, `excluded_sources`, `notes`, and optional `has_more_history`. | Allowed |
| `POST /v1/me/schedule/reminders` | Create a reminder (`{target, text, when, ref?}`); returns `{reminder, merge_suggestions}`. | Login / agent only |
| `PATCH /v1/me/schedule/reminders?id=<id>` | Partially update `target`, `text`, `when` (replaces whole `when` when supplied; preserves it when omitted), `ref`, or `active`. | Login / agent only |
| `DELETE /v1/me/schedule/reminders?id=<id>` | Deactivate (`active: false`) and return a reminder. | Login / agent only |
| `POST /v1/me/schedule/suggest` | Compute merge suggestions (`{target?}`) returning `target`, `merge_suggestions`, `other_mergeable`, `non_mergeable`, `excluded_sources`, and `notes`. | Login / agent only |
| `POST /v1/me/schedule/merge` | Convert 1–50 user-confirmed scheduled task IDs (`{ids}`) into attention reminders; returns `{merged, skipped}`. | Login / root agent only |
| `POST /v1/me/digests/preview` | Read-only digest preview (query `?id=<digest_id>`, body `{digest: {...}}`, or both). | Login / agent only |

---

## Agent / MCP tool reference

All four tools are registered under the default-on `tool_groups.task_board` agent tool group.

- **Permission modes**: `ToolKind.READ` actions are allowed across permission modes. Ordinary `ToolKind.OTHER` write actions are denied in `plan` and request user approval in `ask` and `accept-edits`. The exception is `sys_digest` `upsert`/`delete`, which carry `detail="internal-operational"` (denied in `plan`, no approval card in `ask`/`accept-edits`/`auto`/`full`).
- **MCP catalog tiers**: `sys_task` and `sys_attention` sit in the **Default** (non-core) catalog tier; `sys_schedule` and `sys_digest` sit in the **Optional** tier (evicted first under tight catalog budgets).

| Tool | Read actions (`ToolKind.READ`) | Write actions (`ToolKind.OTHER`) | Root-session only actions (for agents) | MCP catalog tier |
|---|---|---|---|---|
| `sys_task` | `get`, `list` | `create`, `update`, `comment`, `close`, `reopen` | None | Default |
| `sys_attention` | `list`, `settings_get`, `coordinator_get` | `star`, `watch`, `expect`, `snooze`, `pin`, `check`, `settings_update`, `coordinator_claim`, `coordinator_release` | `settings_update`, `coordinator_claim`, `coordinator_release` | Default |
| `sys_schedule` | `list`, `suggest` | `add`, `update`, `cancel`, `merge` | `merge` | Optional |
| `sys_digest` | `list`, `preview` | `upsert`, `delete` (`internal-operational`) | `upsert`, `delete` | Optional |

### `sys_task`

Create, inspect, list, update, comment on, close, or reopen task-board items. `get` and `list` read both native and external items; write actions target native tasks only.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `create` | `title` (`1..500`) | `description` (`<= 20000`), `progress` (`needs-action`\|`in-process`), `keywords` (`{label: true}`), `relatedTo`, `links`, `project` (`1..64`) **or** `group` (`{id: 1..64, name?}`), `owner` (`user`\|live owned `session:<id>`) |
| `get` | `ref` (task ref, not `session:`) | `source` (optional disambiguator with bare UID; unambiguous bare UIDs resolve without `source`) |
| `list` | — | `project` (`1..64`), `source`, `state` (`open`\|`closed`\|`all`), `label` (`1..128`), `owner` (`1..136`), `text` (`1..200`), `limit` (`1..500`) |
| `update` | `ref` + at least one field | `title`, `description`, `progress`, `keywords`, `relatedTo`, `links`, `project` (`1..64`) **or** `group` (`{id: 1..64, name?}`), `owner` (`user`\|live owned `session:<id>`) (nullable fields accept `null` to clear), `expected_sequence` (`>= 0`) |
| `comment` | `ref`, `text` (`1..2000`) | — |
| `close` | `ref`, `disposition` (`done`\|`cancelled`\|`duplicate`) | `reason` (`<= 2000`; required under `close_gate="remind"` when unticked checklist lines remain) |
| `reopen` | `ref` | — |

### `sys_attention`

Manage task/session attention metadata, checklists, settings, and project coordinator roles.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `star` | `ref`, `star` (`-1`\|`0`\|`1`), `reason` (`1..500`) | — |
| `watch` | `ref`, `watch` (`bool`) | `watch_reason` (`created`\|`dispatched`\|`replied`\|`manual`) |
| `expect` | `ref`, `expected_by` (UTC epoch seconds `0 <= t < 253402300800` or `null`) | — |
| `snooze` | `ref` + (`snooze_until` or `snooze_on_activity`) | `snooze_until` (UTC epoch seconds `0 <= t < 253402300800` or `null`), `snooze_on_activity` (`bool`) |
| `pin` | `ref`, `pinned_note` (`<= 2000` or `null`) | — |
| `check` | `ref`, `op` (`add`\|`tick`\|`untick`\|`remove`); plus `text` (`1..300`) when `op="add"`, or `line` (`1..128`) when `op="tick"\|"untick"\|"remove"` | `evidence` (`<= 500` or `null`, only when `op="tick"`) |
| `list` | — | Either `ref` alone, **or** any combination of `filter` (`starred`\|`watched`\|`stalled`\|`overdue`\|`waiting_on_me`\|`closed_unticked`\|`stuck`), `project` (`1..64`), `cursor` (`1..320`), `limit` (`1..1000`) |
| `settings_get` | — | `project` (`1..64`), `ref` (`1..320`) |
| `settings_update` *(root-only)* | `scope` (`personal`\|`project`), `settings` (non-empty object), `reason` (`1..500`); plus `project` (`1..64`) when `scope="project"` | — (`project` is forbidden for `personal`; `coordinator_session_id` cannot be set here) |
| `coordinator_get` | `project` (`1..64`) | — |
| `coordinator_claim` *(root-only)* | `project` (`1..64`) | — (claims for the calling root session) |
| `coordinator_release` *(root-only)* | `project` (`1..64`) | — (releases only if held by the calling root session) |

### `sys_schedule`

List, create, update, cancel, suggest, or merge attention schedule reminders.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `list` | — | `target` (`user`\|`session:<id>`, `<= 160` chars) |
| `add` | `text` (`1..1000`), `when` (one of the 5 `when` objects) | `target` (`<= 160`, defaults to calling session), `ref` (`<= 320`) |
| `update` | `id` (`1..64`) + at least one field | `target` (`<= 160`), `text` (`1..1000`), `when`, `ref` (`<= 320` or `null`), `active` (`bool`) |
| `cancel` | `id` (`1..64`) | — |
| `suggest` | — | `target` (`<= 160`) |
| `merge` *(root-only for agents)* | `ids` (1–50 user-confirmed scheduled task IDs, each `1..64` chars) | — |

### `sys_digest`

List, upsert, delete, or preview scheduled attention digests stored in personal attention settings.

| Action | Required arguments | Optional arguments |
|---|---|---|
| `list` | — | — |
| `upsert` *(root-only)* | `digest` (complete `DigestSettings` object: `id`, `name`, `schedule`, `include`, `target`, optional `scope`, `session_kind`, `unseen_only`, `skip_empty`, `max_items`, `paused`) | — |
| `delete` *(root-only)* | `id` (`1..128`) | — |
| `preview` | `id` or `digest` (or both) | — (strictly read-only) |
