"""``omnigent session lookup``: harness conversation id → Omnigent session.

An agent CLI rotates its own conversation id on ``/clear`` while the Omnigent
session it belongs to keeps its identity. Reading that mapping back is how a
caller holding only an old vendor id (recorded by some outside tool) finds the
session it belongs to, and the parent chain it sits in.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from omnigent import cli as cli_mod

_CONV = "conv_0123456789abcdef0123456789abcd"
_PARENT = "conv_fedcba9876543210fedcba98765432"
_ROOT = "conv_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


class _FakeServer:
    """Routes the CLI's own HTTP client to an in-memory session graph."""

    def __init__(self, sessions: dict[str, dict[str, Any]]) -> None:
        self.sessions = sessions
        self.seen: list[str] = []
        self.denied: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.path)
        session_id = request.url.path.removeprefix("/v1/sessions/")
        if session_id.startswith("by-harness-session/"):
            harness_session = request.url.params.get("id") or session_id.removeprefix(
                "by-harness-session/"
            )
            return httpx.Response(200, json=self._match(harness_session))
        session = self.sessions.get(session_id)
        if session is None or session_id in self.denied:
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        return httpx.Response(200, json=session)

    def _match(self, harness_session: str) -> dict[str, Any]:
        matches = []
        for session in self.sessions.values():
            labels = session.get("labels", {})
            if (
                session.get("external_session_id") == harness_session
                or labels.get("omnigent.acp.session_id") == harness_session
                or harness_session in labels.get("omnigent.acp.session_id.history", "").split(",")
            ):
                matches.append(session)
        # The route answers one unique row or nothing, never a guess.
        return (
            {"data": matches, "has_more": False}
            if len(matches) == 1
            else {"data": [], "has_more": False}
        )


@pytest.fixture()
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_FakeServer]:
    from omnigent.util.server_url import ServerUrl

    fake = _FakeServer(
        {
            _ROOT: {
                "id": _ROOT,
                "parent_session_id": None,
                "harness": "ag-acp",
                "title": "root",
                "labels": {},
            },
            _PARENT: {
                "id": _PARENT,
                "parent_session_id": _ROOT,
                "harness": "ag-acp",
                "title": "parent",
                "labels": {},
            },
            _CONV: {
                "id": _CONV,
                "parent_session_id": _PARENT,
                "harness": "ag-acp",
                "title": "leaf",
                "external_session_id": "68caaeac-old-ag-conversation",
                "labels": {},
            },
        }
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        cli_mod, "_resolve_attach_server_url", lambda server, configured: ServerUrl("http://t")
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **kwargs: {})
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(fake), base_url=kwargs["base_url"]
        ),
    )
    yield fake


def test_lookup_resolves_an_old_harness_session_id(server: _FakeServer) -> None:
    """The recorded external session id maps back to the Omnigent session."""
    result = CliRunner().invoke(
        cli_mod.cli, ["session", "lookup", "--harness-session", "68caaeac-old-ag-conversation"]
    )
    assert result.exit_code == 0, result.output
    assert _CONV in result.output


def test_lookup_prints_the_parent_chain_root_first(server: _FakeServer) -> None:
    """The chain is what makes an old id usable against a board claim."""
    result = CliRunner().invoke(
        cli_mod.cli, ["session", "lookup", "--harness-session", "68caaeac-old-ag-conversation"]
    )
    assert result.exit_code == 0, result.output
    lines = [line.strip() for line in result.output.splitlines() if line.strip()]
    chain_line = next(line for line in lines if line.startswith("chain:"))
    assert chain_line == f"chain: {_ROOT} -> {_PARENT} -> {_CONV}"


def test_lookup_json_carries_the_session_and_the_chain(server: _FakeServer) -> None:
    """A caller parsing the answer gets the ids, not a rendered sentence."""
    result = CliRunner().invoke(
        cli_mod.cli,
        ["session", "lookup", "--harness-session", "68caaeac-old-ag-conversation", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["session_id"] == _CONV
    assert payload["parent_session_id"] == _PARENT
    assert payload["chain"] == [_ROOT, _PARENT, _CONV]
    assert payload["harness_session_id"] == "68caaeac-old-ag-conversation"


def test_lookup_resolves_a_rotated_away_acp_thread_id(server: _FakeServer) -> None:
    """An ACP thread id that `/clear` already replaced still resolves.

    The live ``omnigent.acp.session_id`` label is overwritten on the next
    ``session/new``; the bounded history is what keeps the old one answerable.
    """
    server.sessions[_CONV]["external_session_id"] = None
    server.sessions[_CONV]["labels"] = {
        "omnigent.acp.session_id.history": "vendor-acp-thread-0,vendor-acp-thread-1"
    }
    result = CliRunner().invoke(
        cli_mod.cli, ["session", "lookup", "--harness-session", "vendor-acp-thread-1"]
    )
    assert result.exit_code == 0, result.output
    assert _CONV in result.output


def test_lookup_reports_an_unknown_harness_session(server: _FakeServer) -> None:
    """An id nobody recorded is a clear miss, not an empty success."""
    result = CliRunner().invoke(
        cli_mod.cli, ["session", "lookup", "--harness-session", "not-a-session-anywhere"]
    )
    assert result.exit_code == 1
    assert "no session records" in result.output.lower()


def test_lookup_requires_the_argument(server: _FakeServer) -> None:
    """No id, no lookup."""
    result = CliRunner().invoke(cli_mod.cli, ["session", "lookup"])
    assert result.exit_code != 0
    assert "--harness-session" in result.output


def test_lookup_stops_the_chain_at_a_session_the_caller_cannot_read(
    server: _FakeServer,
) -> None:
    """A parent read that 404s never extends the chain with another's id."""
    server.denied.add(_PARENT)
    result = CliRunner().invoke(
        cli_mod.cli,
        ["session", "lookup", "--harness-session", "68caaeac-old-ag-conversation", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["session_id"] == _CONV
    assert payload["chain"] == [_CONV]


def test_lookup_resolves_the_live_acp_thread_id(server: _FakeServer) -> None:
    """The current thread is recorded as its own label, not yet in the history."""
    server.sessions[_CONV]["external_session_id"] = None
    server.sessions[_CONV]["labels"] = {"omnigent.acp.session_id": "vendor-acp-live-1"}
    result = CliRunner().invoke(
        cli_mod.cli, ["session", "lookup", "--harness-session", "vendor-acp-live-1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["session_id"] == _CONV


def test_lookup_reports_the_logical_session_after_a_handover(
    server: _FakeServer,
) -> None:
    """A rotated session hands over; the caller must act on the successor.

    This is what keeps a shell started before the handover useful: the Omnigent
    id it carries is now the retired session, and ``succeeded_by`` names the
    live one.
    """
    successor = "conv_99999999999999999999999999999999"
    server.sessions[_CONV]["succeeded_by"] = successor
    server.sessions[successor] = {
        "id": successor,
        "parent_session_id": _PARENT,
        "harness": "antigravity-native",
        "title": "leaf after clear",
        "labels": {},
    }
    result = CliRunner().invoke(
        cli_mod.cli,
        ["session", "lookup", "--harness-session", "68caaeac-old-ag-conversation", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["session_id"] == _CONV
    assert payload["logical_session_id"] == successor
