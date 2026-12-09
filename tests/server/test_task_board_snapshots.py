"""Snapshot publication never exposes a partly replaced source."""

from copy import deepcopy

import pytest

from omnigent.server.task_board.models import Report, ReportError
from omnigent.stores.task_board_snapshots import digest
from omnigent.stores.task_board_store import HistoryQuery, ItemQuery, TaskBoardStore

STAMP = "2026-11-12T04:00:00Z"


def task(uid, sequence=0, title="Original"):
    return {"@type": "Task", "uid": uid, "updated": STAMP, "sequence": sequence, "title": title}


def envelope(tasks, *, snapshot_id="first", base_id=None, sequence=1, removed=(), chunks=1):
    metadata = {
        "@type": "Group",
        "uid": "feed",
        "updated": STAMP,
        "sequence": sequence,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": STAMP, "timeZone": "UTC"},
    }
    document = {
        "group": metadata,
        "tasks": sorted(tasks, key=lambda item: item["uid"]),
        "removedUids": sorted(removed),
    }
    header = {
        "id": snapshot_id,
        "baseId": base_id,
        "chunkCount": chunks,
        "expectedTaskCount": len(tasks) - len(removed),
        "contentHash": digest(document),
        "coverageFrom": "2025-11-12",
        "coverageTo": "2026-11-13",
    }
    return metadata, header


def operation(metadata, header, name, entries=(), **changes):
    body = deepcopy(metadata)
    body["entries"] = list(entries)
    body["omnigent.ai:sourceDisplay"]["snapshot"] = {**header, "operation": name, **changes}
    return Report(list(entries), body)


def publish(store, tasks):
    metadata, header = envelope(tasks)
    receipt = store.write("owner", "example", operation(metadata, header, "begin"))
    header["sourceGeneration"] = receipt.snapshot["sourceGeneration"]
    store.write("owner", "example", operation(metadata, header, "append", tasks, chunkIndex=0))
    result = store.write("owner", "example", operation(metadata, header, "publish"))
    return metadata, header, result


def test_guard_and_rows_share_a_snapshot_during_replacement(db_uri, monkeypatch):
    from omnigent.stores import task_board_store

    store = TaskBoardStore(db_uri)
    _, original, _ = publish(store, [task("a")])
    guard = task_board_store.guard_sources
    interleaved = False

    def replace_after_guard(*args, **kwargs):
        nonlocal interleaved
        pins = guard(*args, **kwargs)
        if not interleaved:
            interleaved = True
            metadata, header = envelope(
                [task("a", 1, "Staging")], snapshot_id="second", base_id="first", sequence=2
            )
            header["sourceGeneration"] = original["sourceGeneration"]
            store.write("owner", "example", operation(metadata, header, "begin"))
            store.write(
                "owner",
                "example",
                operation(metadata, header, "append", [task("a", 1, "Staging")], chunkIndex=0),
            )
        return pins

    monkeypatch.setattr(task_board_store, "guard_sources", replace_after_guard)
    try:
        result = store.get_item("owner", "example", "a")
    except ReportError as error:
        assert error.code == "snapshot_updating"
    else:
        assert result["title"] == "Original"
    assert interleaved


