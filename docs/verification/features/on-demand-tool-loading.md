# On-demand tool loading

Verify ag-acp's small eager core and meta pair without touching other harnesses. Record the checkout revision, agy version, commands, results and evidence path for every run.

## Automated checks

Run the relay suite and the ACP suite separately:

- `tests/tools/test_exposure.py`
- `tests/harnesses/claude_native/test_tool_exposure_relay.py`
- `tests/inner/test_acp_tool_exposure.py`
- `tests/harnesses/test_permission_tiers.py::test_call_tool_permissions_use_the_inner_call_and_search_is_read`
- the fitted-catalog cases in `tests/inner/test_acp_executor.py` (explicitly pinned to `OMNIGENT_TOOL_EXPOSURE=legacy`)

Use `infra/fork-ci-check.sh` where the checkout provides `.venv/bin/python`. On Windows, use the worktree's `.venv/Scripts/python.exe` directly with empty HOME/USERPROFILE/APPDATA/TMP and runner variables unset. Apply the host CPU gate, BelowNormal and one worker. Finish with ruff, format and pyrefly on the touched files.

## Real agy acceptance

Use a temporary workspace and a uniquely named scratch MCP server. The real HOME may supply agy login, but no test credential is read or written; only agy's own cache for that server may change under `~/.gemini`. All Omnigent tool calls return dummy results.

1. Start with an empty catalog and record agy's available-skill count.
2. Offer the legacy fitted catalog, then the default core+meta catalog from the same full catalog. Record each `tools/list` JSON byte count. The default advertisement must be the four core tools plus `search_tools` and `call_tool`.
3. Start a fresh default session. Its scratch-server tool cache must equal those six advertised tools, and its skill count must equal the empty baseline. No warmup prompt is allowed before the first scored prompt.
4. Run five English and five Chinese prompts. Three must explicitly name an instruction tool. At least nine must reach the intended inner tool through search and/or `call_tool`; record the actual inner calls and latency.
5. Set `OMNIGENT_TOOL_EXPOSURE=legacy` and confirm the advertisement is byte-identical to the previous fitted catalog.
6. Close only the sessions and relays created by the run. Clean only its scratch workspace and uniquely named server cache; do not touch other agy sessions or caches.

A source-only test run proves no live agy result. An unexecuted baseline, skill comparison or prompt remains unverified.
