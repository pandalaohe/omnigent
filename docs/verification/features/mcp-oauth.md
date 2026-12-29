# MCP OAuth recovery

Use an isolated checkout and test database. Do not sign in to a live service or
attach a saved account. Run the server tests in the project's isolated test
environment with the files below.

- `tests/server/test_mcp_oauth_recovery.py` drives a synthetic OAuth issuer and
  Streamable HTTP service. Check one renewal per expiry under concurrent use,
  no idle requests and no replay after an interrupted response. Confirm that
  transient errors keep the grant and a refused grant requires reconnection.
- `tests/server/test_mcp_registry.py` and `tests/server/test_mcp_registry_settings.py`
  cover pending consent, account isolation, rotation, disconnect and enabled tools.
- `tests/harnesses/codex_native/app_server/test_startup.py` covers version-dependent
  MCP notifications on normal and fallback startup. Check the runner relay tests
  with the same candidate.

Run the MCP registry and service form component tests in the web workspace.
With a synthetic provider in an isolated browser, open Settings → MCP and
discover OAuth scopes. Check that offline access starts unchecked and that
rediscovery preserves explicit choices. When the provider offers offline access,
check the renewal recommendation and background access explanation. On edit,
change the scope set, check the reconnection warning, then restore the saved
scopes and verify the warning clears. Open token details by keyboard and touch
in both supported languages. Confirm that only renewable accounts promise
renewal support and that a short token lifetime is distinct from authorization.
Verify the service can be configured
while the account needs attention or has no tools enabled. Check the enabled
tools again after changing the selection in an existing session.

After an interruption, look up a previously returned task identifier using
the provider's read-only lookup if available. When no reference was returned,
check provider history before considering a new submission. The gateway
cannot establish whether an unacknowledged operation was accepted.

Record only the candidate, status transitions, invocation counts and pass or
fail. Keep authorization data, tool payloads and links out of evidence.
Close the isolated browser and discard the disposable fixture database.

## Managed tool discovery

Use the synthetic catalogs in `tests/server/test_mcp_discovery.py` and the
settings browser test `tests/browser_ui/test_mcp_discovery.py`. With a new
service, list 65 names, clear the filtered matches and enable one again.
Save, reload and add a name. Verify that the new name is enabled and the
previously excluded one stays off. Repeat in a fixed service and confirm
that no name was added. A failed listing must leave manual calls available
in fixed mode and block unknown automatic calls. Test revocation in an
already open session and while the upstream request is queued.

Upgrade readers before enabling policy writes. The legacy projection denies
all users for automatic services. Before downgrade, stop policy writes and
freeze each automatic service to a verified fixed list or disable it with
an empty fixed list. Retain the authoritative policy rows. Do not delete an
override to disable a service, as this restores its file entry. Confirm the
fallback behavior with `tests/stores/test_mcp_service_store.py`.
