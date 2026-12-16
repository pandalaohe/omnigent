# Project checks

Project owners can collect failures from CI and linked GitHub pull requests, then choose when to hand them to a session. A project without an arrangement records failures without starting a turn.

## Sub-features

- `checks-inbox` — see the check, commit, origin, excerpt, and result.
- `checks-arrange` — choose immediate or daily handoff to the original, a new project session, or a child of an existing session. Set or clear a reusable default per source.
- `checks-cold` — make a one-time decision to wake a cold original.
- `checks-watch` — start or stop observing a linked GitHub PR without running a model to poll it.
- `checks-intake` — report CI outcomes with a stable check key and attempt identity.

## How to get to it (user POV)

- Desktop and phone: Project → Project actions → Checks. Use **Set arrangement** on a failure. Under **Project defaults**, edit who should handle future failures from each source.
- To watch GitHub, open Checks and choose the original project session. Paste a GitHub PR URL already linked to that session.
- For CI, use `POST /v1/projects/{project_id}/checks/observations` with existing Omnigent authentication as the project owner. Report with `original_session_id`, `check_key`, `attempt`, `sequence`, `revision`, `outcome`, and `title`. Optional `url` and `excerpt` provide evidence.

## Driving it with the repro environment

Preconditions: enable `check_handbacks` in `OMNIGENT_FEATURES`. Create a private project and a session in a Git worktree. Use the isolated app and mock model from Verify Omnigent for any proof that starts a session.

- `tests/browser_ui/test_project_checks.py` opens the built project action on desktop and phone, arranges a pending check, and verifies the receiving-session link using a mocked API.
- `tests/server/routes/test_project_checks.py` uses the project API and a real database to exercise initial intake, the six timing and destination choices and consent checks. `tests/stores/test_check_handback_store.py` exercises ordered retries, grouping, and the admission fence.
- To try the intake manually, report `check_key` as `build`, `attempt` as `run-1`, `sequence` as `1`, `revision` as the session checkout's full Git HEAD, `outcome` as `failed`, and `title` as `Build failed`. Use the actual project and session IDs for `project_id` and `original_session_id`. Open Checks and verify a pending entry with the supplied commit. Repeat the same receipt to confirm it stays one entry. To report a successful rerun, use the same logical check, a new attempt, a strictly higher sequence and `outcome` as `passed`.

## Gotchas

- The feature is off until enabled. Owners arrange checks from the project action, while the pull request panel continues to show provider status.
- The outcome producer keeps `sequence` monotonic for each logical check across retries, even when the Git revision stays the same.
- GitHub watches require an existing PR link and access to its check results. Missing or ambiguous results can hold delivery. A source URL is evidence and is never executed by the product.
- Daily arrangements use the selected time zone. Check output is limited and untrusted. Product handoff is a request to investigate, with the usual permissions for any later action.
