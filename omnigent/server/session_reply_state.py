"""Heuristics for the last visible assistant reply of a settled turn."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

type ReplyState = Literal["needs_reply", "background_running", "done_for_review", "unknown"]

REPLY_STATE_LABEL = "omnigent.reply_state"
REPLY_STATE_TURN_LABEL = REPLY_STATE_LABEL + ".turn_id"

_CODE_BLOCK = re.compile(r"(?ms)^\s*(````*|~~~~*)[^\n]*\n.*?(?:^\s*\1[ \t]*$|\Z)")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_QUESTION = re.compile(r"[?？][?!？！*\s]*$", re.MULTILINE)
_OPTIONS = re.compile(r"(?m)^\s*(?:[-*]\s+)?(?:\*\*)?([A-Z])[.)、：:]\s*\S")
_NAMED_OPTIONS = re.compile(
    r"(?im)^\s*(?:[-*]\s+)?(?:\*\*)?(?:option|choice|选项|選項|方案)\s*([a-z0-9]+)"
    r"(?:\*\*)?\s*[.)、：:\u2013\u2014-]\s*\S"
)
_ASK = re.compile(
    r"\b(?:please\s+(?:reply|respond|confirm|choose|pick|select|approve)|"
    r"(?:could|would|can) you\s+(?:reply|respond|confirm|choose|pick|select|approve)|"
    r"let me know\s+(?:if|which|whether|what|how)|"
    r"which (?:option|one)\s+(?:do|would|should)|"
    r"(?:waiting|wait) for your (?:reply|response|confirmation|decision|approval))\b"
    r"|(?:请|請)\s*(?:回复|回覆|回答|确认|確認|选择|選擇|批准|告诉我|告訴我)"
    r"|(?:等|等待)(?:你|您)(?:回复|回覆|确认|確認|决定|決定|选择|選擇)"
    r"|(?:回复|回覆)\s*[「『“]",
    re.IGNORECASE,
)
_BACKGROUND = re.compile(
    r"\b(?:running|still working|continuing|in progress)\s+in the background\b"
    r"|\b(?:background (?:job|task|check|run|process|build|worker)s?)\b"
    r"[^.\n]{0,35}\b(?:still running|is running|are running|in progress)\b"
    r"|\b(?:will|i['’]ll)\s+(?:resume|continue|report back)\s+(?:when|once|after)\b"
    r"|(?:后台|後台)[^。！\n]{0,24}(?:正在|仍在|还在|還在|运行中|執行中)"
    r"|(?:在|转入|轉入)(?:后台|後台)(?:运行|執行|继续|繼續)"
    r"|(?:正在|仍在|还在|還在)[^。！\n]{0,16}(?:后台|後台)"
    r"|(?:完成|结束|結束)后(?:会|會|将|將)?(?:自动|自動)?(?:继续|繼續)"
    r"|(?:完成|结束|結束)後(?:會|將)?(?:自動)?繼續",
    re.IGNORECASE,
)
_DONE = re.compile(
    r"(?:^|[.!\n])\s*[*# -]*(?:done|finished|completed|implemented|fixed|shipped)\b"
    r"|\b(?:all (?:checks|tests) pass(?:ed)?|ready for (?:your )?review|"
    r"i(?: have|['’]ve)? (?:finished|completed|fixed|implemented)|"
    r"(?:is|are|has been|have been) (?:done|complete|completed|finished|fixed|implemented))\b"
    r"|(?:已经|已經|已)(?:完成|修复|修復|实现|實作|提交|合并|合併)"
    r"|(?:测试|測試|检查|檢查)(?:已|全部|均|都)*(?:通过|通過)"
    r"|(?:^|[。！\n])\s*[*# -]*(?:完成了|已完成|搞定)",
    re.IGNORECASE,
)


def classify_reply_state(last_message: str) -> ReplyState:
    """Use visible prose, giving explicit requests priority over status wording."""
    prose = _INLINE_CODE.sub("", _CODE_BLOCK.sub("", last_message))
    prose = "\n".join(line for line in prose.splitlines() if not line.lstrip().startswith(">"))
    if (
        _QUESTION.search(prose)
        or _ASK.search(prose)
        or len(set(_OPTIONS.findall(prose))) >= 2
        or len(set(_NAMED_OPTIONS.findall(prose.casefold()))) >= 2
    ):
        return "needs_reply"
    if _BACKGROUND.search(prose):
        return "background_running"
    if _DONE.search(prose):
        return "done_for_review"
    return "unknown"


def stored_reply_state(labels: Mapping[str, str]) -> ReplyState | None:
    """Ignore incomplete or unrecognized label values."""
    state = labels.get(REPLY_STATE_LABEL)
    if labels.get(REPLY_STATE_TURN_LABEL) and state in (
        "needs_reply",
        "background_running",
        "done_for_review",
        "unknown",
    ):
        return state
    return None
