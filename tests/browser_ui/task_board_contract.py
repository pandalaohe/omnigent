"""Task Board endpoint payloads for browser contracts."""

from datetime import datetime, timedelta


def empty_task_board_overview(as_of: str) -> dict[str, object]:
    """An empty overview from a server without session activity totals."""
    now = datetime.fromisoformat(as_of)
    empty = {"count": 0, "items": []}
    return {
        "asOf": as_of,
        "project": None,
        "tiles": {
            "done24": 0,
            "done24Projects": 0,
            "now": 0,
            "otherOpen": 0,
            "shelved": 0,
            "stalled": 0,
            "waitingTasks": 0,
            "runningTasks": 0,
        },
        "waiting": {"decide": [], "stalled": []},
        "now": {"total": 0, "items": []},
        "timeline": {
            "pastFrom": (now - timedelta(days=1)).isoformat(),
            "now": as_of,
            "futureTo": (now + timedelta(hours=12)).isoformat(),
            "done24Total": 0,
            "started24Total": 0,
            "done6h": [],
            "done2h": [],
            "started6h": [],
            "started3h": [],
            "earlier": empty,
            "future12h": empty,
            "later": empty,
            "unplannedTodo": empty,
            "sourcesWithoutPlanned": [],
        },
        "projects": [],
    }
