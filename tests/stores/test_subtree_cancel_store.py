"""Store tests for durable subtree cascade-cancel operations and fences."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.stores.conversation_store import (
    ConversationNotFoundError,
    ConversationSubtreeCancelError,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def test_install_fences_only_target_subtree_and_blocks_child_create(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation(title="root")
    branch_a = conversation_store.create_conversation(
        title="branch-a", parent_conversation_id=root.id
    )
    leaf_a = conversation_store.create_conversation(
        title="leaf-a", parent_conversation_id=branch_a.id
    )
    branch_b = conversation_store.create_conversation(
        title="branch-b", parent_conversation_id=root.id
    )

    install = conversation_store.install_subtree_cancel(
        branch_a.id, requested_by="user-1", now=100
    )
    assert install.joined is False
    assert install.op.root_id == branch_a.id
    assert install.op.root_generation == 1
    assert install.op.state == "active"
    assert [t.target_id for t in install.op.targets] == [branch_a.id, leaf_a.id]
    assert [t.depth for t in install.op.targets] == [0, 1]
    assert [t.target_generation for t in install.op.targets] == [1, 1]

    # Target subtree is bumped and fenced; root and sibling branch are untouched.
    root_after = conversation_store.get_conversation(root.id)
    branch_a_after = conversation_store.get_conversation(branch_a.id)
    leaf_a_after = conversation_store.get_conversation(leaf_a.id)
    branch_b_after = conversation_store.get_conversation(branch_b.id)
    assert root_after is not None and root_after.cancel_generation == 0
    assert root_after.cancel_fenced_generation is None
    assert branch_a_after is not None and branch_a_after.cancel_generation == 1
    assert branch_a_after.cancel_fenced_generation == 1
    assert leaf_a_after is not None and leaf_a_after.cancel_generation == 1
    assert leaf_a_after.cancel_fenced_generation == 1
    assert branch_b_after is not None and branch_b_after.cancel_generation == 0
    assert branch_b_after.cancel_fenced_generation is None

    # Child creation under any fenced member fails with ConversationSubtreeCancelError.
    with pytest.raises(ConversationSubtreeCancelError):
        conversation_store.create_conversation(
            title="blocked-1", parent_conversation_id=branch_a.id
        )
    with pytest.raises(ConversationSubtreeCancelError):
        conversation_store.create_conversation(title="blocked-2", parent_conversation_id=leaf_a.id)

    # Unfenced sibling branch can still create children freely.
    sibling_child = conversation_store.create_conversation(
        title="allowed-sibling-child", parent_conversation_id=branch_b.id
    )
    assert sibling_child.parent_conversation_id == branch_b.id

    # Repeating install while active joins the existing operation without bumping again.
    joined = conversation_store.install_subtree_cancel(branch_a.id, requested_by="user-2", now=105)
    assert joined.joined is True
    assert joined.op.root_id == branch_a.id
    assert joined.op.root_generation == 1

    # Confirming targets and settling lifts fences and allows new children.
    for target in install.op.targets:
        conversation_store.update_subtree_cancel_target(
            branch_a.id,
            1,
            target.target_id,
            state="confirmed",
            attempts=1,
            last_status=200,
            updated_at=110,
        )
    settled = conversation_store.settle_subtree_cancel_op(branch_a.id, 1, now=112)
    assert settled is not None
    assert settled.state == "completed"
    assert settled.settled_at == 112

    branch_a_settled = conversation_store.get_conversation(branch_a.id)
    leaf_a_settled = conversation_store.get_conversation(leaf_a.id)
    assert branch_a_settled is not None and branch_a_settled.cancel_fenced_generation is None
    assert branch_a_settled.cancel_generation == 1
    assert leaf_a_settled is not None and leaf_a_settled.cancel_fenced_generation is None
    assert leaf_a_settled.cancel_generation == 1

    post_child = conversation_store.create_conversation(
        title="allowed-after-settle", parent_conversation_id=leaf_a.id
    )
    assert post_child.parent_conversation_id == leaf_a.id


@pytest.mark.parametrize("settle_order", ["child_first", "ancestor_first"])
def test_overlapping_operations_keep_child_fence_until_both_settle(
    conversation_store: SqlAlchemyConversationStore,
    settle_order: str,
) -> None:
    """Audit F-5: child op then ancestor op; child fence lifts only after the second settle."""
    parent = conversation_store.create_conversation(title="parent")
    child = conversation_store.create_conversation(title="child", parent_conversation_id=parent.id)
    grandchild = conversation_store.create_conversation(
        title="grandchild", parent_conversation_id=child.id
    )

    # First cancel the child subtree (gen 1 on child, grandchild).
    child_op = conversation_store.install_subtree_cancel(child.id, now=100).op
    assert child_op.root_generation == 1
    assert {t.target_id for t in child_op.targets} == {child.id, grandchild.id}

    # Then cancel the ancestor (parent is not fenced, so a second overlapping op installs).
    parent_op = conversation_store.install_subtree_cancel(parent.id, now=101).op
    assert parent_op.root_generation == 1
    by_id = {t.target_id: t for t in parent_op.targets}
    assert set(by_id) == {parent.id, child.id, grandchild.id}
    assert by_id[parent.id].target_generation == 1
    assert by_id[child.id].target_generation == 2
    assert by_id[grandchild.id].target_generation == 2

    # Repeating install on child now joins the highest covering active op (parent_op).
    joined = conversation_store.install_subtree_cancel(child.id, now=102)
    assert joined.joined is True
    assert joined.op.root_id == parent.id
    assert joined.op.root_generation == 1

    # Mark every target of both ops confirmed.
    for op in (child_op, parent_op):
        for target in op.targets:
            conversation_store.update_subtree_cancel_target(
                op.root_id,
                op.root_generation,
                target.target_id,
                state="confirmed",
                attempts=1,
                updated_at=105,
            )

    if settle_order == "child_first":
        first = conversation_store.settle_subtree_cancel_op(
            child_op.root_id, child_op.root_generation, now=110
        )
        assert first is not None and first.state == "completed"
        # Child and grandchild MUST remain fenced because parent_op is still active!
        child_mid = conversation_store.get_conversation(child.id)
        grandchild_mid = conversation_store.get_conversation(grandchild.id)
        assert child_mid is not None and child_mid.cancel_fenced_generation is not None
        assert grandchild_mid is not None and grandchild_mid.cancel_fenced_generation is not None
        with pytest.raises(ConversationSubtreeCancelError):
            conversation_store.create_conversation(
                title="still-blocked", parent_conversation_id=child.id
            )

        second = conversation_store.settle_subtree_cancel_op(
            parent_op.root_id, parent_op.root_generation, now=111
        )
        assert second is not None and second.state == "completed"
    else:
        first = conversation_store.settle_subtree_cancel_op(
            parent_op.root_id, parent_op.root_generation, now=110
        )
        assert first is not None and first.state == "completed"
        # Parent is no longer covered so its fence clears, while child/grandchild stay fenced!
        parent_mid = conversation_store.get_conversation(parent.id)
        child_mid = conversation_store.get_conversation(child.id)
        grandchild_mid = conversation_store.get_conversation(grandchild.id)
        assert parent_mid is not None and parent_mid.cancel_fenced_generation is None
        assert child_mid is not None and child_mid.cancel_fenced_generation is not None
        assert grandchild_mid is not None and grandchild_mid.cancel_fenced_generation is not None
        with pytest.raises(ConversationSubtreeCancelError):
            conversation_store.create_conversation(
                title="still-blocked", parent_conversation_id=grandchild.id
            )

        second = conversation_store.settle_subtree_cancel_op(
            child_op.root_id, child_op.root_generation, now=111
        )
        assert second is not None and second.state == "completed"

    for sid in (parent.id, child.id, grandchild.id):
        row = conversation_store.get_conversation(sid)
        assert row is not None and row.cancel_fenced_generation is None


def test_concurrent_child_create_either_appears_in_targets_or_is_fenced(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """R1-4: install and child creation serialize on ancestor locks."""
    root = conversation_store.create_conversation(title="root")
    mid = conversation_store.create_conversation(title="mid", parent_conversation_id=root.id)

    def create_child(index: int) -> tuple[str, str | None]:
        try:
            created = conversation_store.create_conversation(
                title=f"racer-{index}", parent_conversation_id=mid.id
            )
            return ("created", created.id)
        except ConversationSubtreeCancelError:
            return ("fenced", None)

    def run_install() -> tuple[str, ...]:
        res = conversation_store.install_subtree_cancel(root.id)
        return tuple(t.target_id for t in res.op.targets)

    with ThreadPoolExecutor(max_workers=6) as pool:
        install_future = pool.submit(run_install)
        child_futures = [pool.submit(create_child, idx) for idx in range(5)]
        targets = set(install_future.result())
        outcomes = [future.result() for future in child_futures]

    for status, child_id in outcomes:
        if status == "created":
            assert child_id is not None
            assert child_id in targets
        else:
            assert status == "fenced"


def test_claim_renew_release_and_stale_takeover(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    root = conversation_store.create_conversation(title="root")
    op = conversation_store.install_subtree_cancel(root.id, now=100).op

    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-1", claimed_at=100, stale_before=0
        )
        == "claimed"
    )
    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-2", claimed_at=150, stale_before=30
        )
        == "busy"
    )
    assert conversation_store.renew_subtree_cancel_claim(
        root.id, op.root_generation, "tok-1", claimed_at=140
    )
    # Still fresh at t=200 (stale_before=80 < 140).
    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-2", claimed_at=200, stale_before=80
        )
        == "busy"
    )
    # Stale at t=300 (stale_before=180 > 140) -> taken over.
    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-2", claimed_at=300, stale_before=180
        )
        == "claimed"
    )
    assert not conversation_store.renew_subtree_cancel_claim(
        root.id, op.root_generation, "tok-1", claimed_at=305
    )
    assert conversation_store.release_subtree_cancel_claim(root.id, op.root_generation, "tok-2")
    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-3", claimed_at=310, stale_before=190
        )
        == "claimed"
    )

    # Partial outcome when a target ends unconfirmed.
    conversation_store.update_subtree_cancel_target(
        root.id,
        op.root_generation,
        root.id,
        state="unconfirmed",
        attempts=5,
        last_status=409,
        last_detail="refused",
        updated_at=315,
    )
    settled = conversation_store.settle_subtree_cancel_op(
        root.id, op.root_generation, claim_token="tok-3", now=320
    )
    assert settled is not None
    assert settled.state == "partial"
    assert (
        conversation_store.claim_subtree_cancel_op(
            root.id, op.root_generation, "tok-4", claimed_at=325, stale_before=205
        )
        == "stale"
    )


def test_split_conversation_db_install_and_workspace_discovery(tmp_path: Path) -> None:
    """Audit F-8.1: split-AP-DB create_all creates both tables on the conversation engine."""
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'meta.db'}",
        f"sqlite:///{tmp_path / 'conv.db'}",
    )
    with workspace_scope(7):
        root = store.create_conversation(title="split-root")
        child = store.create_conversation(title="split-child", parent_conversation_id=root.id)
        install = store.install_subtree_cancel(root.id, now=100)
        assert install.joined is False
        assert len(install.op.targets) == 2
        assert len(store.list_active_subtree_cancel_ops()) == 1
        assert store.get_subtree_cancel_op(root.id, 1) is not None
        assert child.id in {t.target_id for t in install.op.targets}

    assert 7 in store.active_subtree_cancel_workspaces()

    with pytest.raises(ConversationNotFoundError):
        store.install_subtree_cancel("00000000000000000000000000000000")
