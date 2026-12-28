"""Entries in a session's journal, and the rules every write follows.

A session's journal is an append-only record of what its agent plans and how
the work goes. Each entry has a kind:

* ``plan``: the workflow graph the session follows. The newest one is the
  session's current plan; its version is its place among the session's plans.
* ``status``: where one plan step stands, ``started``, ``queued``, ``done``,
  ``needs_input`` (waiting for the user) or ``failed``. The newest status for a
  step is its current one.
* ``note``: Markdown the agent keeps for itself and for people, first line
  first.
* ``dispatch``, ``dispatch_result`` and ``plan_status``: written by Omnigent,
  not by agents.

The normalizers here check an entry's fields and return the content to store.
The journal store runs them on every append, so every write path applies them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.util.uuid import parse_uuid

JOURNAL_KINDS: tuple[str, ...] = (
    "status",
    "note",
    "dispatch",
    "dispatch_result",
    "plan",
    "plan_status",
)
# The kinds an agent writes through its tools; Omnigent writes the rest.
AGENT_KINDS: frozenset[str] = frozenset({"status", "note", "plan"})

STEP_STATUSES: tuple[str, ...] = ("started", "queued", "done", "needs_input", "failed")
# How the user takes up a wait: manually report an external action done, or reply in chat.
USER_ACTIONS: tuple[str, ...] = ("manual_receipt", "reply_only")
# A readable anchor to the persisted chat instruction a wait names.
MESSAGE_ID_MAX_CHARS = 128
# A wait ID is a journal entry ID: the needs_input status that opened the wait.
_WAIT_ID = re.compile(r"[0-9a-f]{32}")
# A step ID is short and stable, e.g. "propose"; it is stored in a column.
STEP_ID_MAX_CHARS = 64
_STEP_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
NOTE_BODY_MAX_BYTES = 4096
PLAN_MAX_STEPS = 100
PLAN_MAX_RAW_BYTES = 32 * 1024
# A plan's name says its goal in a few words, e.g. "Cut GET /orders p95 by 20%". A
# saved workflow's name, which a run's plan takes, is stored in a VARCHAR(80) column.
PLAN_NAME_MAX_CHARS = 80
# A workflow planning chat's proposal carries the description Save plan stores with it.
PLAN_DESCRIPTION_MAX_CHARS = 2000
PLAN_SOURCES: tuple[str, ...] = ("agent", "workflow")
# Linked session IDs attached to a plan step (manual relink / dispatch entries).
LINKED_SESSIONS_MAX = 16
LINKED_SESSION_ID_MAX = 128
# Automatic wait kinds carried on Omnigent-authored dispatch entries.
DISPATCH_WAIT_KINDS: tuple[str, ...] = ("session", "user_card", "timer", "peer_message")
DISPATCH_RESULT_OUTCOMES: tuple[str, ...] = ("fired", "cancelled")
WAIT_ID_MAX_CHARS = 128
_WAIT_ID_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# Names the write that appended an entry, e.g. "tool:<tool call ID>".
IDEMPOTENCY_KEY_MAX_CHARS = 128
# One page of a journal read; the agent's tool reads at most 100 entries at a time.
JOURNAL_PAGE_MAX = 1000
# A session's journal holds at most this many entries, run boundaries included.
JOURNAL_MAX_ENTRIES = 10_000


class InvalidJournalEntryError(ValueError):
    """An entry's fields fail validation; the message says which and why."""


class JournalEntryTooLargeError(InvalidJournalEntryError):
    """An entry is over a size limit: a kind's raw limit, or the stored-content limit.

    :param what: What is too large, e.g. ``"body"``.
    :param size: Its size, in bytes.
    :param limit: The limit, in bytes.
    """

    def __init__(self, what: str, size: int, limit: int) -> None:
        super().__init__(
            f"{what} is {size} bytes, over the {limit}-byte limit; write the detail to a "
            "file and reference it"
        )
        self.size = size
        self.limit = limit


