"""Exercise the built chat against a committed handover and a cold page reload."""

from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.chat._geometry_helpers import open_live
from tests.browser_ui.chat.session_contract import chat_session_handle, list_payload, message_item
from tests.browser_ui.conftest import BrowserContract


@pytest.mark.parametrize("width", [1280, 390])
def test_rotation_preserves_answers_and_child_controls(
    page: Page, browser_contract: BrowserContract, output_path: str, width: int
) -> None:
    session = contextmanager(chat_session_handle)
    with (
        session(page, browser_contract, session_id="before") as old,
        session(page, browser_contract, session_id="after") as new,
    ):
        shots = Path(output_path)
        shots.mkdir(parents=True, exist_ok=True)
        rotated = False

        def lineage(request: Request) -> dict[str, object]:
            url = urlparse(request.url)
            newer = parse_qs(url.query).get("direction") == ["newer"]
            ids = [url.path.split("/")[-2]] if newer else []
            if rotated and ids == [old.session_id]:
                ids.insert(0, new.session_id)
            return {
                "segments": [
                    {
                        "id": sid,
                        "created_at": 1_704_067_200,
                        "updated_at": 1_704_067_300,
                        "edge_committed_at": 1_704_067_300
                        if rotated and sid == old.session_id
                        else None,
                        "pinned": False,
                        "tier": "hot",
                        "handover": None,
                    }
                    for sid in ids
                ],
                "older_cursor": None,
                "newer_cursor": None,
                "boundary": None,
                "older_boundary": None,
            }

        for chat, title in [(old, "Initial review"), (new, "Review continued")]:
            browser_contract.json(f"/v1/sessions/{chat.session_id}/lineage", lineage)
            chat.update_session(title=title)
            chat.set_items([message_item(chat.session_id, "assistant", title, response_id=title)])
        browser_contract.json(
            "/v1/sessions",
            lambda _: list_payload([old.session_snapshot(), new.session_snapshot()]),
        )
        browser_contract.json(
            "/health",
            {
                "sessions": {
                    chat.session_id: {"runner_online": True, "host_online": True}
                    for chat in (old, new)
                }
            },
        )
        prompt = "Which stations should we include?"
        params = {
            "mode": "form",
            "message": prompt,
            "phase": "async_question",
            "policy_name": "claude_async_question",
            "async_kind": "question",
            "ask_user_question": {
                "questions": [{"question": prompt, "options": [{"label": "All stations"}]}]
            },
        }
        card = {"elicitation_id": "stations", "params": params}
        mirror = {
            "elicitation_id": "child-review",
            "params": {
                "mode": "form",
                "message": "Run the station checks?",
                "phase": "pre_tool_use",
                "policy_name": "claude_native_permission",
                "target_session_id": "child",
                "source": {"session_id": "child", "label": "Station checks"},
                "requestedSchema": {},
            },
        }
        old.update_session(pending_elicitations=[mirror, card], pending_elicitations_count=2)
        open_live(page, old, {"width": width, "height": 844})
        composer = page.get_by_label("Message the agent")
        answer = page.get_by_role("textbox", name="Custom answer")
        composer.fill("Check the rainfall totals before publishing")
        answer.fill("North and east stations only")
        page.screenshot(path=shots / f"before-{width}.png")

        carried = {
            "elicitation_id": "stations-next",
            "params": {**params, "interaction_id": "stations"},
        }
        old.update_session(pending_elicitations=[mirror], pending_elicitations_count=1)
        new.update_session(pending_elicitations=[mirror, carried], pending_elicitations_count=2)
        old.emit(
            {
                "event": "response.elicitation_resolved",
                "data": {"elicitation_id": "stations", "reason": "carried"},
            }
        )
        rotated = True
        old.emit(
            {
                "event": "session.superseded",
                "data": {
                    "conversation_id": old.session_id,
                    "target_conversation_id": new.session_id,
                    "reason": "clear",
                },
            }
        )
        new.wait_for_stream(timeout=20)
        for state in ("carried", "reloaded"):
            if state == "reloaded":
                page.reload()
                new.wait_for_stream(timeout=20)
            expect(page.locator('[data-elicitation-id="stations-next"]').first).to_be_visible()
            expect(answer).to_have_value("North and east stations only")
            expect(composer).to_have_value("Check the rainfall totals before publishing")
            assert page.url == old.url
            page.screenshot(path=shots / f"{state}-{width}.png")

        new.emit(
            {
                "event": "response.elicitation_resolved",
                "data": {
                    "elicitation_id": "stations-next",
                    "action": "accept",
                },
            }
        )
        approve = page.get_by_role("button", name="Approve", exact=True)
        expect(approve).to_have_count(1)
        expect(approve).to_be_enabled()
        approve.scroll_into_view_if_needed()
        page.screenshot(path=shots / f"approval-{width}.png")
        new.emit(
            {
                "event": "response.elicitation_resolved",
                "data": {
                    "elicitation_id": "child-review",
                    "target_session_id": "child",
                    "action": "accept",
                },
            }
        )
        expect(approve).to_have_count(0)
        page.screenshot(path=shots / f"resolved-{width}.png")
