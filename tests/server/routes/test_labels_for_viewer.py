"""Unit tests for ``_labels_for_viewer`` label-family collapsing.

Two dynamic-suffix families are stored under indexed/per-user keys but presented
on the wire as one canonical bare key so clients read the same key they write:
per-user pins (``omnigent.pinned.<user>``) and per-repo sandbox workspaces
(``omnigent.sandbox.repo.<index>``). The repo collapse is load-bearing for the
fork dialog, which reads the bare key — without it, forking a session created
after per-repo storage would see no repo and clone an empty sandbox.

The artifact-link secret must never be presented: it signs the session's
artifact capability URLs, so a viewer holding it could forge links.
"""

from __future__ import annotations

from omnigent.entities import Conversation
from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY
from omnigent.server.routes._sessions.helpers import _child_session_summary_from_conversation
from omnigent.server.routes._sessions.orchestration import _labels_for_viewer
from omnigent.session_wait import WAIT_META_KEY, WAIT_SPEC_KEY, WAIT_STATE_KEY
from omnigent.stores.conversation_store import (
    ARTIFACT_LINK_KEY_LABEL,
    drop_server_secret_labels,
    muted_label_key,
    pinned_label_key,
)


def test_collapses_per_repo_labels_to_the_bare_space_joined_key() -> None:
    """Per-index repo labels present as one bare key, ordered, space-joined."""
    labels = {
        f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
        f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
        "kept": "yes",
    }
    viewer = _labels_for_viewer(labels, "alice@example.com")
    assert viewer[MANAGED_REPO_LABEL_KEY] == (
        "https://github.com/org/api#main https://github.com/org/web"
    )
    # The internal per-index keys never reach the wire.
    assert not any(k.startswith(f"{MANAGED_REPO_LABEL_KEY}.") for k in viewer)
    assert viewer["kept"] == "yes"


def test_no_repo_labels_leaves_no_bare_key() -> None:
    """A session with no sandbox repos exposes no sandbox-repo label."""
    viewer = _labels_for_viewer({"kept": "yes"}, None)
    assert MANAGED_REPO_LABEL_KEY not in viewer
    assert viewer == {"kept": "yes"}


def test_still_collapses_the_pin_family() -> None:
    """The added repo collapse doesn't regress the per-user pin collapse."""
    labels = {
        pinned_label_key("alice@example.com"): "1721760000000",
        pinned_label_key("bob@example.com"): "1721760001000",
    }
    viewer = _labels_for_viewer(labels, "alice@example.com")
    # This viewer's pin surfaces as the canonical bare key; others' don't leak.
    assert viewer.get("omnigent.pinned") == "1721760000000"
    assert not any(k.startswith("omnigent.pinned.") for k in viewer)


def test_drops_the_artifact_link_secret() -> None:
    """The per-session artifact-link key must never reach a viewer — it signs
    every artifact URL of the session, so a holder could forge links."""
    viewer = _labels_for_viewer(
        {ARTIFACT_LINK_KEY_LABEL: "signing-secret", "kept": "yes"},
        None,
    )

    assert ARTIFACT_LINK_KEY_LABEL not in viewer
    assert viewer == {"kept": "yes"}


def test_collapses_the_mute_family_to_the_viewers_own_mute() -> None:
    """Only this viewer's mute surfaces, as the bare key; another user's never leaks."""
    labels = {muted_label_key("bob@example.com"): "1"}
    assert _labels_for_viewer(labels, "alice@example.com") == {}
    labels[muted_label_key("alice@example.com")] = "1"
    assert _labels_for_viewer(labels, "alice@example.com") == {"omnigent.muted": "1"}


def test_drops_executable_wait_specs_but_keeps_display_metadata_and_state() -> None:
    """A viewer sees the wait's metadata/state for display, never the spec.

    ``WAIT_SPEC_KEY`` (and its chunked ``WAIT_SPEC_KEY.N`` siblings) names a
    probed process/file/command, so presenting it would leak an executable
    record and let a copied snapshot re-seed a wait. The display metadata and
    the state record are inert and stay.
    """
    labels = {
        WAIT_SPEC_KEY: '{"kind":"process","pid":1}',
        f"{WAIT_SPEC_KEY}.0": "first chunk",
        f"{WAIT_SPEC_KEY}.1": "second chunk",
        WAIT_META_KEY: '{"label":"waiting on build"}',
        WAIT_STATE_KEY: '{"status":"waiting"}',
        "kept": "yes",
    }
    viewer = _labels_for_viewer(labels, None)

    assert WAIT_SPEC_KEY not in viewer
    assert not any(k.startswith(f"{WAIT_SPEC_KEY}.") for k in viewer)
    assert viewer[WAIT_META_KEY] == '{"label":"waiting on build"}'
    assert viewer[WAIT_STATE_KEY] == '{"status":"waiting"}'
    assert viewer["kept"] == "yes"


def test_drop_server_secret_labels_always_strips_wait_specs() -> None:
    """The shared boundary helper strips specs so every caller inherits the rule."""
    labels = {
        WAIT_SPEC_KEY: '{"kind":"command"}',
        f"{WAIT_SPEC_KEY}.0": "first chunk",
        WAIT_META_KEY: "meta",
        WAIT_STATE_KEY: "state",
        ARTIFACT_LINK_KEY_LABEL: "signing-secret",
        "kept": "yes",
    }
    assert drop_server_secret_labels(labels) == {
        WAIT_META_KEY: "meta",
        WAIT_STATE_KEY: "state",
        "kept": "yes",
    }


def test_child_session_summary_never_exposes_wait_specs() -> None:
    """The child rail's summary is built from the shared boundary helper."""
    conv = Conversation(
        id="conv_child1",
        created_at=1,
        updated_at=2,
        root_conversation_id="conv_child1",
        labels={
            WAIT_SPEC_KEY: '{"kind":"process","pid":1}',
            f"{WAIT_SPEC_KEY}.0": "first chunk",
            WAIT_META_KEY: "meta",
            WAIT_STATE_KEY: "state",
        },
    )
    summary = _child_session_summary_from_conversation(conv, "conv_parent", None)
    assert WAIT_SPEC_KEY not in summary.labels
    assert not any(key.startswith(f"{WAIT_SPEC_KEY}.") for key in summary.labels)
    assert summary.labels[WAIT_META_KEY] == "meta"
    assert summary.labels[WAIT_STATE_KEY] == "state"


def test_labels_for_viewer_keeps_ordinary_and_drops_server_owned_keys() -> None:
    """Fast-path ordinary labels pass unchanged while restart/quota keys are stripped."""
    ordinary = {"team": "platform", "omnigent.codex_native.bridge_id": "bridge-alpha"}
    assert _labels_for_viewer(ordinary, "alice@example.com") == ordinary
    mixed = {
        **ordinary,
        "omnigent.restart_resume": "1",
        "omnigent.quota_resume": "pending",
        "omnigent.quota_resume.state": "waiting",
        pinned_label_key("alice@example.com"): "123",
    }
    viewer = _labels_for_viewer(mixed, "alice@example.com")
    assert viewer == {**ordinary, "omnigent.pinned": "123"}