class JournalFullError(InvalidJournalEntryError):
    """The session's journal already holds :data:`JOURNAL_MAX_ENTRIES` entries."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the session's journal holds at most {limit} entries")
        self.limit = limit


class StepNotReadyError(InvalidJournalEntryError):
    """A step can't take a status yet: steps it depends on aren't done.

    :param step: The step, e.g. ``"ls-video"``.
    :param waiting: The steps it depends on that aren't done, in plan order.
    """

    def __init__(self, step: str, waiting: list[str]) -> None:
        super().__init__(
            f"{step} waits on {', '.join(waiting)}, not done yet. Write done on each "
            "first, citing the step that covered it if another one did, or replan "
            "without it if it's no longer needed"
        )
        self.step = step
        self.waiting = waiting


@dataclass(frozen=True)
class JournalEntry:
    """One entry in a session's journal.

    :param id: Entry ID, a bare 32-character hex UUID.
    :param conversation_id: The session whose journal holds the entry.
    :param position: Its place in the journal: 0, 1, 2, …
    :param created_at: Unix epoch seconds when it was appended.
    :param kind: One of :data:`JOURNAL_KINDS`, e.g. ``"status"``.
    :param step: The plan step it is about, e.g. ``"propose"``, or ``None``.
    :param scheduled_task_run_id: The automation run the session was serving
        when it was appended, or ``None``.
    :param content: The kind's fields, e.g. ``{"status": "done", "text": "PR merged"}``.
    :param workflow_id: The saved workflow the entry was written under: set on
        the plan that starts a run of it, and on the statuses and notes written
        while that plan is current. ``None`` outside saved workflows.
    """

    id: str
    conversation_id: str
    position: int
    created_at: int
    kind: str
    step: str | None
    scheduled_task_run_id: str | None
    content: dict[str, Any]
    workflow_id: str | None = None


@dataclass(frozen=True)
class DroppedPlanStep:
    """An unfinished step from the previous plan omitted by a plan write.

    :param id: Step ID, e.g. ``"deploy"``.
    :param name: Step name from the previous plan.
    :param status: The step's status before the write: ``"not_started"`` or a
        non-``done`` member of :data:`STEP_STATUSES`.
    """

    id: str
    name: str
    status: str


@dataclass(frozen=True)
class JournalAppend:
    """The result of an append.

    :param entry: The entry now in the journal.
    :param created: ``False`` when an earlier attempt of the same write had
        already appended *entry*.
    :param cleared_todos: ``True`` when an explicit clear also dropped persisted
        native to-dos.
    :param dropped_unfinished_steps: Steps from the previous active plan omitted
        by a non-clear plan write whose current-run status wasn't ``done``.
    """

    entry: JournalEntry
    created: bool
    cleared_todos: bool = False
    dropped_unfinished_steps: tuple[DroppedPlanStep, ...] = ()


@dataclass(frozen=True)
class JournalPage:
    """One page of a session's journal, in the order requested.

    :param entries: The entries on this page.
    :param has_more: Whether more entries follow in the same order.
    """

    entries: list[JournalEntry]
    has_more: bool


@dataclass(frozen=True)
class WorkflowRunPage:
    """One page of a saved workflow's runs, newest first.

    :param plans: Each run's starting plan: the plan entry that named the workflow.
    :param next_cursor: Pass it back for the next page; ``None`` on the last one.
    """

    plans: list[JournalEntry]
    next_cursor: str | None


def _text(name: str, value: object) -> str:
    """Check *value* is valid Unicode text and return it."""
    if not isinstance(value, str):
        raise InvalidJournalEntryError(f"{name} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:  # e.g. an unpaired surrogate from raw JSON
        raise InvalidJournalEntryError(f"{name} must be valid Unicode text") from exc
    return value


def _line(name: str, value: object, max_chars: int | None = None) -> str:
    """Collapse a one-line value's whitespace, and bound its length given *max_chars*."""
    collapsed = " ".join(_text(name, value).split())
    if not collapsed:
        raise InvalidJournalEntryError(f"{name} must not be empty")
    if max_chars is not None and len(collapsed) > max_chars:
        raise InvalidJournalEntryError(f"{name} must be at most {max_chars} characters")
    return collapsed


def normalize_description(description: object) -> str:
    """Check a workflow's description and return it trimmed.

    :param description: Non-empty text of at most :data:`PLAN_DESCRIPTION_MAX_CHARS`
        characters; it may span lines.
    :raises InvalidJournalEntryError: If it is empty, too long or not text.
    """
    text = _text("description", description).strip()
    if not text:
        raise InvalidJournalEntryError("description must not be empty")
    if len(text) > PLAN_DESCRIPTION_MAX_CHARS:
        raise InvalidJournalEntryError(
            f"description must be at most {PLAN_DESCRIPTION_MAX_CHARS} characters"
        )
    return text