def test_cockroach_read_retries_the_whole_serializable_snapshot(db_uri, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sqlalchemy.exc import DBAPIError

    from omnigent.stores import task_board_store

    store = TaskBoardStore(db_uri)
    maker = MagicMock()
    maker.engine.dialect.name = "cockroachdb"
    maker.query_name_prefix = "omnigent.task_board"
    session = maker.return_value.__enter__.return_value
    session.get_bind.return_value = maker.engine
    session.scalar.return_value = None
    store._reads = maker
    guard = MagicMock(
        side_effect=[DBAPIError("SELECT", {}, SimpleNamespace(sqlstate="40001")), {}]
    )
    monkeypatch.setattr(task_board_store, "guard_sources", guard)
    assert store.get_item("owner", "example", "a") is None
    assert guard.call_count == 2
    assert maker.call_count == 2
    session.connection.assert_called_with(execution_options={"isolation_level": "SERIALIZABLE"})
    session.connection.return_value.exec_driver_sql.assert_called_with("SET TRANSACTION READ ONLY")


def test_staging_guards_all_reads_and_writers_and_publish_retry(db_uri):
    store = TaskBoardStore(db_uri)
    metadata, header = envelope([task("a"), task("b")], chunks=2)
    begin = store.write("owner", "example", operation(metadata, header, "begin"))
    header["sourceGeneration"] = begin.snapshot["sourceGeneration"]
    append = operation(metadata, header, "append", [task("a")], chunkIndex=0)
    first = store.write("owner", "example", append)
    assert store.write("owner", "example", append) == first
    explicit_reads = [
        lambda: store.list_items("owner", ItemQuery(source="example")),
        lambda: store.get_item("owner", "example", "a"),
        lambda: store.list_history("owner", HistoryQuery(source="example")),
        lambda: store.closed_counts("owner", after=None, before=None, offset=0, source="example"),
        lambda: store.read_display(
            "owner",
            "example",
            snapshot=None,
            source_generation=None,
            part="identity",
            after=None,
            before=None,
            offset=0,
            limit=100,
        ),
    ]
    for read in explicit_reads:
        with pytest.raises(ReportError, match="snapshot") as error:
            read()
        assert error.value.code == "snapshot_updating"
    assert store.list_items("owner", ItemQuery()) == ([], None)
    assert store.list_history("owner", HistoryQuery()) == ([], None)
    assert store.closed_counts("owner", after=None, before=None, offset=0, source=None) == []
    with pytest.raises(ReportError) as error:
        store.write("owner", "example", Report([task("c")]))
    assert error.value.code == "snapshot_required"
    with pytest.raises(ReportError) as error:
        store.write("owner", "example", operation(metadata, header, "publish"))
    assert error.value.code == "snapshot_incomplete"
    store.write(
        "owner", "example", operation(metadata, header, "append", [task("b")], chunkIndex=1)
    )
    request = operation(metadata, header, "publish")
    result = store.write("owner", "example", request)
    assert store.write("owner", "example", request) == result
    assert {row["uid"] for row in store.list_items("owner", ItemQuery())[0]} == {"a", "b"}


def test_replacement_invalidates_cursor_and_held_chunk_is_atomic(db_uri):
    store = TaskBoardStore(db_uri)
    _, old_header, _ = publish(store, [task("a"), task("b")])
    _, cursor = store.list_items("owner", ItemQuery(limit=1))
    metadata, header = envelope(
        [task("a", 1, "New"), task("b")], snapshot_id="second", base_id="first", sequence=2
    )
    header["sourceGeneration"] = old_header["sourceGeneration"]
    store.write("owner", "example", operation(metadata, header, "begin"))
    with pytest.raises(ReportError) as error:
        store.write(
            "owner",
            "example",
            operation(
                metadata,
                header,
                "append",
                [task("a", 1, "New"), task("b", 0, "Conflict")],
                chunkIndex=0,
            ),
        )
    assert error.value.code == "held_chunk"
    store.write(
        "owner",
        "example",
        operation(metadata, header, "append", [task("a", 1, "New")], chunkIndex=0),
    )
    store.write("owner", "example", operation(metadata, header, "publish"))
    with pytest.raises(ReportError) as error:
        store.list_items("owner", ItemQuery(limit=1, cursor=cursor))
    assert error.value.code == "snapshot_changed"
    assert store.get_item("owner", "example", "a")["title"] == "New"
    assert store.get_item("owner", "example", "b")["title"] == "Original"


def test_delete_recreate_rejects_old_generation_and_zero_delta(db_uri):
    store = TaskBoardStore(db_uri)
    metadata, header, _ = publish(store, [task("a")])
    assert store.delete_source("owner", "example")
    store.write("owner", "example", Report([task("a")]))
    with pytest.raises(ReportError) as error:
        store.write(
            "owner", "example", operation(metadata, header, "append", [task("a")], chunkIndex=0)
        )
    assert error.value.code == "source_generation_changed"
    metadata, header = envelope([task("a")], snapshot_id="new", chunks=0)
    receipt = store.write("owner", "example", operation(metadata, header, "begin"))
    header["sourceGeneration"] = receipt.snapshot["sourceGeneration"]
    store.write("owner", "example", operation(metadata, header, "publish"))
    assert store.get_item("owner", "example", "a")["uid"] == "a"


def test_jcs_golden_number_and_unicode_forms():
    assert digest({"b": -0.0, "a": 1.0}) == digest({"a": 1, "b": 0})
    import rfc8785

    assert (
        rfc8785.dumps({"cost": None, "amount": 1e-7, "count": 42})
        == b'{"amount":1e-7,"cost":null,"count":42}'
    )


def test_documented_golden_vectors_and_wire_envelopes(db_uri):
    import json
    from pathlib import Path

    import rfc8785

    from omnigent.server.task_board.models import TaskBoardLimits, parse_report

    fixture = json.loads(
        (Path(__file__).parents[2] / "docs/schemas/task-board-snapshot-vectors.json").read_text()
    )
    for vector in fixture["vectors"]:
        assert rfc8785.dumps(vector["input"]).decode() == vector["canonical"]
        assert digest(vector["input"]) == vector["sha256"]
    store = TaskBoardStore(db_uri)
    generation = None
    for name in ("begin", "append", "publish"):
        envelope = deepcopy(fixture["envelopes"][name])
        if generation:
            envelope["omnigent.ai:sourceDisplay"]["snapshot"]["sourceGeneration"] = generation
        report = parse_report(json.dumps(envelope).encode(), "application/json", TaskBoardLimits())
        receipt = store.write("owner", "example", report)
        generation = receipt.snapshot["sourceGeneration"]
    assert store.get_item("owner", "example", "example-1")["title"] == "Example"


def test_abandon_resume_removal_conflicting_retry_and_concurrent_begin(db_uri):
    from concurrent.futures import ThreadPoolExecutor

    store = TaskBoardStore(db_uri)
    _, original, _ = publish(store, [task("a"), task("b")])
    metadata, header = envelope(
        [task("a", 1, "New"), task("b")],
        snapshot_id="second",
        base_id="first",
        sequence=2,
        removed=["b"],
    )
    header["sourceGeneration"] = original["sourceGeneration"]
    store.write("owner", "example", operation(metadata, header, "begin"))
    append = operation(
        metadata, header, "append", [task("a", 1, "New")], chunkIndex=0, removedUids=["b"]
    )
    store.write("owner", "example", append)
    with pytest.raises(ReportError) as error:
        store.write(
            "owner", "example", operation(metadata, header, "append", [task("a", 2)], chunkIndex=0)
        )
    assert error.value.code == "chunk_conflict"
    replacement = {**header, "id": "replacement", "abandons": "second"}
    store.write("owner", "example", operation(metadata, replacement, "begin"))
    restarted = TaskBoardStore(db_uri)
    restarted.write(
        "owner",
        "example",
        operation(
            metadata, replacement, "append", [task("a", 1, "New")], chunkIndex=0, removedUids=["b"]
        ),
    )
    restarted.write("owner", "example", operation(metadata, replacement, "publish"))
    assert [row["uid"] for row in store.list_items("owner", ItemQuery())[0]] == ["a"]
    assert store.get_item("owner", "example", "b")["omnigent.ai:gone"]

    def begin(index):
        next_metadata, next_header = envelope(
            [task("a", 1, "New"), task("b")],
            snapshot_id=f"third-{index}",
            base_id="replacement",
            sequence=3,
            removed=["b"],
            chunks=0,
        )
        next_header["sourceGeneration"] = original["sourceGeneration"]
        try:
            store.write("owner", "example", operation(next_metadata, next_header, "begin"))
            return "begun"
        except ReportError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(begin, range(2)))
    assert sorted(results) == ["begun", "snapshot_busy"]


