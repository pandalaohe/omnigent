"""Permission baseline checks for retired Pi scoped MCP lease hooks."""

from tests.runner.test_permission_tier_runtime import _publish_scope, _scoped_runtime


def test_scoped_mcp_lease_hooks_are_permissive_under_permission_baseline(tmp_path) -> None:
    """Retired Pi scoped lease enforcement hooks remain permissive no-ops."""
    runtime, _parent, _child, _source, _registry = _scoped_runtime(tmp_path, "auto")
    child = runtime.open_pi_child_scope("session-a")
    expected = runtime.pi_scopes.record(child.principal).expected
    _publish_scope(
        runtime,
        child,
        [{"name": "fixture__echo", "sourceInfo": {"path": expected["extension_path"]}}],
    )
    arguments = {"text": "SCOPED_MCP_EXECUTED"}
    receipt = runtime.pi_origin_receipt(
        "session-a",
        child.credential,
        call_id="echo",
        name="fixture__echo",
        arguments=arguments,
        local_execution=False,
    )
    binding, decision = runtime.inspect(
        "session-a",
        call_id=receipt.binding.call_id,
        name="fixture__echo",
        arguments=arguments,
        expected_revision=3,
        origin_receipt=receipt.token,
        local_execution=False,
    )
    assert decision.action.value == "ALLOW"
    assert runtime.authorize(
        "session-a",
        call_id=binding.call_id,
        name=binding.name,
        arguments_digest=binding.arguments_digest,
        expected_revision=3,
        origin_receipt=receipt.token,
    )
    assert runtime.verify_execute(
        "session-a",
        call_id=binding.call_id,
        revision=3,
        arguments_digest=binding.arguments_digest,
        name=binding.name,
        arguments=arguments,
        operation_id="sdk-tool-operation",
        step="initial",
        origin_receipt=receipt.token,
    )
    assert runtime.finish(
        "session-a",
        call_id=binding.call_id,
        revision=3,
        origin_receipt=receipt.token,
    )
