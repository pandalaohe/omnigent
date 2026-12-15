# Agent requests to open a file

Use the [verification entry](../README.md) for isolation and cleanup. Files and
the workspace browser are not yet mapped in the feature map; the checks below
cover artifact request routing and tool reporting.

## Component and runner checks

Use Node 24 for web vitest. From `web/`, run the AppShell, GridSessionPane and
artifactOpenBus test files with `pnpm exec vitest run`. These checks distinguish
an active workspace, a background session, an unmounted consumer, grid selection
and guarded navigation. Runner coverage lives in
`tests/runner/test_open_in_panel_dispatch.py`; use the project's isolated pytest
wrapper. `tests/server/routes/test_artifacts.py` covers the artifact route and
the file-serving refusals separately. Run the FilesPanel, SessionDocuments,
useSessionDocuments and ArchiveTranscriptViewer tests for recovery from history,
filtering and navigation back to the originating event.

## Manual acceptance

In an isolated instance started through Verify Omnigent, create two sessions
with readable HTML and Markdown files. Collapse the workspace, call
`open_in_panel` from the selected session and check that its file appears.
Switch to the other session while the first session emits another request;
return to the first and check that the latest received file appears. Repeat in
a grid with the issuing pane unselected, then select it. With unsaved edits,
decline navigation and check that the editor is preserved.

Check that with zero subscribers the tool reports `not_delivered` and points
to Session documents. Retry only to request an immediate preview. With
subscribers it reports `sent_unconfirmed`. Neither confirms that a
human saw the file. Client-side deferral lasts for this page lifetime only.
The server records the normalized path in session history for later retrieval
without replaying missed requests as automatic opens.
Multiple browsers handle their own received request independently. A successful
event publication also does not prove file existence, read permission or preview
loading.

## Finding a missed document

1. In a session and a child with different workspaces, write different Markdown
   files at the same relative path. Have the agent request an HTML preview
   while the session has no viewers. Reopen the session and select Files in
   the classic workspace panel. Check that the path bar stays visible when
   either section expands and that pressing its header again restores the split.
2. Find the HTML request in Session documents. Search by name and child title,
   switch between grouped and flat lists, and check that excluding writes
   keeps the explicit request. Load older entries as needed. Try Today,
   Yesterday, the last seven days, All and an inclusive calendar range.
   Changing a file's modification time must leave the event date unchanged.
3. Copy a path, open both same-named files and verify each workspace's content.
   Follow the message action and check the originating session and event.
   Confirm that Changes still shows the original single list. Stop the
   isolated instance and owned browser when done.