def test_max_sources_cursor_is_bounded_and_keeps_generation_guard(db_uri):
    store = TaskBoardStore(db_uri)
    for index in range(64):
        store.write("owner", f"source-{index:02}", Report([task("one")]))
    _, cursor = store.list_items("owner", ItemQuery(limit=1))
    assert cursor and len(cursor) < 4096
    rows, _ = store.list_items("owner", ItemQuery(limit=1, cursor=cursor))
    assert rows[0]["omnigent.ai:source"] == "source-01"
    store.delete_source("owner", "source-63")
    store.write("owner", "source-63", Report([task("one")]))
    with pytest.raises(ReportError) as error:
        store.list_items("owner", ItemQuery(limit=1, cursor=cursor))
    assert error.value.code == "snapshot_changed"


def test_raw_vendor_record_does_not_become_a_task_reference(db_uri):
    item = {**task("one"), "vendor:record": {"source": "example", "uid": "outside"}}
    store = TaskBoardStore(db_uri)
    publish(store, [item])
    assert store.get_item("owner", "example", "one")["vendor:record"]["uid"] == "outside"


def test_display_fractional_second_bounds_keep_full_precision(db_uri):
    store = TaskBoardStore(db_uri)
    metadata, header = envelope([], chunks=0)
    values = [
        {"id": "integer", "name": "Original", "publishedAt": STAMP, "source": "example"},
        {
            "id": "fraction",
            "name": "New",
            "publishedAt": STAMP.replace("00Z", "00.0000001Z"),
            "source": "example",
        },
    ]
    metadata["omnigent.ai:sourceDisplay"]["releases"] = values
    header["contentHash"] = digest({"group": metadata, "tasks": [], "removedUids": []})
    receipt = store.write("owner", "example", operation(metadata, header, "begin"))
    header["sourceGeneration"] = receipt.snapshot["sourceGeneration"]
    publication = deepcopy(metadata)
    publication["omnigent.ai:sourceDisplay"].pop("releases")
    store.write("owner", "example", operation(publication, header, "publish"))
    result = store.read_display(
        "owner",
        "example",
        snapshot="first",
        source_generation=header["sourceGeneration"],
        part="releases",
        after=STAMP,
        before="2026-11-12T04:00:01Z",
        limit=100,
    )
    assert [row["id"] for row in result["entries"]] == ["integer", "fraction"]


