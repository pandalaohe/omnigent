# Publish work slots to System status

Write one UTF-8 JSON file on the machine running the target process. Use its
[data directory](DATA_DIR_LAYOUT.md). Choose the directory by card.

| Card | Relative path |
| --- | --- |
| Host | `run/host-status.d/<writer>.json` |
| Server (administrators) | `run/server-status.d/<writer>.json` |

Create the directory if needed. Use a stable writer name matching
`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. Write a temporary file with a different
extension in the same directory, then replace your file atomically. Use regular
files up to 4096 bytes. The reader considers the first 16 candidate filenames
in sorted order before parsing. Keep private data out of all fields, including
fallback text, which may appear in other status views and notifications.

## Example

Replace the sample times on every refresh. For example, update every 30 seconds
and set expiry two minutes ahead. Stop refreshing to let the reading expire.

```json
{
  "label": "Jobs",
  "value": "6 running, 120 queued",
  "expires_at": "2026-12-14T09:33:40Z",
  "presentation": {
    "label": {"en": "Work slots", "zh-CN": "工作坑位"},
    "state": "warn",
    "metrics": [],
    "slots": {
      "schema": 1,
      "base": 4,
      "running": 6,
      "queued": 120,
      "kinds": [
        {"id": "test", "running": 4, "queued": 120},
        {"id": "build", "running": 2},
        {"id": "render", "label": {"en": "Render", "zh-CN": "渲染"}, "running": 0, "queued": 0}
      ],
      "note": "19 GiB free",
      "updated_at": "2026-12-14T09:31:40Z"
    }
  }
}
```

Open **System status**. The first block on the card shows 6 running, base 4,
120 queued, blue Turbo +2 and an independent warning. Build shows just its
running count. Render shows an explicit zero queue.

## Contract

- Always send nonempty plain strings `label` and `value` (64 characters each)
  and a future `expires_at`. Optional `reason` holds up to 160 characters.
  Optional `since` records when the current state began. Use ISO 8601 dates
  with time and timezone. The fallback fields also serve older readers.
- To show a structured block, include `presentation.label`, `state` (`ok`,
  `warn`, `alert`) and `metrics` (use `[]` when empty). Each of up to eight
  metrics takes a label, a nonnegative numeric value up to 2^53 − 1 and a
  unit from `count`, `%`, `s`, `B`, `B/s`, `MiB`, `GiB`. Optional `detail` and
  `action` appear under View details. Omit `presentation.since` or copy the
  outer `since` exactly.
- Within the presentation, labels (64 characters) and detail, action and note
  (160 characters) take plain single-line text or an object containing one or
  both of `en` and `zh-CN`. Use nonempty text without control characters.
- For work slots, send all the fields in the example's `slots` object except
  `note`, which is optional. Use integer `schema` 1. Counts including `base`
  are integers between 0 and 2^53 − 1. Running above the machine's base turns
  the count blue. At or below base it stays green. There is no maximum field.
  Use `YYYY-MM-DDTHH:mm:ssZ` for `updated_at` (fractional seconds and numeric
  offsets such as `+08:00` also work). This controls the displayed age.
  Only the outer `expires_at` controls expiry.
- Send zero to eight `kinds` in display order with unique IDs matching
  `[a-z0-9-]{1,32}`. Each needs `id` and `running`. Test and build use the
  built-in names and icons for `test` and `build`. Other IDs require a
  `label`. Omit a kind's `queued` when unknown. Machine totals are independent
  of category sums and can include unclassified work.

The first valid, unexpired slots report by writer name (case-sensitive ASCII
order) occupies the fixed block. Other writers keep their regular blocks.
Avoid additional fields inside the presentation or slots. Invalid slots fall
back to ordinary status, an invalid presentation falls back to plain text,
and an invalid or expired base entry disappears. With no current slots report,
the card shows a placeholder.
