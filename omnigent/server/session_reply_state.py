"""Heuristics for the last visible assistant reply of a settled turn."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

type ReplyState = Literal["needs_reply", "background_running", "done_for_review", "unknown"]

REPLY_STATE_LABEL = "omnigent.reply_state"
REPLY_STATE_TURN_LABEL = REPLY_STATE_LABEL + ".turn_id"
REPLY_STATE_GENERATION_LABEL = REPLY_STATE_LABEL + ".generation"
REPLY_STATE_RESPONSE_LABEL = REPLY_STATE_LABEL + ".response_id"
REPLY_STATE_PENDING_LABEL = REPLY_STATE_LABEL + ".pending_turn"
REPLY_STATE_FINAL_SOURCE_LABEL = REPLY_STATE_LABEL + ".final_source_id"
REPLY_STATE_KEYS = frozenset(
    (
        REPLY_STATE_LABEL,
        REPLY_STATE_TURN_LABEL,
        REPLY_STATE_GENERATION_LABEL,
        REPLY_STATE_RESPONSE_LABEL,
        REPLY_STATE_PENDING_LABEL,
        REPLY_STATE_FINAL_SOURCE_LABEL,
        REPLY_STATE_LABEL + ".pending_after_item",
    )
)

_CODE_BLOCK = re.compile(r"(?ms)^\s*(````*|~~~~*)[^\n]*\n.*?(?:^\s*\1[ \t]*$|\Z)")
_INLINE_CODE = re.compile(r"(?s)(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
_QUOTED = re.compile(r""""[^"\n]*"|(?<!\w)'[^'\n]*'(?!\w)|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』""")
_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!。！])\s*")
_OPTION_LINE = re.compile(
    r"(?i)^(?:[-*]\s+)?\**(?:(?:option|choice|选项|選項|方案)\s*)?[A-Z0-9][.)、：:]"
)
_DIRECT_QUESTION = re.compile(
    r"\b(?:you|your|(?:should|shall|may|can) (?:i|we)|does (?:that|this) work)\b"
    r"|(?:你|您|[要需]不[要需]|[要需](?:继续|繼續|我)|(?:是否|可否|能否)(?:继续|繼續|确认|確認))"
    r"|(?:继续|繼續|可以|行|好|对|對|吗|嗎|么|麼)[？?]$",
    re.IGNORECASE,
)
_ASK = re.compile(
    r"\b(?:please\s+(?:reply|respond|confirm|choose|pick|select|approve)|"
    r"(?:choose|pick|select) (?:one|an option|between)\b|"
    r"(?:could|would|can) you\s+(?:reply|respond|confirm|choose|pick|select|approve)|"
    r"let me know\s+(?:if|which|whether|what|how)|"
    r"which (?:option|one)\s+(?:do|would|should)|"
    r"(?:waiting|wait) for your (?:reply|response|confirmation|decision|approval))\b"
    r"|(?:请|請)\s*(?:回复|回覆|回答|确认|確認|选|選|批准|告诉我|告訴我)"
    r"|(?:等|等待)(?:你|您)(?:回复|回覆|确认|確認|决定|決定|选择|選擇)"
    r"|(?:^|(?<=[.!?。！？]))[ \t]*(?:[-*][ \t]+)?\**(?:回复|回覆)[ \t]*[「『“]",
    re.IGNORECASE | re.MULTILINE,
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
    r"(?:^|[.!\n])\s*[*# -]*(?:[A-Z][.)、：:]\s*)?"
    r"(?:done|finished|completed|implemented|fixed|shipped)\b"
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
    prose = _INLINE_CODE.sub(" ", _CODE_BLOCK.sub("", last_message))
    prose = "\n".join(line for line in prose.splitlines() if not line.lstrip().startswith(">"))
    requests = _QUOTED.sub(lambda match: match[0][0] + " ", prose)
    if _ASK.search(requests):
        return "needs_reply"
    lines = [line.strip() for line in requests.splitlines() if line.strip()]
    # A question followed by ordinary prose is often a section the reply
    # answers itself. A choice prompt may be followed by its options.
    while lines and _OPTION_LINE.match(lines[-1]):
        lines.pop()
    if lines and not lines[-1].startswith("#"):
        sentence = _SENTENCE_BOUNDARY.split(lines[-1].strip("*_"))[-1]
        if sentence.endswith(("?", "？")) and _DIRECT_QUESTION.search(sentence):
            return "needs_reply"
    if _BACKGROUND.search(prose):
        return "background_running"
    if _DONE.search(prose):
        return "done_for_review"
    return "unknown"


def reply_generation(labels: Mapping[str, str]) -> int:
    """Read the generation as a conversation item position."""
    prefix, _, value = labels.get(REPLY_STATE_GENERATION_LABEL, "").partition(":")
    return int(value) if prefix == "position" and value.isdecimal() and len(value) <= 20 else -1


def stored_reply_state(labels: Mapping[str, str]) -> ReplyState | None:
    """Ignore incomplete or unrecognized label values."""
    state = labels.get(REPLY_STATE_LABEL)
    if (
        reply_generation(labels) >= 0
        and labels.get(REPLY_STATE_TURN_LABEL)
        and state in ("needs_reply", "background_running", "done_for_review", "unknown")
    ):
        return state
    return None