def test_unfiltered_reads_skip_staging_and_snapshot_sources(db_uri):
    store = TaskBoardStore(db_uri)
    legacy_task = {
        **task("legacy-1", title="Legacy task"),
        "progress": "completed",
        "progressUpdated": STAMP,
        "omnigent.ai:history": [{"id": "h-legacy", "time": STAMP, "kind": "closed"}],
    }
    store.write("owner", "legacy", Report([legacy_task]))

    pub_task = {
        **task("pub-1", title="Published snapshot task"),
        "progress": "completed",
        "progressUpdated": STAMP,
        "omnigent.ai:history": [{"id": "h-pub", "time": STAMP, "kind": "closed"}],
    }
    pub_meta, pub_header = envelope([pub_task])
    pub_receipt = store.write("owner", "published", operation(pub_meta, pub_header, "begin"))
    pub_header["sourceGeneration"] = pub_receipt.snapshot["sourceGeneration"]
    store.write(
        "owner",
        "published",
        operation(pub_meta, pub_header, "append", [pub_task], chunkIndex=0),
    )
    store.write("owner", "published", operation(pub_meta, pub_header, "publish"))

    stg_task = {
        **task("stg-1", title="Staging task"),
        "progress": "completed",
        "progressUpdated": STAMP,
        "omnigent.ai:history": [{"id": "h-stg", "time": STAMP, "kind": "closed"}],
    }
    stg_meta, stg_header = envelope([stg_task], chunks=2)
    stg_receipt = store.write("owner", "staging", operation(stg_meta, stg_header, "begin"))
    stg_header["sourceGeneration"] = stg_receipt.snapshot["sourceGeneration"]
    store.write(
        "owner",
        "staging",
        operation(stg_meta, stg_header, "append", [stg_task], chunkIndex=0),
    )

    items, _ = store.list_items("owner", ItemQuery())
    assert {row["uid"] for row in items} == {"legacy-1", "pub-1"}
    looked = store.lookup_items(
        "owner", [("legacy", "legacy-1"), ("published", "pub-1"), ("staging", "stg-1")]
    )
    assert {row["uid"] for row in looked} == {"legacy-1", "pub-1"}
    committed, partial = store.read_committed("owner")
    assert {row["uid"] for row in committed} == {"legacy-1", "pub-1"}
    assert partial == ["staging"]
    changed, _ = store.list_items("owner", ItemQuery(changed_after="2026-11-01T00:00:00Z"))
    assert [row["uid"] for row in changed] == ["legacy-1"]
    history, _ = store.list_history("owner", HistoryQuery())
    assert {row["id"] for row in history} == {"h-legacy", "h-pub"}
    counts = store.closed_counts("owner", after=None, before=None, offset=0, source=None)
    assert {row["source"]: row["closed"] for row in counts} == {"legacy": 1, "published": 1}

    with pytest.raises(ReportError) as error:
        store.list_items("owner", ItemQuery(source="published", changed_after=STAMP))
    assert error.value.code == "bad_value"
    with pytest.raises(ReportError) as error:
        store.list_items("owner", ItemQuery(source="staging"))
    assert error.value.code == "snapshot_updating"


