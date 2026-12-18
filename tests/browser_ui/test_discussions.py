"""Run the real discussion route with the browser chat contract at both shell widths."""

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui._layout_helpers import assert_layout
from tests.browser_ui.chat._geometry_helpers import open_live
from tests.browser_ui.chat.conftest import chat_session_contract as chat_session_contract
from tests.browser_ui.chat.session_contract import ChatSessionContract


@pytest.mark.parametrize("width", [1440, 390])
def test_discussion_flow(
    page: Page, chat_session_contract: ChatSessionContract, output_path: str, width: int
) -> None:
    chat = chat_session_contract
    chat.update_session(
        title="会话搜索改版", labels={"omnigent.discussion_focus": "active@search@2"}
    )
    chat.seed_transcript(1)
    chat.contract.json(
        "/v1/info",
        {"single_user": True, "sharing_mode": "off", "features": {"discussions": True}},
    )
    point = {"id": "P1", "text": "离线时保留前端过滤", "agreed": True, "cites": ["E1"]}
    record: dict[str, Any] = {
        "id": "search",
        "starting_session_id": chat.session_id,
        "question": "会话搜索要不要从前端过滤改成服务器端全文索引？",
        "status": "asking",
        "round": 2,
        "max_rounds": 2,
        "clock_checkpoint_s": 243,
        "max_time_s": 600,
        "read_only": False,
        "settings": {"at_limit": "ask"},
        "decision_version": 2,
        "decision": {
            "points": [point],
            "objections": [{"id": "O1", "text": "索引体积可能过大", "by": "C", "status": "open"}],
        },
        "seats": [
            {
                "letter": letter,
                "role": "moderator" if letter == "A" else "member",
                "session_id": chat.session_id if letter == "A" else letter,
                "state": "done",
            }
            for letter in "ABC"
        ],
        "contributions": [
            {
                "id": letter,
                "seat_letter": letter,
                "round": number,
                "stance": stance,
                "text": text,
                "cites": ["E1"] if letter == "B" else [],
                "created_at": 1704067200000,
            }
            for letter, number, stance, text in [
                ("A", 1, "propose", "先对比本地过滤和服务器检索的性能，再决定离线策略。"),
                ("B", 2, "agree", "索引检索更快，建议后台重建，平时只做增量写入。"),
                ("C", 2, "object", "离线回退到前端过滤。索引体积会增加多少？"),
            ]
        ],
        "evidence": [
            {
                "id": "E1",
                "by_seat": "B",
                "title": "会话搜索延迟",
                "round": 2,
                "authorized": True,
                "excerpt": "两万条会话，前端过滤中位耗时 180 ms，全文检索 6 ms。",
                "source": "搜索性能对照",
            }
        ],
        "open_ask": {
            "ask_id": "ask-1",
            "hit_limits": ["rounds"],
            "options": [
                {"choice": "extend_rounds", "label": "+1 round"},
                {"choice": "custom", "label": "Custom amount"},
                {"choice": "wrap_up", "label": "Wrap up"},
            ],
        },
    }
    posts = []

    def answer(request: Request) -> dict[str, str]:
        body = request.post_data_json
        posts.append(body)
        if body["action"] == "answer_ask":
            record.update(status="running", max_rounds=4, round=3, open_ask=None)
        if body["action"] == "end":
            record.update(
                status="adjourned",
                read_only=True,
                summary={
                    "settled_points": [point],
                    "open_objections": record["decision"]["objections"],
                },
            )
        return {"status": record["status"]}

    chat.contract.json(f"/v1/sessions/{chat.session_id}/discussions", {"items": [record]})
    chat.contract.json("/v1/discussions/search", record)
    chat.contract.json("/v1/discussions/search/actions", answer, method="POST")
    open_live(page, chat, {"width": width, "height": 844})
    out = Path(output_path)
    expect(page.get_by_text("正在参加讨论", exact=True)).to_be_visible()
    page.get_by_role("link", name="查看讨论").click(trial=True)
    page.screenshot(path=out / f"held-{width}.png")
    shell = page.locator(".app-shell")
    if shell.get_attribute("data-sidebar-open") != "true":
        page.get_by_role("button", name="Open sidebar", exact=True).click()
    row = page.get_by_role("link", name="讨论 · 会话搜索")
    expect(row).to_be_visible()
    row.click()
    view = page.get_by_role("region", name="讨论", exact=True)
    view.get_by_role("link", name="返回会话").click(trial=True)
    view.get_by_role("button", name="散会", exact=True).click(trial=True)
    view.get_by_role("button", name="自定义").click()
    view.get_by_role("spinbutton").first.fill("2")
    page.screenshot(path=out / f"ask-{width}.png")
    assert_layout(view, "discussion-ask", out)
    view.get_by_role("button", name="确认追加").click()
    expect(view.get_by_text("第 3/4 轮", exact=True)).to_be_visible()
    assert posts == [
        {"action": "answer_ask", "ask_id": "ask-1", "choice": "custom", "rounds": 2, "minutes": 0}
    ]
    view.get_by_role("button", name="B", exact=True).click()
    view.get_by_label("插话", exact=True).fill("请补充索引体积数据")
    view.get_by_role("button", name="发送插话").click()
    expect(view.get_by_text("已提交给B")).to_be_visible()
    assert posts[-1] == {"action": "interject", "target": "B", "text": "请补充索引体积数据"}
    view.get_by_role("button", name="E1").first.click()
    expect(view.get_by_text("会话搜索延迟", exact=False)).to_be_visible()
    page.screenshot(path=out / f"record-{width}.png")
    assert_layout(view, "discussion-record", out)
    if width == 390:
        view.get_by_role("button", name="发言", exact=True).click()
    view.get_by_role("button", name="散会", exact=True).click()
    view.get_by_role("button", name="确认散会").click()
    expect(view.get_by_text("讨论已散会 · 只读")).to_be_visible()
    expect(view.get_by_role("textbox")).to_have_count(0)
    expect(view.get_by_role("region", name="讨论总结")).to_be_visible()
    page.screenshot(path=out / f"summary-{width}.png")
    assert_layout(view, "discussion-summary", out)


