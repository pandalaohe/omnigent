"""Only current, authorized, exact feed identities can participate in progress."""

from omnigent.db.db_models import SqlTaskBoardItem, SqlTaskBoardSource
from omnigent.server.task_board.work_block_refs import display_refs, read_refs, verified
from omnigent.stores.task_board_store import TaskBoardStore


def test_exact_pairs_and_verified_mirrors() -> None:
    left = ("kit2-west", "A01@west")
    right = ("kit2-east", "A01@east")
    mirror = ("kit-west", "A01@west")
    renamed_without_root = ("kit2-west", "A02@west")
    foreign_missing = ("kit2-east", "A09@east")
    wanted = {left, right, mirror, renamed_without_root, foreign_missing}
    found = verified(wanted, [(left, "completed"), (right, "in-process"), (mirror, "completed")])
    assert set(found) == {left, right, mirror}
    refs = [
        {"source_id": s, "uid": u, "relation": "primary"}
        for s, u in [left, right, mirror, renamed_without_root, foreign_missing]
    ]
    assert len(display_refs(refs, found)) == 3
    mirrors = {frozenset((left, mirror))}
    items = display_refs(refs, found, mirrors)
    assert [(i["source_id"], i["uid"], i["progress"]) for i in items] == [
        (*left, "completed"),
        (*right, "in-process"),
    ]
    assert items[0]["mirrors"] == [refs[2]]
    assert display_refs(refs, {**found, mirror: "failed"}, mirrors)[0]["progress"] == "unknown"
    assert verified(wanted, [(left, "completed"), (left, "completed")]) == {}
    assert display_refs([refs[2]], {left: "completed"}) == []


def test_only_visible_current_account_publications(db_uri: str) -> None:
    board = TaskBoardStore(db_uri)
    states = {
        "visible": {"phase": "published"},
        "deleted": {},
        "shadow": {"shadow": True},
        "upload": {"phase": "staging"},
        "private": {},
        "kit2-west": {"phase": "published", "manifest": {"uid": "collab-root:west"}},
        "kit-west": {},
    }
    with board._writes("seed_work_refs") as session:
        for source, state in states.items():
            owner = "other" if source == "private" else "viewer"
            uid = "A01@west" if source.startswith("kit") else "A01"
            session.add(
                SqlTaskBoardSource(
                    owner_id=owner,
                    source_id=source,
                    created_at=10,
                    snapshot_state=state,
                    issues=[],
                )
            )
            session.add(
                SqlTaskBoardItem(
                    owner_id=owner,
                    source_id=source,
                    uid=uid,
                    body={
                        "@type": "Task",
                        "uid": uid,
                        "omnigent.ai:key": "A02",
                        "created": "2026-01-01T00:00:00Z",
                    },
                    progress="completed",
                    changed_at=10,
                    source_updated=10,
                    sequence=1,
                    gone_at=11 if source == "deleted" else None,
                )
            )
    dual = {("kit-west", "A01@west"), ("kit2-west", "A01@west")}
    found, mirrors = read_refs(board, "viewer", {(s, "A01") for s in states} | dual)
    assert found == dict.fromkeys(dual | {("visible", "A01")}, "completed")
    assert mirrors == {frozenset(dual)}