def normalize_step_id(step: object) -> str:
    """Check a step ID and return it.

    :param step: e.g. ``"propose"``: lowercase letters, digits, ``-`` and ``_``,
        starting with a letter or digit, at most :data:`STEP_ID_MAX_CHARS`.
    :raises InvalidJournalEntryError: If it doesn't match that form.
    """
    value = _text("step", step).strip()
    if not _STEP_ID.fullmatch(value):
        raise InvalidJournalEntryError(
            f"step must be a short ID like 'propose': lowercase letters, digits, '-' and "
            f"'_', starting with a letter or digit, at most {STEP_ID_MAX_CHARS} characters"
        )
    return value


_UNSET: Any = object()


def normalize_session_id(value: object, *, field: str = "session_id") -> str:
    """Check a linked session ID and return its canonical lowercase 32-hex UUID.

    :param value: Candidate session ID string (32-hex, dashed UUID, or ``conv_`` prefix).
    :param field: Field name for error messages.
    :raises InvalidJournalEntryError: If empty, non-string, oversized,
        contains control characters, or is not a valid session UUID.
    """
    text = _text(field, value).strip()
    if not text:
        raise InvalidJournalEntryError(f"{field} must not be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvalidJournalEntryError(f"{field} must not contain control characters")
    if len(text) > LINKED_SESSION_ID_MAX:
        raise InvalidJournalEntryError(
            f"{field} must be at most {LINKED_SESSION_ID_MAX} characters"
        )
    canonical = parse_uuid(text)
    if canonical is None:
        raise InvalidJournalEntryError(f"{field} must be a valid session ID")
    return canonical


def normalize_linked_sessions(raw: object) -> list[str]:
    """Validate and deduplicate ``linked_sessions`` while preserving order.

    An empty list is valid and clears manual links for the step.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        raise InvalidJournalEntryError("linked_sessions must be a list of session IDs")
    deduped = list(
        dict.fromkeys(normalize_session_id(item, field="linked_sessions") for item in raw)
    )
    if len(deduped) > LINKED_SESSIONS_MAX:
        raise InvalidJournalEntryError(
            f"linked_sessions may reference at most {LINKED_SESSIONS_MAX} sessions"
        )
    return deduped


def _wait_id_token(field: str, value: object) -> str:
    """Validate an opaque wait identifier (elicitation ID, qid, or timer ID)."""
    text = _text(field, value).strip()
    if not _WAIT_ID_TOKEN.fullmatch(text):
        raise InvalidJournalEntryError(
            f"{field} must be 1-{WAIT_ID_MAX_CHARS} characters of "
            "letters, digits, '_', '.', ':', or '-'"
        )
    return text


def normalize_dispatch(content: Mapping[str, Any]) -> dict[str, Any]:
    """Check an Omnigent ``dispatch`` entry for session, card, timer, or peer waits."""
    if "wait_kind" not in content:
        if set(content) != {"session_id"}:
            raise InvalidJournalEntryError("a dispatch entry has one field, session_id")
        return {"session_id": normalize_session_id(content.get("session_id"))}
    wait_kind = content.get("wait_kind")
    if wait_kind == "session":
        if set(content) != {"wait_kind", "session_id"}:
            raise InvalidJournalEntryError("a session dispatch entry has wait_kind and session_id")
        return {"session_id": normalize_session_id(content.get("session_id"))}
    if wait_kind == "user_card":
        if set(content) != {"wait_kind", "elicitation_id", "qid"}:
            raise InvalidJournalEntryError(
                "a user_card dispatch entry has wait_kind, elicitation_id, and qid"
            )
        return {
            "wait_kind": "user_card",
            "elicitation_id": _wait_id_token("elicitation_id", content.get("elicitation_id")),
            "qid": _wait_id_token("qid", content.get("qid")),
        }
    if wait_kind == "timer":
        if set(content) != {"wait_kind", "timer_id", "fire_at", "repeat", "durable"}:
            raise InvalidJournalEntryError(
                "a timer dispatch entry has wait_kind, timer_id, fire_at, repeat, and durable"
            )
        fire_at = content.get("fire_at")
        if not isinstance(fire_at, int) or isinstance(fire_at, bool) or fire_at < 0:
            raise InvalidJournalEntryError("fire_at must be a non-negative integer")
        repeat = content.get("repeat")
        durable = content.get("durable")
        if not isinstance(repeat, bool) or not isinstance(durable, bool):
            raise InvalidJournalEntryError("repeat and durable must be booleans")
        return {
            "wait_kind": "timer",
            "timer_id": _wait_id_token("timer_id", content.get("timer_id")),
            "fire_at": fire_at,
            "repeat": repeat,
            "durable": durable,
        }
    if wait_kind == "peer_message":
        if set(content) != {"wait_kind", "peer_id", "receiver_session_id"}:
            raise InvalidJournalEntryError(
                "a peer_message dispatch entry has wait_kind, peer_id, and receiver_session_id"
            )
        return {
            "wait_kind": "peer_message",
            "peer_id": normalize_session_id(content.get("peer_id"), field="peer_id"),
            "receiver_session_id": normalize_session_id(
                content.get("receiver_session_id"), field="receiver_session_id"
            ),
        }
    raise InvalidJournalEntryError(f"wait_kind must be one of {', '.join(DISPATCH_WAIT_KINDS)}")


def normalize_dispatch_result(content: Mapping[str, Any]) -> dict[str, Any]:
    """Check an Omnigent ``dispatch_result`` entry settling a non-durable timer wait."""
    if set(content) != {"wait_kind", "timer_id", "outcome"}:
        raise InvalidJournalEntryError(
            "a dispatch_result entry has wait_kind, timer_id, and outcome"
        )
    if content.get("wait_kind") != "timer":
        raise InvalidJournalEntryError("dispatch_result wait_kind must be 'timer'")
    outcome = content.get("outcome")
    if outcome not in DISPATCH_RESULT_OUTCOMES:
        raise InvalidJournalEntryError(
            f"outcome must be one of {', '.join(DISPATCH_RESULT_OUTCOMES)}"
        )
    return {
        "wait_kind": "timer",
        "timer_id": _wait_id_token("timer_id", content.get("timer_id")),
        "outcome": outcome,
    }


def normalize_status(
    status: object,
    *,
    text: object = None,
    user_action: object = None,
    message_id: object = None,
    recheck_of: object = None,
    linked_sessions: object = _UNSET,
) -> dict[str, Any]:
    """Check a step status and return its content.

    :param status: One of :data:`STEP_STATUSES`.
    :param text: Why, on one line; required except for ``started``.
    :param user_action: How a ``needs_input`` wait is taken up: one of
        :data:`USER_ACTIONS`. ``manual_receipt`` for an external action the user
        confirms done, ``reply_only`` for an ordinary chat reply; ``None`` for a
        form asked with ``sys_workflow_request_input``.
    :param message_id: The persisted chat instruction's ID, so a ``manual_receipt``
        wait can link to it. Requires ``user_action``.
    :param recheck_of: The wait ID a recheck result resolves: the current
        ``needs_input`` status entry for this session, run and step.
    :param linked_sessions: Optional replacement list of session IDs linked to
        this step (empty list unlinks; omitted/``None`` leaves existing links).
    :returns: ``{"status": …, "text": … | None}``, plus any given fields.
    :raises InvalidJournalEntryError: If a field is invalid.
    """
    if status not in STEP_STATUSES:
        raise InvalidJournalEntryError(f"status must be one of {', '.join(STEP_STATUSES)}")
    if text is None or (isinstance(text, str) and not text.strip()):
        if status != "started":
            raise InvalidJournalEntryError(f"text is required for a {status} status")
        text = None
    else:
        text = _line("text", text)
    content: dict[str, Any] = {"status": status, "text": text}
    if user_action is not None:
        if status != "needs_input":
            raise InvalidJournalEntryError("user_action is only allowed on a needs_input status")
        if user_action not in USER_ACTIONS:
            raise InvalidJournalEntryError(f"user_action must be one of {', '.join(USER_ACTIONS)}")
        content["user_action"] = user_action
    if message_id is not None:
        if user_action is None:
            raise InvalidJournalEntryError("message_id requires user_action")
        content["message_id"] = _line("message_id", message_id, MESSAGE_ID_MAX_CHARS)
    if recheck_of is not None:
        wait_id = _text("recheck_of", recheck_of).strip()
        if not _WAIT_ID.fullmatch(wait_id):
            raise InvalidJournalEntryError("recheck_of must be a wait entry ID")
        content["recheck_of"] = wait_id
    if linked_sessions is not _UNSET and linked_sessions is not None:
        content["linked_sessions"] = normalize_linked_sessions(linked_sessions)
    return content


def normalize_note(body: object) -> dict[str, Any]:
    """Check a note and return its content.

    :param body: Markdown whose first line is the summary, at most
        :data:`NOTE_BODY_MAX_BYTES` UTF-8 bytes.
    :returns: ``{"body": …}``, without surrounding blank space.
    :raises InvalidJournalEntryError: If it is empty or too large.
    """
    value = _text("body", body).strip()
    if not value:
        raise InvalidJournalEntryError("body must not be empty")
    size = len(value.encode("utf-8"))
    if size > NOTE_BODY_MAX_BYTES:
        raise JournalEntryTooLargeError("body", size, NOTE_BODY_MAX_BYTES)
    return {"body": value}


def _plan_step(raw: object, index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"steps[{index}] must be an object")
    unknown = set(raw) - {"id", "name", "goal", "depends_on"}
    if unknown:
        raise InvalidJournalEntryError(
            f"steps[{index}] has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    step_id = normalize_step_id(raw.get("id"))
    name = _line(f"steps[{index}].name", raw.get("name"))
    goal = raw.get("goal")
    if goal is not None and not (isinstance(goal, str) and not goal.strip()):
        # A goal can take a few lines, such as a checklist, so it keeps its line breaks.
        goal = _text(f"steps[{index}].goal", goal).strip()
    else:
        goal = None
    depends_on = raw.get("depends_on", [])
    if not isinstance(depends_on, Sequence) or isinstance(depends_on, str):
        raise InvalidJournalEntryError(f"steps[{index}].depends_on must be a list of step IDs")
    dependencies = [normalize_step_id(dependency) for dependency in depends_on]
    if len(set(dependencies)) != len(dependencies):
        raise InvalidJournalEntryError(f"step {step_id!r} lists a dependency twice")
    return {"id": step_id, "name": name, "goal": goal, "depends_on": dependencies}


def _check_acyclic(steps: list[dict[str, Any]]) -> None:
    """Raise if the dependencies form a cycle (Kahn's algorithm)."""
    waiting = {step["id"]: len(step["depends_on"]) for step in steps}
    dependents: dict[str, list[str]] = {step["id"]: [] for step in steps}
    for step in steps:
        for dependency in step["depends_on"]:
            dependents[dependency].append(step["id"])
    ready = [step_id for step_id, count in waiting.items() if count == 0]
    done = 0
    while ready:
        step_id = ready.pop()
        done += 1
        for dependent in dependents[step_id]:
            waiting[dependent] -= 1
            if waiting[dependent] == 0:
                ready.append(dependent)
    if done != len(steps):
        cyclic = sorted(step_id for step_id, count in waiting.items() if count > 0)
        raise InvalidJournalEntryError(
            f"the plan's dependencies form a cycle among: {', '.join(cyclic)}"
        )


def is_cleared_plan(content: Mapping[str, Any] | None) -> bool:
    """Whether *content* is an explicit clear revision that leaves no active plan."""
    return isinstance(content, Mapping) and content.get("cleared") is True


def normalize_cleared_plan(*, source: str = "agent") -> dict[str, Any]:
    """Build the stored content for an explicit session-plan clear."""
    if source != "agent":
        raise InvalidJournalEntryError("only an agent plan can be cleared")
    return {"name": "", "source": "agent", "steps": [], "cleared": True}


def normalize_plan(
    steps: object, *, name: object, source: str = "agent", description: object = None
) -> dict[str, Any]:
    """Check a plan's name and graph and return its content, without its version.

    :param steps: The whole graph: a list of ``{"id", "name", "goal",
        "depends_on"}`` objects with unique IDs, dependencies on steps in the
        plan, and no cycles; at most :data:`PLAN_MAX_STEPS` steps and
        :data:`PLAN_MAX_RAW_BYTES` of JSON.
    :param name: The plan's goal in a few words, e.g. ``"Cut GET /orders p95
        by 20%"``: one line of at most :data:`PLAN_NAME_MAX_CHARS`.
    :param source: Who drew it, one of :data:`PLAN_SOURCES`.
    :param description: A workflow planning chat's proposed workflow description,
        checked by :func:`normalize_description`; ``None`` for none.
    :returns: ``{"name", "source", "steps"}``, plus ``description`` when given;
        the store adds ``version``.
    :raises InvalidJournalEntryError: If the name, the graph, a step or the
        description is invalid.
    """
    if name is None:
        raise InvalidJournalEntryError("a plan needs a name: its goal in a few words")
    plan_name = _line("name", name, PLAN_NAME_MAX_CHARS)
    if source not in PLAN_SOURCES:
        raise InvalidJournalEntryError(f"source must be one of {', '.join(PLAN_SOURCES)}")
    if not isinstance(steps, Sequence) or isinstance(steps, str):
        raise InvalidJournalEntryError("steps must be a list")
    if not steps:
        raise InvalidJournalEntryError("a plan needs at least one step")
    if len(steps) > PLAN_MAX_STEPS:
        raise InvalidJournalEntryError(f"a plan has at most {PLAN_MAX_STEPS} steps")
    normalized = [_plan_step(raw, index) for index, raw in enumerate(steps)]
    ids = [step["id"] for step in normalized]
    duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
    if duplicates:
        raise InvalidJournalEntryError(f"step IDs must be unique: {', '.join(duplicates)}")
    known = set(ids)
    for step in normalized:
        missing = [dependency for dependency in step["depends_on"] if dependency not in known]
        if missing:
            raise InvalidJournalEntryError(
                f"step {step['id']!r} depends on steps not in the plan: {', '.join(missing)}"
            )
    _check_acyclic(normalized)
    content: dict[str, Any] = {"name": plan_name, "source": source, "steps": normalized}
    if description is not None:
        content["description"] = normalize_description(description)
    size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > PLAN_MAX_RAW_BYTES:
        raise JournalEntryTooLargeError("the plan", size, PLAN_MAX_RAW_BYTES)
    return content


def normalize_content(kind: str, content: Mapping[str, Any]) -> dict[str, Any]:
    """Check an entry's content for its kind and return the content to store.

    :param kind: One of :data:`JOURNAL_KINDS`.
    :param content: The kind's fields; for a plan, without ``version``.
    :raises InvalidJournalEntryError: If the kind is unknown, has no writer yet,
        or a field is invalid.
    """
    if kind == "status":
        unknown = set(content) - {
            "status",
            "text",
            "user_action",
            "message_id",
            "recheck_of",
            "linked_sessions",
        }
        if unknown:
            raise InvalidJournalEntryError(f"unknown status fields: {', '.join(sorted(unknown))}")
        return normalize_status(
            content.get("status"),
            text=content.get("text"),
            user_action=content.get("user_action"),
            message_id=content.get("message_id"),
            recheck_of=content.get("recheck_of"),
            linked_sessions=content.get("linked_sessions", _UNSET),
        )
    if kind == "dispatch":
        return normalize_dispatch(content)
    if kind == "dispatch_result":
        return normalize_dispatch_result(content)
    if kind == "note":
        if set(content) != {"body"}:
            raise InvalidJournalEntryError("a note has exactly one field, body")
        return normalize_note(content["body"])
    if kind == "plan":
        if "clear" in content or "cleared" in content:
            if "cleared" in content:
                raise InvalidJournalEntryError("use clear=true to clear the current plan")
            clear = content.get("clear")
            if not isinstance(clear, bool):
                raise InvalidJournalEntryError("clear must be a boolean")
            if clear:
                unknown = set(content) - {"clear", "source"}
                if unknown:
                    raise InvalidJournalEntryError("clearing a plan takes only clear=true")
                return normalize_cleared_plan(source=content.get("source", "agent"))
        unknown = set(content) - {"name", "source", "steps", "description", "clear"}
        if unknown:
            raise InvalidJournalEntryError(f"unknown plan fields: {', '.join(sorted(unknown))}")
        return normalize_plan(
            content.get("steps"),
            name=content.get("name"),
            source=content.get("source", "agent"),
            description=content.get("description"),
        )
    if kind in JOURNAL_KINDS:
        raise InvalidJournalEntryError(f"{kind} entries can't be written yet")
    raise InvalidJournalEntryError(f"kind must be one of {', '.join(JOURNAL_KINDS)}")
