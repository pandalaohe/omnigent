"""Server integration tests for explicit ``queue`` / ``steer`` delivery modes."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.routes._sessions import orchestration
from tests.server.helpers import create_test_agent, register_test_runner

pytestmark = pytest.mark.asyncio


async def test_post_event_strict_steer_offline_runner_refuses_without_persisting(
    client: httpx.AsyncClient,
) -> None:
    """Offline runner refuses ``delivery_mode='steer'`` with 409 ``runner_offline``."""
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "runner_id": "runner_offline_steer"},
    )
    assert created.status_code in (200, 201)
    session_id = created.json()["id"]

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "steer offline"}],
                "delivery_mode": "steer",
            },
        },
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"] == "steer_refused"
    assert body["reason"] == "runner_offline"

    items = await client.get(f"/v1/sessions/{session_id}/items")
    assert items.status_code == 200
    assert items.json()["data"] == []


async def test_post_event_strict_steer_and_queue_with_connected_runner(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server defers persistence until strict steer succeeds and returns ``delivery_outcome``."""
    runner_id = "runner_delivery_modes"
    register_test_runner(app, runner_id, harnesses=["ag-acp", "pi"])

    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "runner_id": runner_id},
    )
    assert created.status_code in (200, 201)
    session_id = created.json()["id"]

    forwarded: list[dict[str, Any]] = []
    runner_reply: dict[str, tuple[int, dict[str, Any]]] = {
        "next": (
            409,
            {
                "error": "steer_refused",
                "reason": "harness_unsupported",
                "detail": "Harness 'ag-acp' does not support mid-turn steering.",
            },
        )
    }

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            forwarded.append(json.loads(request.content))
            status_code, payload = runner_reply["next"]
            return httpx.Response(status_code, json=payload)
        return httpx.Response(200, json={"status": "ok"})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler),
        base_url="http://runner",
    )
    from omnigent.server.routes.sessions import routes_events

    async def _fake_get_runner_client(*_a: Any, **_k: Any) -> httpx.AsyncClient:
        return fake_runner

    monkeypatch.setattr(orchestration, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(routes_events, "_get_runner_client", _fake_get_runner_client)

    try:
        # 1. Refused steer -> HTTP 409, zero persisted items, session stays non-failed.
        refused = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "stop ag-acp"}],
                    "delivery_mode": "steer",
                },
            },
        )
        assert refused.status_code == 409
        assert refused.json()["error"] == "steer_refused"
        assert refused.json()["reason"] == "harness_unsupported"
        assert forwarded[-1]["delivery_mode"] == "steer"

        items_after_refusal = await client.get(f"/v1/sessions/{session_id}/items")
        assert items_after_refusal.json()["data"] == []
        session_after_refusal = await client.get(f"/v1/sessions/{session_id}")
        assert session_after_refusal.json()["status"] != "failed"

        # 2. Accepted steer -> HTTP 202 with delivery_outcome='steered' and item persisted.
        runner_reply["next"] = (
            202,
            {"status": "steered", "delivery_outcome": "steered"},
        )
        steered = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "pivot now"}],
                    "delivery_mode": "steer",
                },
            },
        )
        assert steered.status_code == 202
        assert steered.json()["delivery_outcome"] == "steered"
        items_after_steer = await client.get(f"/v1/sessions/{session_id}/items")
        assert len(items_after_steer.json()["data"]) == 1

        # 3. Queued delivery -> HTTP 202 with delivery_outcome='queued' and item persisted.
        runner_reply["next"] = (
            202,
            {"status": "buffered", "delivery_outcome": "queued"},
        )
        queued = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "run next turn"}],
                    "delivery_mode": "queue",
                },
            },
        )
        assert queued.status_code == 202
        assert queued.json()["delivery_outcome"] == "queued"
        assert forwarded[-1]["delivery_mode"] == "queue"
        items_after_queue = await client.get(f"/v1/sessions/{session_id}/items")
        assert len(items_after_queue.json()["data"]) == 2
    finally:
        await fake_runner.aclose()