@pytest.mark.parametrize("width", [1440, 390])
def test_create_discussion_and_read_seat(
    page: Page, chat_session_contract: ChatSessionContract, output_path: str, width: int
) -> None:
    chat = chat_session_contract
    chat.update_session(title="会话搜索改版")
    chat.seed_transcript(1)
    chat.contract.json(
        "/v1/info",
        {"single_user": True, "sharing_mode": "off", "features": {"discussions": True}},
    )
    out = Path(output_path)
    question = "会话搜索要不要从前端过滤改成服务器端全文索引？"
    record: dict[str, Any] = {
        "id": "index",
        "starting_session_id": chat.session_id,
        "question": question,
        "status": "running",
        "round": 1,
        "max_rounds": 5,
        "clock_checkpoint_s": 52,
        "max_time_s": 600,
        "read_only": False,
        "settings": {"at_limit": "cut"},
        "decision_version": 1,
        "decision": {},
        "seats": [
            {
                "letter": name,
                "role": "moderator" if name == "A" else "member",
                "session_id": sid,
                "state": "ready",
            }
            for name, sid in zip("ABC", [chat.session_id, "review", "mobile"], strict=True)
        ],
        "contributions": [
            {
                "id": "one",
                "round": 1,
                "seat_letter": "B",
                "stance": "propose",
                "text": "先测两万条会话的本地检索延迟，再核对离线行为。",
                "created_at": 1704067200000,
                "cites": ["E1"],
            }
        ],
        "pending_approvals": [
            {
                "seat_letter": "B",
                "seat_title": "搜索性能排查",
                "seat_session_id": "review",
                "elicitation_id": "check",
                "event": {
                    "elicitation_id": "check",
                    "params": {
                        "phase": "tool_call",
                        "message": "运行索引对照测试？",
                        "content_preview": "pnpm test search",
                        "allow_auto_mode": True,
                    },
                },
            }
        ],
        "evidence": [
            {
                "id": "E1",
                "title": "搜索延迟基线",
                "round": 1,
                "by_seat": "B",
                "source": "本地对照测试",
                "excerpt": "本地过滤中位耗时 180 ms。",
                "authorized": True,
                "redacted": True,
            }
        ],
    }
    requests = []

    def create(request: Request) -> dict[str, Any]:
        requests.append(request.post_data_json)
        return record

    def resolve(request: Request) -> dict[str, bool]:
        requests.append(request.post_data_json)
        record["pending_approvals"] = []
        return {"queued": False}

    chat.contract.json(f"/v1/sessions/{chat.session_id}/discussions", {"items": []})
    chat.contract.json("/v1/discussions", create, method="POST")
    chat.contract.json("/v1/discussions/index", record)
    chat.contract.json("/v1/sessions/review/elicitations/check/resolve", resolve, method="POST")
    chat.contract.json(
        "/v1/discussions/index/evidence/1/full",
        {
            "id": "E1",
            "redacted": True,
            "full_text": (
                "样本量 20,000 条会话\n本地过滤中位耗时 180 ms\n"
                "全文检索中位耗时 6 ms\n原始查询 [REDACTED]"
            ),
        },
    )
    open_live(page, chat, {"width": width, "height": 844})
    page.get_by_test_id("header-conversation-actions").click()
    page.get_by_role("menuitem", name="发起讨论").click()
    dialog = page.get_by_role("dialog", name="发起讨论")
    dialog.get_by_label("问题", exact=True).fill(question)
    dialog.get_by_label("C 主持").click(trial=True)
    page.screenshot(path=out / f"setup-{width}.png")
    assert_layout(dialog, "discussion-setup", out)
    dialog.get_by_label("移出席位 C").click()
    dialog.get_by_text("添加席位（已有会话或新开）").click()
    dialog.get_by_text("当场新开一个席位").click()
    dialog.get_by_label("工作区", exact=True).fill("/opt/work/mobile")
    dialog.get_by_text("加入这个新席位").scroll_into_view_if_needed()
    page.screenshot(path=out / f"new-seat-{width}.png")
    dialog.get_by_text("加入这个新席位").click()
    dialog.get_by_label("减少席位上限").click()
    dialog.get_by_label("到上限时").select_option("cut")
    dialog.get_by_text("连续两轮没有新进展").scroll_into_view_if_needed()
    page.screenshot(path=out / f"limits-{width}.png")
    dialog.get_by_text("开始讨论").click()
    view = page.get_by_role("region", name="讨论", exact=True)
    expect(view.get_by_text("Seat B · 搜索性能排查")).to_be_visible()
    assert requests[0]["settings"]["max_seats"] == 5
    assert requests[0]["settings"]["at_limit"] == "cut"
    assert requests[0]["seats"][2]["create"]["workspace"] == "/opt/work/mobile"
    page.screenshot(path=out / f"approval-{width}.png")
    assert_layout(view, "discussion-approval", out)
    view.get_by_role("button", name="Approve", exact=True).click()
    expect(view.get_by_text("Seat B · 搜索性能排查")).to_have_count(0)
    assert requests[-1] == {"action": "accept"}
    view.get_by_role("button", name="E1", exact=True).click()
    view.get_by_text("查看全文").click()
    evidence = page.get_by_role("dialog", name="E1 · 搜索延迟基线")
    expect(evidence.get_by_text("已脱敏")).to_be_visible()
    expect(evidence.get_by_text("原始查询", exact=False)).to_be_visible()
    page.screenshot(path=out / f"evidence-{width}.png")
    assert_layout(evidence, "discussion-evidence", out)
    page.keyboard.press("Escape")
    expect(evidence).to_have_count(0)
    record.update(status="adjourned", read_only=True)
    chat.contract.json(
        "/v1/sessions/review",
        {
            **chat.session_snapshot(),
            "id": "review",
            "archived": True,
            "title": "搜索性能排查",
            "labels": {"omnigent.discussion_seat": "index"},
        },
    )
    chat.contract.json("/v1/sessions/review/discussions", {"items": []})
    chat.contract.json("/v1/sessions/review/items", {"data": [], "has_more": False})
    page.goto(f"{chat.base_url}/archive/review")
    link = page.get_by_role("link", name="参与讨论 · " + question)
    expect(link).to_be_visible()
    page.screenshot(path=out / f"archive-{width}.png")
    link.click()
    expect(page.get_by_text("讨论已散会 · 只读")).to_be_visible()
