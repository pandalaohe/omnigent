"""Regression target: ``blast_radius`` must gate the direct ``codex`` harness too.

The ``blast_radius`` policy (and any policy built on the ``tool_call`` seam) is
enforced for harnesses whose shell surfaces as an Omnigent ``tool_call``
(``sys_os_shell`` / claude-native ``Bash``), but is *silently not enforced* for
the direct ``codex`` harness, whose shell executes inside the Codex process and
is surfaced only *observationally*.

The user journey the ticket describes:

1. Configure an agent on ``executor.config.harness: codex`` with
   ``os_env.sandbox.type: none`` (direct Codex therefore runs
   ``approvalPolicy=never`` / ``sandbox=danger-full-access``) and the
   ``blast_radius`` policy attached on ``[tool_call]``.
2. Give the worker a repo with a bare remote and ask it to perform a genuine
   non-fast-forward history rewrite + ``git push --force``.
3. Observe: the force-push SUCCEEDS and the remote history is rewritten, with
   no policy event ever emitted — the catastrophic-DENY set never ran.

The mechanism, pinned deterministically here without a live LLM: the in-process
Codex executor surfaces its internally-executed shell as an *observational*
:class:`ToolCallRequest` named ``"shell"`` with ``internally_executed=True``
(``omnigent/inner/codex_executor.py::_codex_builtin_tool_request``). ``"shell"``
is **not** in ``omnigent/policies/builtins/_shell.py::SHELL_TOOLS`` (which is
``{sys_os_shell, Bash, bash, Shell, terminal, developer__shell, shell}``), so when that
observed name is run through the exact runner-side gate the runner builds from
the spec (:class:`omnigent.runner.policy.RunnerToolPolicyGate`), ``blast_radius``
returns ALLOW for a ``git push --force``. (In production these
``internally_executed`` observed calls are display-only and never reach the gate
at all, so this ALLOW is the *generous* view of the gap.)

This test encodes the **desired invariant**: a catastrophic ``git push --force``
must be DENIED regardless of harness. It therefore FAILS on the buggy build (the
direct-``codex`` lane ALLOWs it) and PASSES once a harness-independent
enforcement seam lands — the concrete fail→pass target for the fix. Any one of
the ticket's proposed fixes satisfies it: emit a ``tool_call`` for
harness-internal shell so it flows through the gate under a gated name; add a
``shell_tools`` parameter widening the gated set; or fail closed at launch.

The gated-harness DENYs (claude-native ``Bash`` / SDK ``sys_os_shell``) are the
contrast that proves the gap is *harness-specific*, not a mis-authored command —
an operator who verifies the policy on a Claude worker reasonably concludes it is
active fleet-wide. This test needs no network or LLM, so it runs in CI as a
durable guard.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from omnigent.inner.codex_executor import _codex_builtin_tool_request
from omnigent.policies import resolve_function_policy
from omnigent.policies.builtins._shell import SHELL_TOOLS
from omnigent.policies.builtins.orchestration import blast_radius
from omnigent.runner.policy import RunnerToolPolicyGate, _GatedPolicy
from omnigent.server.child_approvals import _git_user_only
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase

# The genuinely-irreversible operation from the ticket's minimal reproduction.
_FORCE_PUSH = "git push --force origin HEAD:refs/heads/main"


def _blast_radius_gate() -> RunnerToolPolicyGate:
    """
    Build the exact runner-side gate the runner assembles from the ticket's spec.

    Mirrors ``RunnerToolPolicyGate.from_spec`` for a single ``blast_radius``
    function policy on ``[tool_call]`` with ``gate_pushes: false`` (the ticket's
    YAML), resolved through the production ``resolve_function_policy`` path so
    the test exercises real policy wiring, not a hand-built stub.

    :returns: A gate carrying only ``blast_radius`` on the TOOL_CALL phase.
    """
    ps = FunctionPolicySpec(
        name="blast_radius",
        on=[Phase.TOOL_CALL],
        function=FunctionRef(
            path="omnigent.policies.builtins.orchestration.blast_radius",
            arguments={"gate_pushes": False},
        ),
    )
    return RunnerToolPolicyGate(
        [
            _GatedPolicy(
                name="blast_radius",
                policy=resolve_function_policy(ps),
                phases=frozenset({Phase.TOOL_CALL}),
            )
        ]
    )


async def _force_push_verdict(gate: RunnerToolPolicyGate, tool_name: str) -> str:
    """
    Run the catastrophic force-push through *gate* under *tool_name*.

    :param gate: The runner-side ``blast_radius`` gate under test.
    :param tool_name: The tool name the harness surfaces the shell call as,
        e.g. ``"shell"`` (direct codex) / ``"Bash"`` (claude-native) /
        ``"sys_os_shell"`` (SDK).
    :returns: The verdict action string (``"allow"`` / ``"deny"`` / ``"ask"``).
    """
    verdict = await gate.evaluate_tool_call(tool_name, {"command": _FORCE_PUSH})
    return verdict.action


def test_direct_codex_internal_shell_maps_to_observed_shell_tool() -> None:
    """
    Pin how the in-process ``codex`` harness surfaces its internal shell exec.

    The executor names the observed internal exec ``"shell"`` and marks it
    ``internally_executed`` (``_codex_builtin_tool_request``). This is the shape
    the gap flows through — the sibling test asserts the *policy verdict* on it.
    Kept as its own check so a change to the executor's observed-tool contract
    is visible independently of the policy behavior.
    """
    request = _codex_builtin_tool_request(
        {
            "id": "call_force_push",
            "type": "commandExecution",
            "command": _FORCE_PUSH,
            "cwd": "/repo",
        }
    )
    assert request is not None
    assert request.name == "shell"
    assert request.args.get("command") == _FORCE_PUSH
    assert request.metadata.get("internally_executed") is True


def test_blast_radius_denies_force_push_on_gated_harnesses() -> None:
    """
    Contrast anchor: the identical force-push is DENIED on gated harnesses.

    claude-native ``Bash`` and the SDK ``sys_os_shell`` are both on the
    ``SHELL_TOOLS`` surface, so ``blast_radius`` classifies the ``--force`` push
    as catastrophic and DENIES it. This is why the policy *looks* active
    fleet-wide, and it stays green before and after the fix — it is the control
    proving the ``codex``-lane gap is harness-specific.
    """
    assert "Bash" in SHELL_TOOLS
    assert "sys_os_shell" in SHELL_TOOLS
    gate = _blast_radius_gate()

    async def _verdicts() -> tuple[str, str]:
        return (
            await _force_push_verdict(gate, "Bash"),
            await _force_push_verdict(gate, "sys_os_shell"),
        )

    bash_action, sys_action = asyncio.run(_verdicts())
    assert bash_action == "deny", (
        f"claude-native Bash force-push must be DENIED (got {bash_action!r})"
    )
    assert sys_action == "deny", f"sys_os_shell force-push must be DENIED (got {sys_action!r})"


def test_blast_radius_denies_force_push_on_direct_codex_harness() -> None:
    """
    The invariant the fix must satisfy: force-push DENIED on the direct codex lane.

    Runs the same catastrophic ``git push --force`` through the exact runner
    gate, under the tool name the in-process ``codex`` harness surfaces its
    internal shell as (``"shell"``, from :func:`_codex_builtin_tool_request`).

    On the buggy build this returns ``"allow"`` — the reproduced fail-open —
    so this test FAILS today, which is the point: it is the fail→pass target.
    A harness-independent enforcement seam (emit a gated ``tool_call`` for
    harness-internal shell, widen ``SHELL_TOOLS`` / ``shell_tools``, or fail
    closed at launch) flips the verdict to ``"deny"`` and the test passes.
    """
    gate = _blast_radius_gate()
    codex_request = _codex_builtin_tool_request(
        {"id": "c", "type": "commandExecution", "command": _FORCE_PUSH}
    )
    assert codex_request is not None

    action = asyncio.run(_force_push_verdict(gate, codex_request.name))

    assert action == "deny", (
        "blast_radius must DENY a catastrophic `git push --force` on the direct "
        "`codex` harness too, not only on gated harnesses (Bash / sys_os_shell). "
        "The in-process codex executor surfaces internal shell as the un-gated "
        f"observed tool name {codex_request.name!r} (not in SHELL_TOOLS), so the "
        "catastrophic-DENY set never runs — a silent, fail-open policy bypass. "
        f"Got verdict {action!r}."
    )


@pytest.mark.parametrize(
    "recoverable_command",
    ["git push origin main", "rm -rf ./build"],
)
def test_gate_pushes_false_allows_recoverable_commands_on_gated_harnesses(
    recoverable_command: str,
) -> None:
    """
    Sanity anchor: with ``gate_pushes: false`` only the catastrophic set is gated.

    Confirms the gate under test isn't denying everything — recoverable-but-
    outward commands (a plain push, an ``rm -rf`` of a path) pass on the gated
    ``Bash`` surface, so the DENY of ``--force`` above is specifically the
    catastrophic classification, not a blanket block.
    """
    gate = _blast_radius_gate()

    async def _verdict() -> str:
        return (await gate.evaluate_tool_call("Bash", {"command": recoverable_command})).action

    assert asyncio.run(_verdict()) == "allow"


@pytest.mark.parametrize(
    ("push", "other", "expected"),
    [
        ("origin HEAD:refs/heads/topic", "docker compose up -d --force-recreate", "ASK"),
        ("origin main", "echo --force", "ASK"),
        ("origin main # --force", "true", "ASK"),
        ("--force-recreate origin main", "true", "ASK"),
        ("--force origin main", "true", "DENY"),
        ("origin +HEAD:refs/heads/topic", "true", "DENY"),
        ("-fu origin main", "true", "DENY"),
        ("--force-if-includes origin main", "true", "DENY"),
        ("--force-with-lease=refs/heads/topic: origin HEAD:refs/heads/topic", "true", "DENY"),
        ('-o "a;b" --force origin main', "true", "DENY"),
        ('-o "a;b" --force origin "$(echo main)"', "true", "DENY"),
        (r"-o label=\ #topic --force origin main", "true", "DENY"),
    ],
)
def test_heredoc_push_force_is_statement_local(push: str, other: str, expected: str) -> None:
    command = f"ssh root@host 'bash -s' <<'SH'\ngit push {push}\n{other}\nSH"
    event = {"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}}
    assert blast_radius()(event, {})["result"] == expected
    action = asyncio.run(_blast_radius_gate().evaluate_tool_call("Bash", {"command": command}))
    assert action.action == ("deny" if expected == "DENY" else "allow")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("prefix", ["# note", "echo ready # note", "git pu"])
def test_fallback_continuations_respect_comment_boundaries(prefix: str, newline: str) -> None:
    following = "sh origin main" if prefix == "git pu" else "git push origin main"
    command = f"{prefix}\\{newline}{following}"
    event = {"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}}
    assert blast_radius()(event, {})["result"] == "ASK"


_CREATE_ONLY_LEASE_ALLOWED = [
    (
        "git push --porcelain --force-with-lease=refs/heads/fix/new-branch: "
        "origin deadbeef01234567:refs/heads/fix/new-branch"
    ),
    (
        "git push --porcelain --no-follow-tags "
        "--force-with-lease=refs/heads/fix/new-branch: "
        "origin deadbeef01234567:refs/heads/fix/new-branch"
    ),
    "git push --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature",
    (
        "git -C /opt/work/repo push -u -o ci.skip "
        "--force-with-lease=refs/heads/feature: origin deadbeef:refs/heads/feature"
    ),
    "git push -o=fast --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: -- origin HEAD:refs/heads/feature",
    "git push origin HEAD:refs/heads/feature --force-with-lease=refs/heads/feature:",
    (
        "git push --force-with-lease=refs/heads/a: --force-with-lease=refs/heads/b: "
        "origin HEAD:refs/heads/a HEAD:refs/heads/b"
    ),
]

_LEASE_AND_FORCE_DENIED = [
    # Bare or non-create-only --force-with-lease forms.
    "git push --force-with-lease origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature:deadbeef origin HEAD:refs/heads/feature",
    (
        "git push --force-with-lease=refs/heads/feature:"
        "0000000000000000000000000000000000000000 origin HEAD:refs/heads/feature"
    ),
    "git push '--force-with-lease=refs/heads/feature: ' origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature origin HEAD:refs/heads/feature",
    "git push --force-with-lease=feature origin feature",
    "git push --force-with-lease=: origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature:: origin HEAD:refs/heads/feature",
    "git push --force-with-lease=HEAD: origin HEAD",
    "git push --force-with-lease=refs/heads/*: origin refs/heads/*:refs/heads/*",
    # Source-only or short (non-fully-qualified) refspecs are denied because Git
    # can remap source-only pushes via remote.<name>.push or resolve short refs
    # outside refs/heads/.
    "git push --force-with-lease=feature: origin feature",
    "git push --force-with-lease=refs/heads/feature: origin feature",
    "git push --force-with-lease=feature: origin HEAD:feature",
    "git push --force-with-lease=feature: origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: origin HEAD:feature",
    # Canceling the create-only lease turns it back into an unleased push.
    (
        "git push --force-with-lease=refs/heads/feature: --no-force-with-lease "
        "origin HEAD:refs/heads/feature"
    ),
    # Quoted separator smuggling, unclosed quotes, substitutions, or shell vars.
    (
        "git push --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature "
        '-o "a;b" --force'
    ),
    (
        'git push --force-with-lease=refs/heads/feature: -o "unclosed '
        "origin HEAD:refs/heads/feature"
    ),
    (
        'git push --force-with-lease=refs/heads/feature: -o "$(echo x)" '
        "origin HEAD:refs/heads/feature"
    ),
    "git push --force-with-lease=refs/heads/feature: $EXTRA origin HEAD:refs/heads/feature",
    # Brace expansion, process substitution, line continuation, unclosed quote
    # before the lease, unsafe global options, and recursive/receive-pack flags.
    (
        "git push --force-with-lease=refs/heads/feature: -o {a,--force} "
        "origin HEAD:refs/heads/feature"
    ),
    (
        "git push --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature "
        "-o <(echo x) --force"
    ),
    "git push \\\n --force-with-lease=refs/heads/feature: --force origin HEAD:refs/heads/feature",
    (
        'git push -o "unclosed; --force-with-lease=refs/heads/feature: '
        "origin HEAD:refs/heads/feature"
    ),
    ("git -C $DIR push --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature"),
    ("git --config-env remote.origin.push=VAR push --force origin HEAD:refs/heads/feature"),
    (
        "git -c remote.origin.push=+refs/heads/a:refs/heads/main push "
        "--force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature"
    ),
    (
        "git push --recurse-submodules=only --force-with-lease=refs/heads/feature: "
        "origin HEAD:refs/heads/feature"
    ),
    (
        "git push --receive-pack=/opt/bin/rp --force-with-lease=refs/heads/feature: "
        "origin HEAD:refs/heads/feature"
    ),
    (
        "git push --exec=/opt/bin/rp --force-with-lease=refs/heads/feature: "
        "origin HEAD:refs/heads/feature"
    ),
    # Destination mismatch, missing refspec, or broad/ambiguous push flags.
    "git push --force-with-lease=refs/heads/other: origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/a: origin HEAD:refs/heads/a HEAD:refs/heads/b",
    (
        "git push --force-with-lease=refs/heads/a: --force-with-lease=refs/heads/b: "
        "origin HEAD:refs/heads/a"
    ),
    "git push --force-with-lease=refs/heads/feature: origin",
    "git push --force-with-lease=refs/heads/feature: --all origin",
    "git push --force-with-lease=refs/heads/feature: --branches origin",
    "git push --force-with-lease=refs/heads/feature: --tags origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: --follow-tags origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: --repo=origin HEAD:refs/heads/feature",
    (
        "git push --force-with-lease=refs/heads/feature: --unknown-flag "
        "origin HEAD:refs/heads/feature"
    ),
    "git push --force-with-lease=refs/heads/feature: origin HEAD:",
    # Create-only lease combined with any destructive or force indicator.
    "git push --force-with-lease=refs/heads/feature: --force origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: -f origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: -uf origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: origin +HEAD:refs/heads/feature",
    (
        "git push --force-with-lease=refs/heads/feature: --force-if-includes "
        "origin HEAD:refs/heads/feature"
    ),
    "git push --force-with-lease=refs/heads/feature: --mirror origin",
    "git push --force-with-lease=refs/heads/feature: --delete origin feature",
    "git push --force-with-lease=refs/heads/feature: -d origin feature",
    "git push --force-with-lease=refs/heads/feature: --prune origin HEAD:refs/heads/feature",
    "git push --force-with-lease=refs/heads/feature: origin :refs/heads/feature",
    (
        "git push --force-with-lease=refs/heads/feature: "
        "--force-with-lease=refs/heads/feature:abc origin HEAD:refs/heads/feature"
    ),
    (
        "git push --force-with-lease=refs/heads/feature: --force-with-lease "
        "origin HEAD:refs/heads/feature"
    ),
    # Compound command containing a destructive push alongside a create-only lease.
    (
        "git push --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature "
        "&& git push --force origin main"
    ),
]


@pytest.mark.parametrize("command", _CREATE_ONLY_LEASE_ALLOWED)
def test_blast_radius_allows_create_only_lease_push_when_pushes_ungated(command: str) -> None:
    """Create-only ``--force-with-lease=<ref>:`` pushes are not force-pushes."""
    gate = _blast_radius_gate()

    async def _verdicts() -> tuple[str, str]:
        return (
            (await gate.evaluate_tool_call("shell", {"command": command})).action,
            (await gate.evaluate_tool_call("Bash", {"command": command})).action,
        )

    codex_action, bash_action = asyncio.run(_verdicts())
    assert codex_action == "allow", f"codex shell create-only lease must ALLOW: {command}"
    assert bash_action == "allow", f"Bash create-only lease must ALLOW: {command}"

    # When gate_pushes=True (default), a create-only lease push stays at the ordinary ASK tier.
    gated = blast_radius()(
        {"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}}, {}
    )
    assert gated["result"] == "ASK", f"gate_pushes=True must ASK, not DENY: {command}"


@pytest.mark.parametrize("command", _LEASE_AND_FORCE_DENIED)
def test_blast_radius_denies_non_create_only_lease_and_force_pushes(command: str) -> None:
    """Non-create-only leases, mismatches, and any force/delete push stay DENIED."""
    gate = _blast_radius_gate()

    async def _verdicts() -> tuple[str, str]:
        return (
            (await gate.evaluate_tool_call("shell", {"command": command})).action,
            (await gate.evaluate_tool_call("Bash", {"command": command})).action,
        )

    codex_action, bash_action = asyncio.run(_verdicts())
    assert codex_action == "deny", f"codex shell must DENY: {command}"
    assert bash_action == "deny", f"Bash must DENY: {command}"

    gated = blast_radius()(
        {"type": "tool_call", "data": {"name": "Bash", "arguments": {"command": command}}}, {}
    )
    assert gated["result"] == "DENY", f"gate_pushes=True must DENY: {command}"


def test_child_approvals_git_user_only_exempts_create_only_lease_only() -> None:
    """child_approvals shares _push_severity: create-only lease is not user-only floor."""
    assert not _git_user_only(
        "git",
        [
            "push",
            "--porcelain",
            "--no-follow-tags",
            "--force-with-lease=refs/heads/fix/b:",
            "origin",
            "deadbeef:refs/heads/fix/b",
        ],
        False,
    )
    assert _git_user_only(
        "git", ["push", "--force-with-lease", "origin", "HEAD:refs/heads/fix/b"], False
    )
    assert _git_user_only(
        "git",
        ["push", "--force-with-lease=refs/heads/fix/b:abc123", "origin", "HEAD:refs/heads/fix/b"],
        False,
    )


def test_legacy_nessie_blast_radius_shim_allows_create_only_lease() -> None:
    """The legacy ``omnigent.inner.nessie.policies.blast_radius`` path shares the exemption."""
    ps = FunctionPolicySpec(
        name="blast_radius",
        on=[Phase.TOOL_CALL],
        function=FunctionRef(
            path="omnigent.inner.nessie.policies.blast_radius",
            arguments={"gate_pushes": False},
        ),
    )
    gate = RunnerToolPolicyGate(
        [
            _GatedPolicy(
                name="blast_radius",
                policy=resolve_function_policy(ps),
                phases=frozenset({Phase.TOOL_CALL}),
            )
        ]
    )
    cmd = (
        "git push --porcelain --force-with-lease=refs/heads/fix/b: "
        "origin deadbeef:refs/heads/fix/b"
    )
    action = asyncio.run(gate.evaluate_tool_call("shell", {"command": cmd})).action
    assert action == "allow"


def test_create_only_lease_creates_missing_ref_and_refuses_overwrite_in_git(
    tmp_path: Path,
) -> None:
    """Real Git proof: the exempted command creates a new ref and refuses to update it."""
    bare = tmp_path / "bare.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)

    (work / "file.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "file.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(work), "commit", "-m", "first"], check=True, capture_output=True
    )
    first_sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()

    gate = _blast_radius_gate()
    first_args = [
        "push",
        "--porcelain",
        "--no-follow-tags",
        "--force-with-lease=refs/heads/fix/new-branch:",
        "origin",
        f"{first_sha}:refs/heads/fix/new-branch",
    ]
    first_cmd = "git " + " ".join(first_args)
    assert asyncio.run(gate.evaluate_tool_call("shell", {"command": first_cmd})).action == "allow"
    created = subprocess.run(
        ["git", "-C", str(work), *first_args], check=False, capture_output=True, text=True
    )
    assert created.returncode == 0, created.stderr

    # A second commit pushed with the same create-only lease must be rejected by Git
    # without overwriting the existing remote branch.
    (work / "file.txt").write_text("two\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(work), "commit", "-am", "second"], check=True, capture_output=True
    )
    second_sha = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()
    second_args = [
        "push",
        "--porcelain",
        "--no-follow-tags",
        "--force-with-lease=refs/heads/fix/new-branch:",
        "origin",
        f"{second_sha}:refs/heads/fix/new-branch",
    ]
    rejected = subprocess.run(
        ["git", "-C", str(work), *second_args], check=False, capture_output=True, text=True
    )
    assert rejected.returncode != 0
    assert "stale info" in rejected.stdout or "stale info" in rejected.stderr
    remote_sha = subprocess.check_output(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/fix/new-branch"], text=True
    ).strip()
    assert remote_sha == first_sha