def test_shadow_snapshot_source_lifecycle_and_cutover(db_uri):
    store = TaskBoardStore(db_uri)
    primary_task = task("primary-1", title="Primary")
    store.write("owner", "primary", Report([primary_task]))

    def make_shadow_envelope(
        tasks, *, snapshot_id, base_id=None, sequence=1, shadow=None, chunks=1
    ):
        meta, header = envelope(
            tasks, snapshot_id=snapshot_id, base_id=base_id, sequence=sequence, chunks=chunks
        )
        if shadow is not None:
            meta["omnigent.ai:shadow"] = shadow
            document = {
                "group": meta,
                "tasks": sorted(tasks, key=lambda item: item["uid"]),
                "removedUids": [],
            }
            header["contentHash"] = digest(document)
        return meta, header

    shadow_task = {
        **task("shadow-1", title="Shadow task"),
        "progress": "completed",
        "progressUpdated": STAMP,
        "omnigent.ai:history": [{"id": "h-shadow", "time": STAMP, "kind": "closed"}],
    }
    meta, header = make_shadow_envelope([shadow_task], snapshot_id="s1", shadow=True)
    receipt = store.write("owner", "secondary", operation(meta, header, "begin"))
    header["sourceGeneration"] = receipt.snapshot["sourceGeneration"]
    # During staging, shadow source is hidden from list_sources and unfiltered reads,
    # while explicit source=<id> metadata returns its snapshot pins for recovery.
    assert [src["id"] for src in store.list_sources("owner")] == ["primary"]
    explicit_staging = store.list_sources("owner", source="secondary")
    assert len(explicit_staging) == 1
    assert explicit_staging[0]["snapshot"]["phase"] == "staging"
    assert (
        explicit_staging[0]["snapshot"]["sourceGeneration"] == receipt.snapshot["sourceGeneration"]
    )
    assert [row["uid"] for row in store.list_items("owner", ItemQuery())[0]] == ["primary-1"]

    store.write(
        "owner", "secondary", operation(meta, header, "append", [shadow_task], chunkIndex=0)
    )
    store.write("owner", "secondary", operation(meta, header, "publish"))

    # Published shadow sources stay out of unfiltered reads, while explicit source reads keep them.
    assert [src["id"] for src in store.list_sources("owner")] == ["primary"]
    assert [row["uid"] for row in store.list_items("owner", ItemQuery())[0]] == ["primary-1"]
    assert [row["id"] for row in store.list_history("owner", HistoryQuery())[0]] == []
    assert store.closed_counts("owner", after=None, before=None, offset=0, source=None) == []
    assert [row["uid"] for row in store.list_items("owner", ItemQuery(source="secondary"))[0]] == [
        "shadow-1"
    ]
    assert store.get_item("owner", "secondary", "shadow-1")["title"] == "Shadow task"
    assert (
        store.read_display(
            "owner",
            "secondary",
            snapshot="s1",
            source_generation=header["sourceGeneration"],
            part="identity",
            after=None,
            before=None,
        )["snapshot"]["id"]
        == "s1"
    )

    # Next snapshot omitting omnigent.ai:shadow preserves shadow=True.
    meta2, header2 = make_shadow_envelope(
        [shadow_task], snapshot_id="s2", base_id="s1", sequence=2, shadow=None
    )
    header2["sourceGeneration"] = header["sourceGeneration"]
    store.write("owner", "secondary", operation(meta2, header2, "begin"))
    store.write(
        "owner", "secondary", operation(meta2, header2, "append", [shadow_task], chunkIndex=0)
    )
    store.write("owner", "secondary", operation(meta2, header2, "publish"))
    assert [src["id"] for src in store.list_sources("owner")] == ["primary"]

    # Explicit omnigent.ai:shadow=False at cutover clears the shadow flag.
    meta3, header3 = make_shadow_envelope(
        [shadow_task], snapshot_id="s3", base_id="s2", sequence=3, shadow=False
    )
    header3["sourceGeneration"] = header["sourceGeneration"]
    store.write("owner", "secondary", operation(meta3, header3, "begin"))
    store.write(
        "owner", "secondary", operation(meta3, header3, "append", [shadow_task], chunkIndex=0)
    )
    store.write("owner", "secondary", operation(meta3, header3, "publish"))
    assert [src["id"] for src in store.list_sources("owner")] == ["primary", "secondary"]
    assert {row["uid"] for row in store.list_items("owner", ItemQuery())[0]} == {
        "primary-1",
        "shadow-1",
    }
    assert [row["id"] for row in store.list_history("owner", HistoryQuery())[0]] == ["h-shadow"]
    assert store.closed_counts("owner", after=None, before=None, offset=0, source=None) == [
        {"day": "2026-11-12", "source": "secondary", "closed": 1}
    ]

    # A legacy shadow source can transition to snapshots on initial begin (sourceGeneration=None).
    legacy_group = {
        "@type": "Group",
        "uid": "legacy-shadow-feed",
        "updated": STAMP,
        "omnigent.ai:shadow": True,
        "entries": [task("legacy-shadow-1")],
    }
    store.write("owner", "upgraded", Report([task("legacy-shadow-1")], legacy_group))
    assert [src["id"] for src in store.list_sources("owner")] == ["primary", "secondary"]
    up_meta, up_header = make_shadow_envelope(
        [task("legacy-shadow-1")], snapshot_id="u1", shadow=None, chunks=0
    )
    up_receipt = store.write("owner", "upgraded", operation(up_meta, up_header, "begin"))
    up_header["sourceGeneration"] = up_receipt.snapshot["sourceGeneration"]
    store.write("owner", "upgraded", operation(up_meta, up_header, "publish"))
    assert [src["id"] for src in store.list_sources("owner")] == ["primary", "secondary"]
    assert [row["uid"] for row in store.list_items("owner", ItemQuery(source="upgraded"))[0]] == [
        "legacy-shadow-1"
    ]


