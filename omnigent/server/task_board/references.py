"""References shared by task-board relations and attention records."""

from dataclasses import dataclass

from omnigent.server.task_board.models import SOURCE_ID_RE, ReportError
from omnigent.util.uuid import normalize_uuid


@dataclass(frozen=True)
class ItemRef:
    source_id: str
    uid: str


@dataclass(frozen=True)
class SessionRef:
    session_id: str


@dataclass(frozen=True)
class BareUid:
    uid: str


def parse_ref(text: str) -> ItemRef | SessionRef | BareUid:
    if not text or len(text) > 320:
        raise ReportError("bad_value", "ref", "Reference must contain 1–320 characters")
    if text.startswith("session:"):
        session_id = text.removeprefix("session:")
        if not session_id or len(session_id) > 128:
            raise ReportError("bad_value", "ref", "Invalid session reference")
        return SessionRef(normalize_uuid(session_id) or session_id)
    source, separator, uid = text.partition("/")
    if separator and uid and len(uid) <= 255 and SOURCE_ID_RE.fullmatch(source):
        return ItemRef(source, uid)
    if len(text) > 255:
        raise ReportError("bad_value", "ref", "UID exceeds the length limit")
    return BareUid(text)
