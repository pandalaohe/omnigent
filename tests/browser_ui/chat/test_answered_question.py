"""An answered detached question stays readable at its original place in chat."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    message_item,
    tool_call_items,
)


@pytest.mark.parametrize(
    "width",
    [
        1280,
        pytest.param(390, marks=pytest.mark.browser_context_args(has_touch=True, is_mobile=True)),
    ],
)
def test_answered_question_history(
    page: Page, chat_session_contract: ChatSessionContract, output_path: str, width: int
) -> None:
    chat = chat_session_contract
    chat.harness = "claude-native"
    page.set_viewport_size({"width": width, "height": 844})
    output = Path(output_path)
    output.mkdir(parents=True, exist_ok=True)
    card_id = "elicit_abcdef0123456789abcdef0123456789"
    question = "Which platforms?"
    note = "Anything else?"
    context = "Select the platforms to test before publishing."
    questions = [
        {
            "header": "Platforms",
            "question": question,
            "multiSelect": True,
            "options": [
                {"label": "Desktop", "description": "Wide layout"},
                {"label": "Tablet"},
                {"label": "Phone"},
            ],
        },
        {"question": note},
    ]
    text = "Check dark mode.\nInclude touch input."
    posted: list[dict[str, Any]] = []
    history = tool_call_items(
        "check-platforms",
        "mcp__omnigent__ask_user_async",
        {"questions": questions, "context": context},
        "Question card #qabcdef posted; the answer will arrive later as a new user message. "
        "Continue your work.",
        response_id="review",
    )

    def resolve(request: Request) -> dict[str, bool]:
        verdict = request.post_data_json
        posted.append(verdict)
        answers = verdict["content"]
        receipt = "[System: Question answered]\n" + json.dumps(
            {
                "elicitation_id": card_id,
                "action": "accept",
                "answers": [
                    {"question": question, "answer": "; ".join(answers[question])},
                    {"question": note, "answer": answers[note]},
                ],
            }
        )
        item = message_item("receipt", "user", receipt, response_id="answer")
        item["user_authored"] = True
        chat.set_items([item, *reversed(history)])
        chat.emit(
            {
                "event": "session.input.consumed",
                "data": {
                    "type": "session.input.consumed",
                    "data": {
                        "item_id": item["id"],
                        "type": "message",
                        "data": {
                            "role": "user",
                            "user_authored": True,
                            "content": item["content"],
                        },
                    },
                },
            }
        )
        chat.emit(
            {
                "event": "response.elicitation_resolved",
                "data": {"elicitation_id": card_id, "action": "accept"},
            }
        )
        return {"queued": True}

    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/elicitations/{card_id}/resolve", resolve, method="POST"
    )
    page.goto(chat.url)
    chat.wait_for_stream()
    chat.emit(
        {
            "event": "response.elicitation_request",
            "data": {
                "elicitation_id": card_id,
                "params": {
                    "mode": "form",
                    "message": "Claude has questions",
                    "phase": "async_question",
                    "policy_name": "claude_async_question",
                    "async_kind": "question",
                    "context": context,
                    "ask_user_question": {"questions": questions},
                },
            },
        }
    )
    pending = page.get_by_test_id("bottom-elicitation")
    pending.get_by_text("Desktop", exact=True).click()
    pending.get_by_text("Phone", exact=True).click()
    pending.get_by_role("button", name="Next question").click()
    pending.get_by_role("textbox", name="Custom answer").fill(text)
    pending.get_by_test_id("ask-user-question-submit").click()
    expect(pending).to_have_count(0)
    card = page.get_by_test_id("answered-question")
    toggle = card.get_by_role("button", name="Which platforms?", exact=False)

    def swipe(distance: int) -> None:
        section = card.locator("section")
        section.scroll_into_view_if_needed()
        box = section.bounding_box()
        assert box
        cdp = page.context.new_cdp_session(page)
        x, y = box["x"] + box["width"] / 2, box["y"] + 24
        for step in range(4):
            cdp.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchStart" if step == 0 else "touchMove",
                    "touchPoints": [{"x": x + distance * step / 3, "y": y}],
                },
            )
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        cdp.detach()

    for stage in ("live", "reconnected", "reloaded"):
        if stage == "reconnected":
            chat.stream.disconnect()
            chat.wait_for_stream()
        elif stage == "reloaded":
            page.reload()
            chat.wait_for_stream()
        expect(page.locator('[data-system-kind="question_answer"]')).to_have_count(1)
        page.screenshot(path=str(output / f"collapsed-{stage}-{width}.png"))
        expect(card).to_have_count(1)
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(card.get_by_text(context)).to_have_count(0)
        if width == 390:
            toggle.tap()
        else:
            toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(card).to_contain_text(context)
        expect(card).to_contain_text("Wide layout")
        expect(card).to_contain_text("Tablet")
        expect(card).to_contain_text("Desktop; Phone")
        expect(card).to_contain_text("1 / 2")
        expect(card).not_to_contain_text(note)
        if width == 390 and stage == "live":
            swipe(-120)
        elif width == 390:
            card.get_by_role("button", name="Next question").tap()
        else:
            toggle.press("ArrowRight")
        expect(card).to_contain_text("2 / 2")
        expect(card).not_to_contain_text("Desktop; Phone")
        expect(card).to_contain_text(note)
        expect(card).to_contain_text(text)
        expect(card.locator("input, textarea, form")).to_have_count(0)
        assert card.evaluate("el => el.scrollWidth <= el.clientWidth")
        card.screenshot(path=str(output / f"expanded-{stage}-{width}.png"))
        if width == 390 and stage == "live":
            swipe(120)
            expect(page.locator('aside[aria-label="Conversations"]')).to_have_attribute(
                "data-collapsed", "true"
            )
        else:
            card.get_by_role("button", name="Previous question").click()
        expect(card).to_contain_text("Desktop; Phone")
        toggle.press("Space")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(pending).to_have_count(0)
    assert posted == [
        {"action": "accept", "content": {question: ["Desktop", "Phone"], note: text}}
    ]


def test_answer_received_during_disconnect(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    chat = chat_session_contract
    chat.harness = "claude-native"
    card_id = "elicit_ab123400000000000000000000000000"
    question = "Which release?"
    questions = [{"question": question, "options": [{"label": "Stable"}, {"label": "Preview"}]}]
    event = {
        "elicitation_id": card_id,
        "params": {
            "mode": "form",
            "message": "Claude has questions",
            "phase": "async_question",
            "policy_name": "claude_async_question",
            "async_kind": "question",
            "ask_user_question": {"questions": questions},
        },
    }
    history = tool_call_items(
        "release",
        "ask_user_async",
        {"questions": questions},
        "Question card #qab1234 posted; the answer will arrive later as a new user message. "
        "Continue your work.",
        response_id="review",
    )
    chat.set_items(list(reversed(history)))
    chat.update_session(pending_elicitations=[event])
    page.goto(chat.url)
    chat.wait_for_stream()
    pending = page.get_by_test_id("bottom-elicitation")
    expect(pending).to_be_visible()
    receipt = message_item(
        "receipt",
        "user",
        "[System: Question answered]\n"
        + json.dumps(
            {
                "elicitation_id": card_id,
                "action": "accept",
                "answers": [{"question": question, "answer": "Preview"}],
            }
        ),
        response_id="answer",
    )
    receipt["user_authored"] = True
    chat.set_items([receipt, *reversed(history)])
    chat.update_session(pending_elicitations=[])
    chat.stream.disconnect()
    chat.wait_for_stream()
    card = page.get_by_test_id("answered-question")
    expect(card).to_have_count(1)
    expect(pending).to_have_count(0)
    expect(page.get_by_test_id("approval-card")).to_have_count(0)
    card.get_by_role("button").click()
    expect(card.get_by_text("Preview", exact=True)).to_have_count(2)

    # A message that looks like a receipt must never override a pending server snapshot.
    chat.update_session(pending_elicitations=[event])
    page.reload()
    chat.wait_for_stream()
    expect(pending).to_be_visible()
    expect(card).to_have_count(0)

    # Another tab's verdict carries no values. Competing message text must
    # not supply a choice to the live card, even under the same id.
    conflict = json.dumps(
        {
            "elicitation_id": card_id,
            "action": "accept",
            "answers": [{"question": question, "answer": "Unrelated text"}],
        }
    )
    chat.emit(
        {
            "event": "session.input.consumed",
            "data": {
                "type": "session.input.consumed",
                "data": {
                    "item_id": "conflicting-record",
                    "type": "message",
                    "data": {
                        "role": "user",
                        "user_authored": True,
                        "content": [
                            {
                                "type": "input_text",
                                "text": "[System: Question answered]\n" + conflict,
                            }
                        ],
                    },
                },
            },
        }
    )
    expect(page.locator('[data-system-kind="question_answer"]')).to_have_count(2)
    chat.emit(
        {
            "event": "response.elicitation_resolved",
            "data": {"elicitation_id": card_id, "action": "accept"},
        }
    )
    expect(pending).to_have_count(0)
    card.get_by_role("button").click()
    expect(card).to_contain_text("Answer details unavailable")
    expect(card).not_to_contain_text("Unrelated text")


def test_repeated_question_receipt(page: Page, chat_session_contract: ChatSessionContract) -> None:
    chat = chat_session_contract
    chat.harness = "claude-native"
    history = tool_call_items(
        "repeated",
        "ask_user_async",
        {"questions": [{"question": "Same?", "header": h} for h in ("First", "Second")]},
        "Question card #qabcdef posted; the answer will arrive later as a new user message.",
        response_id="review",
    )
    receipt = message_item(
        "receipt",
        "user",
        "[System: Question answered]\n"
        + json.dumps(
            {
                "elicitation_id": "elicit_abcdef0123456789abcdef0123456789",
                "action": "accept",
                "answers": [{"question": "Same?", "answer": a} for a in ("One", "Two")],
            }
        ),
        response_id="answer",
    )
    receipt["user_authored"] = True
    chat.set_items([receipt, *reversed(history)])
    page.goto(chat.url)
    chat.wait_for_stream()
    card = page.get_by_test_id("answered-question")
    card.get_by_role("button", name="Same?").click()
    expect(card).to_contain_text("First")
    expect(card).to_contain_text("One")
    expect(card).not_to_contain_text("Two")
    card.get_by_role("button", name="Next question").click()
    expect(card).to_contain_text("Second")
    expect(card).to_contain_text("Two")
    expect(card).not_to_contain_text("One")