def test_unfiltered_history_deltas_and_staging_relation_isolation(db_uri):
    store = TaskBoardStore(db_uri)
    rel = {"@type": "Relation", "relation": {"omnigent.ai:depends-on": True}}
    legacy_task = {
        **task("legacy-1"),
        "relatedTo": {"staging-src/stg-1": rel, "stg-1": rel},
        "omnigent.ai:history": [{"id": "h-legacy", "time": STAMP, "kind": "comment"}],
    }
    store.write("owner", "legacy", Report([legacy_task]))

    stg_task = {
        **task("stg-1"),
        "omnigent.ai:history": [{"id": "h-staged", "time": STAMP, "kind": "comment"}],
    }
    meta, header = envelope([stg_task], snapshot_id="s-stg")
    receipt = store.write("owner", "staging-src", operation(meta, header, "begin"))
    header["sourceGeneration"] = receipt.snapshot["sourceGeneration"]
    store.write(
        "owner", "staging-src", operation(meta, header, "append", [stg_task], chunkIndex=0)
    )

    # During staging, neither qualified nor bare relatedTo sees staged targets.
    legacy_during = store.list_items("owner", ItemQuery(source="legacy"))[0][0]
    assert sorted(legacy_during["omnigent.ai:unresolved"]) == ["staging-src/stg-1", "stg-1"]

    # Unfiltered history polls during staging omit staged events, and incremental
    # changed_after history polls remain legacy-only.
    assert [row["id"] for row in store.list_history("owner", HistoryQuery())[0]] == ["h-legacy"]
    assert [
        row["id"]
        for row in store.list_history("owner", HistoryQuery(changed_after="2026-11-01T00:00:00Z"))[
            0
        ]
    ] == ["h-legacy"]

    store.write("owner", "staging-src", operation(meta, header, "publish"))

    # After publish, unfiltered history includes the published event and relatedTo resolves.
    assert {row["id"] for row in store.list_history("owner", HistoryQuery())[0]} == {
        "h-legacy",
        "h-staged",
    }
    assert [
        row["id"]
        for row in store.list_history("owner", HistoryQuery(changed_after="2026-11-01T00:00:00Z"))[
            0
        ]
    ] == ["h-legacy"]
    assert [
        row["id"]
        for row in store.list_history(
            "owner", HistoryQuery(source="staging-src", changed_after="2026-11-01T00:00:00Z")
        )[0]
    ] == ["h-staged"]
    legacy_after = store.list_items("owner", ItemQuery(source="legacy"))[0][0]
    assert "omnigent.ai:unresolved" not in legacy_after
