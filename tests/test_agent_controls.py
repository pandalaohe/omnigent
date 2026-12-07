"""Unit tests for editable agent permission controls and composite Omni auto."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from omnigent.agent_controls import (
    AGENT_CONTROLS_MAX_BYTES,
    AGY_STAMPED_SETTING_LABEL_KEY,
    PERMISSION_ENTRY_LABEL_KEY,
    agy_launch_args_for_session,
    answer_native_permission,
    build_launch_fallback_plan,
    decode_permission_entry_label,
    effective_controls,
    encode_permission_entry_label,
    is_approval_skipping_entry,
    is_builtin_not_wider,
    parse_agent_controls_lenient,
    validate_agent_controls,
)
from omnigent.native.permission_modes import created_session_launch_args, inherited_permission_mode
from omnigent.server.routes._antigravity_elicitation import to_elicitation_params
from omnigent.session_default_modes import apply_mode, mode_for_concept, mode_values


def test_validate_agent_controls_accepts_sparse_valid_document() -> None:
    doc = {
        "version": 1,
        "tiers": {
            "omni-auto": {"label": "Omni auto", "answerer": "rules", "agents": "all"},
            "fast-review": {
                "label": "Fast review",
                "answerer": "rules",
                "agents": ["antigravity-native"],
            },
        },
        "agents": {
            "antigravity-native": {
                "permission": {
                    "entries": {
                        "auto": {"native": {"mode": "auto"}},
                        "omni-auto": {"base": "accept-edits"},
                    },
                    "hidden": ["plan"],
                }
            },
            "codex-native": {
                "permission": {
                    "entries": {
                        "approve-for-me": {"native": {"launch_args": ["--sandbox", "read-only"]}}
                    }
                }
            },
        },
    }
    validated = validate_agent_controls(doc)
    assert validated["version"] == 1
    assert "fast-review" in validated["tiers"]


def test_validate_agent_controls_rejects_structural_errors() -> None:
    # Over 16 KiB cap
    big_args = ["x" * 1000] * 20
    with pytest.raises(ValueError, match="16 KiB"):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {
                    "claude-native": {
                        "permission": {"entries": {"auto": {"native": {"launch_args": big_args}}}}
                    }
                },
            }
        )

    # Bare -- in launch_args
    with pytest.raises(ValueError, match="--"):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {
                    "claude-native": {
                        "permission": {
                            "entries": {"auto": {"native": {"launch_args": ["--flag", "--"]}}}
                        }
                    }
                },
            }
        )

    # Codex unknown mode id must use launch_args
    with pytest.raises(ValueError, match="use Launch arguments for this agent"):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {
                    "codex-native": {
                        "permission": {
                            "entries": {"approve-for-me": {"native": {"mode": "custom-x"}}}
                        }
                    }
                },
            }
        )

    # Composite whose base is itself a composite
    with pytest.raises(ValueError, match="composite"):
        validate_agent_controls(
            {
                "version": 1,
                "tiers": {
                    "second": {"label": "Second", "answerer": "rules", "agents": "all"},
                },
                "agents": {
                    "antigravity-native": {
                        "permission": {"entries": {"second": {"base": "omni-auto"}}}
                    }
                },
            }
        )

    # More than 8 user-defined tiers
    too_many = {
        f"tier-{i}": {"label": f"Tier {i}", "answerer": "rules", "agents": "all"} for i in range(9)
    }
    with pytest.raises(ValueError, match="8"):
        validate_agent_controls({"version": 1, "tiers": too_many})

    # Unsupported answerer kind
    with pytest.raises(ValueError, match="answerer"):
        validate_agent_controls(
            {
                "version": 1,
                "tiers": {"omni-auto": {"label": "Omni auto", "answerer": "reviewer"}},
            }
        )

    # Bad agent key shape
    with pytest.raises(ValueError, match="agent"):
        validate_agent_controls({"version": 1, "agents": {"BAD AGENT!": {}}})


def test_parse_agent_controls_lenient_ignores_malformed_keys() -> None:
    doc, warnings = parse_agent_controls_lenient({"version": 1, "agents": ["not-a-dict"]})
    assert doc["agents"] == {}
    assert warnings

    doc2, warnings2 = parse_agent_controls_lenient("not-an-object")
    assert doc2["agents"] == {}
    assert warnings2


def test_separate_tiers_and_pi_relabel_empty_document() -> None:
    ag = effective_controls("antigravity-native", None)
    ag_ids = [entry.id for entry in ag.entries]
    assert "auto" in ag_ids
    assert "omni-auto" in ag_ids
    assert ag.entry_for("auto") is not None
    assert ag.entry_for("auto").label == "Auto"
    assert ag.entry_for("auto").concept == "automatic"
    omni = ag.entry_for("omni-auto")
    assert omni is not None
    assert omni.label == "Omni auto"
    assert omni.concept == "omni-automatic"
    assert omni.base == "accept-edits"
    assert omni.answerer == "rules"
    assert omni.live_switch is True
    assert omni.source == "composite"
    assert omni.recipe_digest

    # Pi has no official Auto; its built-in auto is relabelled Omni auto with id unchanged
    pi = effective_controls("pi-native", None)
    pi_ids = [entry.id for entry in pi.entries]
    assert "auto" in pi_ids
    assert "omni-auto" not in pi_ids
    pi_auto = pi.entry_for("auto")
    assert pi_auto is not None
    assert pi_auto.label == "Omni auto"
    assert pi_auto.id == "auto"
    assert pi_auto.concept == "omni-automatic"
    assert pi_auto.answerer == "rules"
    assert pi_auto.description == (
        "Allow tools by default; the auto reviewer, then you, decide severe-risk calls;"
        " no OS sandbox"
    )
    assert pi.entry_for("omni-auto") == pi_auto
    pi_sdk_auto = effective_controls("pi", None).entry_for("auto")
    assert pi_sdk_auto is not None and pi_sdk_auto.description == pi_auto.description

    # Claude native keeps its official Auto copy; Claude SDK notes Omnigent relay pre-approval
    claude = effective_controls("claude-native", None)
    claude_ids = [entry.id for entry in claude.entries]
    assert "auto" in claude_ids
    assert "omni-auto" not in claude_ids
    assert claude.entry_for("auto") is not None
    assert claude.entry_for("auto").description == "Claude's official Auto mode"
    claude_sdk_auto = effective_controls("claude-sdk", None).entry_for("auto")
    assert claude_sdk_auto is not None
    assert claude_sdk_auto.description == (
        "Auto-runs; a classifier blocks risky actions; pre-approves Omnigent tools"
    )

    # Codex native & SDK align read-only copy with codex_approval_modes
    for codex_harness in ("codex-native", "codex"):
        ro = effective_controls(codex_harness, None).entry_for("read-only")
        assert ro is not None
        assert ro.description == (
            "Read files only; approval required to edit files or access the internet"
        )


def test_concept_translation_d3_rule() -> None:
    assert mode_for_concept("pi-native", "automatic") == "auto"
    assert mode_for_concept("pi", "automatic") == "auto"
    assert mode_for_concept("antigravity-native", "automatic") == "auto"
    assert mode_for_concept("claude-native", "automatic") == "auto"
    assert mode_for_concept("codex-native", "automatic") == "approve-for-me"

    assert mode_for_concept("antigravity-native", "omni-automatic") == "omni-auto"
    assert mode_for_concept("pi-native", "omni-automatic") == "auto"
    assert mode_for_concept("claude-native", "omni-automatic") is None


def test_overridden_ag_entry_stamps_setting_and_launch_consumes_it() -> None:
    doc = {
        "version": 1,
        "agents": {
            "antigravity-native": {
                "permission": {
                    "entries": {
                        "auto": {"native": {"mode": "custom-auto"}},
                    }
                }
            }
        },
    }
    applied = apply_mode("antigravity-native", "permission", "auto", controls_doc=doc)
    assert applied.args == ("--mode", "custom-auto")
    assert AGY_STAMPED_SETTING_LABEL_KEY in applied.labels
    assert agy_launch_args_for_session(applied.labels, (), supports_auto=False) == [
        "--mode",
        "custom-auto",
    ]
    ag = effective_controls("antigravity-native", doc)
    auto_entry = ag.entry_for("auto")
    assert auto_entry is not None
    assert auto_entry.source == "custom"
    assert "unverified" in auto_entry.marks
    assert "start_only" in auto_entry.marks
    assert auto_entry.live_switch is False


def test_ag_omni_auto_application_and_launch_args() -> None:
    assert "omni-auto" in mode_values("antigravity-native", "permission", "create")
    assert "omni-auto" in mode_values("antigravity-native", "permission", "default")
    applied = apply_mode("antigravity-native", "permission", "omni-auto")
    assert applied.tier == "accept-edits"
    assert applied.args == ("--mode", "accept-edits")
    assert PERMISSION_ENTRY_LABEL_KEY in applied.labels
    decoded = decode_permission_entry_label(applied.labels[PERMISSION_ENTRY_LABEL_KEY])
    assert decoded is not None
    assert decoded["tier"] == "omni-auto"
    assert decoded["base"] == "accept-edits"
    assert decoded["digest"]
    assert agy_launch_args_for_session(applied.labels, (), supports_auto=True) == [
        "--mode",
        "accept-edits",
    ]


def test_launch_fallback_authority_comparison() -> None:
    assert is_builtin_not_wider("manual", "automatic") is True
    assert is_builtin_not_wider("automatic", "automatic") is True
    assert is_builtin_not_wider("automatic", "read-only") is False

    # Scenario 5a: Claude default (manual) overridden to proven wider mode (acceptEdits) -> builtin
    doc_claude_known = {
        "version": 1,
        "agents": {
            "claude-native": {
                "permission": {"entries": {"default": {"native": {"mode": "acceptEdits"}}}}
            }
        },
    }
    entry_claude_known = effective_controls("claude-native", doc_claude_known).entry_for("default")
    assert entry_claude_known is not None
    assert entry_claude_known.stance == "edit-automatic"
    plan_claude_known = build_launch_fallback_plan("claude-native", entry_claude_known)
    assert plan_claude_known is not None
    assert plan_claude_known["strategy"] == "builtin"
    assert plan_claude_known["fallback_args"] == ["--permission-mode", "default"]

    # Scenario 5b: Unknown mode has unproven stance -> default_stance (never risks widening)
    doc_claude_unknown = {
        "version": 1,
        "agents": {
            "claude-native": {
                "permission": {"entries": {"default": {"native": {"mode": "future-mode"}}}}
            }
        },
    }
    entry_claude_unknown = effective_controls("claude-native", doc_claude_unknown).entry_for(
        "default"
    )
    assert entry_claude_unknown is not None
    assert entry_claude_unknown.stance == "unknown"
    plan_claude_unknown = build_launch_fallback_plan("claude-native", entry_claude_unknown)
    assert plan_claude_unknown is not None
    assert plan_claude_unknown["strategy"] == "default_stance"
    assert plan_claude_unknown["fallback_args"] == []

    # Scenario 6: Codex approve-for-me overridden to read-only args -> built-in is wider!
    doc_codex = {
        "version": 1,
        "agents": {
            "codex-native": {
                "permission": {
                    "entries": {
                        "approve-for-me": {"native": {"launch_args": ["--sandbox", "read-only"]}}
                    }
                }
            }
        },
    }
    entry_codex = effective_controls("codex-native", doc_codex).entry_for("approve-for-me")
    assert entry_codex is not None
    assert entry_codex.stance == "read-only"
    assert entry_codex.live_switch is False
    assert "start_only" in entry_codex.marks
    plan_codex = build_launch_fallback_plan("codex-native", entry_codex)
    assert plan_codex is not None
    assert plan_codex["strategy"] == "default_stance"
    assert plan_codex["fallback_args"] == []


def test_delegated_create_checks_resolved_stance() -> None:
    # Scenario 9: override tries to launder bypassPermissions under "default"
    launder_doc = {
        "version": 1,
        "agents": {
            "claude-native": {
                "permission": {"entries": {"default": {"native": {"mode": "bypassPermissions"}}}}
            }
        },
    }
    entry = effective_controls("claude-native", launder_doc).entry_for("default")
    assert entry is not None
    assert entry.stance == "full-access"
    assert is_approval_skipping_entry(entry) is True
    with pytest.raises(ValueError, match="skips approval"):
        created_session_launch_args("claude-native", "default", controls_doc=launder_doc)

    # Selecting omni-auto is allowed on AG (stance omni-automatic)
    args = created_session_launch_args("antigravity-native", "omni-auto")
    assert args == ["--mode", "accept-edits"]

    # Overriding omni-auto base to full is refused for delegated creates
    full_base_doc = {
        "version": 1,
        "agents": {
            "antigravity-native": {"permission": {"entries": {"omni-auto": {"base": "full"}}}}
        },
    }
    with pytest.raises(ValueError, match="skips approval"):
        created_session_launch_args("antigravity-native", "omni-auto", controls_doc=full_base_doc)


def test_inherited_permission_mode_respects_concepts() -> None:
    assert inherited_permission_mode("claude-native", "auto", "codex-native") == "approve-for-me"
    assert inherited_permission_mode("claude-native", "auto", "antigravity-native") == "auto"
    assert inherited_permission_mode("claude-native", "auto", "pi-native") == "auto"


def test_answer_native_permission_omni_auto_rules() -> None:
    from omnigent.server.permission_tiers import ConfirmedPermissionState

    ag = effective_controls("antigravity-native", None)
    omni = ag.entry_for("omni-auto")
    assert omni is not None
    ready_labels = ConfirmedPermissionState("accept-edits", 1, "ready").labels(
        "antigravity-native"
    )
    conv = SimpleNamespace(
        id="conv_test_ag",
        labels={
            **ready_labels,
            "omnigent.antigravity_native.permission_tier": "accept-edits",
            PERMISSION_ENTRY_LABEL_KEY: encode_permission_entry_label(omni),
        },
        terminal_launch_args=["--mode", "accept-edits"],
    )

    # 0. Unconfirmed or switching/blocked base -> ask_user
    benign_params = to_elicitation_params(
        {
            "kind": "permission",
            "trajectory_id": "traj-1",
            "step_index": 2,
            "spec": {
                "resource": {"action": "command", "target": "pwd"},
                "persistSuggestionType": "PERSIST_SUGGESTION_TYPE_SUGGESTED",
                "suggestedPersistPattern": "pwd",
                "actionDescription": "Running pwd command",
            },
        }
    )
    unconfirmed_conv = SimpleNamespace(
        id="conv_unconfirmed",
        labels={
            "omnigent.antigravity_native.permission_tier": "accept-edits",
            PERMISSION_ENTRY_LABEL_KEY: encode_permission_entry_label(omni),
        },
        terminal_launch_args=["--mode", "accept-edits"],
    )
    verdict = answer_native_permission(unconfirmed_conv, None, benign_params)
    assert verdict.decision == "ask_user" and verdict.reason == "base_not_confirmed"
    assert verdict.severe_floor_ask is None

    switching_labels = ConfirmedPermissionState("accept-edits", 1, "switching", "tx1").labels(
        "antigravity-native"
    )
    switching_conv = SimpleNamespace(
        id="conv_switching",
        labels={
            **switching_labels,
            "omnigent.antigravity_native.permission_tier": "accept-edits",
            PERMISSION_ENTRY_LABEL_KEY: encode_permission_entry_label(omni),
        },
        terminal_launch_args=["--mode", "accept-edits"],
    )
    verdict = answer_native_permission(switching_conv, None, benign_params)
    assert verdict.decision == "ask_user" and verdict.reason == "base_not_confirmed"
    assert verdict.severe_floor_ask is None

    # 1. Normal workspace command on confirmed ready base -> allow_once
    verdict = answer_native_permission(conv, None, benign_params)
    assert verdict.decision == "allow_once", verdict.reason
    assert verdict.severe_floor_ask is None

    # 1b. URL-mode or non-empty requestedSchema elicitation -> ask_user
    url_params = {
        **benign_params.model_dump(),
        "mode": "url",
        "url": "https://example.com/auth",
    }
    verdict = answer_native_permission(conv, None, url_params)
    assert verdict.decision == "ask_user" and verdict.reason == "non_form_elicitation"
    assert verdict.severe_floor_ask is None

    schema_params = {
        **benign_params.model_dump(),
        "requestedSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
    }
    verdict = answer_native_permission(conv, None, schema_params)
    assert verdict.decision == "ask_user" and verdict.reason == "structured_schema"
    assert verdict.severe_floor_ask is None

    # 2. Severe floor-matched command on omni-automatic composite -> typed ask_severe_floor
    severe_params = to_elicitation_params(
        {
            "kind": "permission",
            "trajectory_id": "traj-1",
            "step_index": 3,
            "spec": {
                "resource": {"action": "command", "target": "rm -rf /"},
                "actionDescription": "Deleting root",
            },
        }
    )
    verdict = answer_native_permission(conv, None, severe_params)
    assert verdict.decision == "ask_severe_floor"
    assert verdict.reason == "severe_floor_match"
    assert verdict.severe_floor_ask is not None
    assert verdict.severe_floor_ask.tier_id == "omni-auto"
    assert verdict.severe_floor_ask.base_tier == "accept-edits"
    assert verdict.severe_floor_ask.recipe_digest == omni.recipe_digest
    assert verdict.severe_floor_ask.tier_revision == 1
    assert verdict.severe_floor_ask.concept == "omni-automatic"
    assert verdict.severe_floor_ask.command == "rm -rf /"
    assert verdict.severe_floor_ask.action_description == "Deleting root"
    # Recipe answerer and digest remain unchanged for backwards compatibility.
    assert omni.answerer == "rules"

    # 3. Ask question -> ask_user (not on positive list)
    ask_params = to_elicitation_params(
        {
            "kind": "ask_question",
            "trajectory_id": "traj-1",
            "step_index": 4,
            "spec": {
                "questions": [{"question": "Pick one", "options": [{"id": "1", "text": "A"}]}]
            },
        }
    )
    verdict = answer_native_permission(conv, None, ask_params)
    assert verdict.decision == "ask_user"
    assert verdict.severe_floor_ask is None

    # 4. Non-command permission prompt -> ask_user
    edit_params = to_elicitation_params(
        {
            "kind": "permission",
            "trajectory_id": "traj-1",
            "step_index": 5,
            "spec": {
                "resource": {"action": "file_edit", "target": "/tmp/file.txt"},
                "actionDescription": "Editing file",
            },
        }
    )
    verdict = answer_native_permission(conv, None, edit_params)
    assert verdict.decision == "ask_user"
    assert verdict.severe_floor_ask is None

    # 5. Scenario 12: tier edited while session in use -> digest/base mismatch -> ask_user
    changed_doc = {
        "version": 1,
        "agents": {
            "antigravity-native": {"permission": {"entries": {"omni-auto": {"base": "ask"}}}}
        },
    }
    verdict = answer_native_permission(conv, changed_doc, benign_params)
    assert verdict.decision == "ask_user"
    assert verdict.reason in {"composite_recipe_changed", "recipe_digest_mismatch"}
    assert verdict.severe_floor_ask is None

    # 5b. Base native entry changed while base id stayed "accept-edits" -> recipe_digest_mismatch
    digest_changed_doc = {
        "version": 1,
        "agents": {
            "antigravity-native": {
                "permission": {"entries": {"accept-edits": {"native": {"mode": "custom-edit"}}}}
            }
        },
    }
    verdict = answer_native_permission(conv, digest_changed_doc, benign_params)
    assert verdict.decision == "ask_user"
    assert verdict.reason == "recipe_digest_mismatch"
    assert verdict.severe_floor_ask is None

    # 6. Confirmed native mode mismatch -> ask_user
    mismatched_conv = SimpleNamespace(
        labels={
            "omnigent.antigravity_native.permission_tier": "plan",
            PERMISSION_ENTRY_LABEL_KEY: encode_permission_entry_label(omni),
        },
        terminal_launch_args=["--mode", "plan"],
    )
    verdict = answer_native_permission(mismatched_conv, None, benign_params)
    assert verdict.decision == "ask_user"
    assert verdict.severe_floor_ask is None

    # 7. Corrupted/missing/bool revision -> base_not_confirmed (never defaults to 1)
    for bad_state in (
        json.dumps({"tier": "accept-edits", "status": "ready"}),
        json.dumps({"tier": "accept-edits", "revision": "bad", "status": "ready"}),
        json.dumps({"tier": "accept-edits", "revision": 0, "status": "ready"}),
        json.dumps({"tier": "accept-edits", "revision": True, "status": "ready"}),
    ):
        bad_rev_conv = SimpleNamespace(
            id="conv_bad_rev",
            labels={
                "omnigent.permission_tier.state": bad_state,
                "omnigent.antigravity_native.permission_tier": "accept-edits",
                PERMISSION_ENTRY_LABEL_KEY: encode_permission_entry_label(omni),
            },
            terminal_launch_args=["--mode", "accept-edits"],
        )
        verdict = answer_native_permission(bad_rev_conv, None, severe_params)
        assert verdict.decision == "ask_user" and verdict.reason == "base_not_confirmed"
        assert verdict.severe_floor_ask is None


def test_agent_controls_utf8_size_boundary_and_malformed_answerer() -> None:
    # Malformed non-string answerer (list) warns without TypeError
    parsed, warnings = parse_agent_controls_lenient({"tiers": {"omni-auto": {"answerer": []}}})
    assert "answerer" not in parsed["tiers"]["omni-auto"]
    assert any("answerer" in w for w in warnings)

    # Codex equals-form read-only arg is classified accurately (never widens fallback)
    codex_ro = {
        "version": 1,
        "agents": {
            "codex-native": {
                "permission": {
                    "entries": {
                        "approve-for-me": {"native": {"launch_args": ["--sandbox=read-only"]}}
                    }
                }
            }
        },
    }
    entry = effective_controls("codex-native", codex_ro).entry_for("approve-for-me")
    assert entry is not None
    assert entry.stance == "read-only"
    plan = build_launch_fallback_plan("codex-native", entry)
    assert plan is not None and plan["strategy"] == "default_stance"

    # Unrecognized launch flag gets unknown stance -> refused for delegated create
    unknown_flag_doc = {
        "version": 1,
        "agents": {
            "codex-native": {
                "permission": {
                    "entries": {"approve-for-me": {"native": {"launch_args": ["--custom-flag=1"]}}}
                }
            }
        },
    }
    unknown_entry = effective_controls("codex-native", unknown_flag_doc).entry_for(
        "approve-for-me"
    )
    assert unknown_entry is not None and unknown_entry.stance == "unknown"
    with pytest.raises(ValueError, match="skips approval"):
        created_session_launch_args(
            "codex-native", "approve-for-me", controls_doc=unknown_flag_doc
        )

    # Composite over mode-overridden base uses the overridden mode in launch args & fallback plan
    overridden_base_doc = {
        "version": 1,
        "agents": {
            "antigravity-native": {
                "permission": {"entries": {"accept-edits": {"native": {"mode": "plan"}}}}
            }
        },
    }
    omni_custom = effective_controls("antigravity-native", overridden_base_doc).entry_for(
        "omni-auto"
    )
    assert omni_custom is not None
    from omnigent.agent_controls import agy_native_args_for_entry

    assert omni_custom.mode == "plan"
    assert omni_custom.live_switch is False
    assert agy_native_args_for_entry(omni_custom) == ["--mode", "plan"]
    assert build_launch_fallback_plan("antigravity-native", omni_custom) is not None

    # Encoded UTF-8 boundary check: 16 KiB exact fits; 16 KiB + 1 byte fails
    pad_len = AGENT_CONTROLS_MAX_BYTES - len(
        json.dumps(
            {
                "agents": {
                    "claude-native": {
                        "permission": {"entries": {"auto": {"native": {"mode": ""}}}}
                    }
                },
                "version": 1,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    fitting = {
        "version": 1,
        "agents": {
            "claude-native": {
                "permission": {"entries": {"auto": {"native": {"mode": "a" * pad_len}}}}
            }
        },
    }
    validate_agent_controls(fitting)
    too_big = {
        "version": 1,
        "agents": {
            "claude-native": {
                "permission": {"entries": {"auto": {"native": {"mode": "a" * (pad_len + 1)}}}}
            }
        },
    }
    with pytest.raises(ValueError, match="16 KiB"):
        validate_agent_controls(too_big)


def test_replace_claude_permission_args() -> None:
    from omnigent.agent_controls import replace_claude_permission_args

    assert replace_claude_permission_args(
        ["--model", "opus", "--permission-mode", "badMode", "--verbose"],
        ["--permission-mode", "auto"],
    ) == ["--model", "opus", "--verbose", "--permission-mode", "auto"]
    assert replace_claude_permission_args(
        ["--dangerously-skip-permissions", "--permission-mode=plan", "--print"],
        [],
    ) == ["--print"]


def test_allow_terminals_validation_lenient_parse_and_snapshot() -> None:
    from omnigent.agent_controls import (
        agent_controls_snapshot,
        allow_terminals_for_agent,
        parse_agent_controls_lenient,
        validate_agent_controls,
    )

    # Default is on for every harness when absent or unreadable.
    assert allow_terminals_for_agent("pi-native", None) is True
    assert allow_terminals_for_agent("claude-native", {"version": 1}) is True

    # Sparse validation: False persists even without permission overrides; True is omitted.
    off_doc = validate_agent_controls(
        {
            "version": 1,
            "agents": {
                "pi-native": {"allow_terminals": False},
                "claude-native": {"allow_terminals": True},
                "acp:custom-agent": {"allow_terminals": False},
            },
        }
    )
    assert off_doc == {
        "version": 1,
        "agents": {
            "pi-native": {"allow_terminals": False},
            "acp:custom-agent": {"allow_terminals": False},
        },
    }

    assert allow_terminals_for_agent("pi-native", off_doc) is False
    assert allow_terminals_for_agent("native-pi", off_doc) is False
    assert allow_terminals_for_agent("pi", off_doc) is True
    assert allow_terminals_for_agent("claude-native", off_doc) is True
    assert allow_terminals_for_agent("acp:custom-agent", off_doc) is False
    assert allow_terminals_for_agent("acp:other-agent", off_doc) is True

    # Reject non-boolean values strictly (including ints 0/1).
    for bad in ("false", 0, 1, None):
        with pytest.raises(ValueError, match="allow_terminals must be a boolean"):
            validate_agent_controls(
                {"version": 1, "agents": {"pi-native": {"allow_terminals": bad}}}
            )

    # Lenient parse keeps allow_terminals: False without permission and ignores malformed values.
    parsed, warnings = parse_agent_controls_lenient(
        {
            "version": 1,
            "agents": {
                "pi-native": {"allow_terminals": False},
                "codex-native": {"allow_terminals": "no"},
            },
        }
    )
    assert parsed["agents"] == {"pi-native": {"allow_terminals": False}}
    assert any("allow_terminals" in w for w in warnings)

    # Snapshot exposes allow_terminals per agent without falsely marking permission customized.
    snap = agent_controls_snapshot(off_doc)
    assert snap["agents"]["pi-native"]["allow_terminals"] is False
    assert snap["agents"]["pi-native"]["customized"] is False
    assert snap["agents"]["claude-native"]["allow_terminals"] is True
    assert snap["agents"]["acp:custom-agent"]["allow_terminals"] is False

    unreadable_snap = agent_controls_snapshot(off_doc, unreadable=True)
    assert unreadable_snap["agents"]["pi-native"]["allow_terminals"] is True


def test_model_map_validation_lenient_parse_effective_and_snapshot() -> None:
    from omnigent.agent_controls import (
        agent_controls_snapshot,
        effective_controls,
        parse_agent_controls_lenient,
        validate_agent_controls,
    )

    doc = validate_agent_controls(
        {
            "version": 1,
            "agents": {
                "antigravity-native": {
                    "model": {
                        "map": {
                            "  claude-opus  ": "  claude-opus-5-5-high  ",
                            "claude-sonnet": "gemini-4-neon-high",
                            "same-model": "same-model",
                        }
                    }
                },
                "acp:custom-agent": {
                    "model": {
                        "map": {
                            "smart": "vendor/model-x",
                        }
                    }
                },
                "codex-native": {
                    "model": {
                        "map": {
                            "noop": "noop",
                        }
                    }
                },
            },
        }
    )
    assert doc == {
        "version": 1,
        "agents": {
            "antigravity-native": {
                "model": {
                    "map": {
                        "claude-opus": "claude-opus-5-5-high",
                        "claude-sonnet": "gemini-4-neon-high",
                    }
                }
            },
            "acp:custom-agent": {"model": {"map": {"smart": "vendor/model-x"}}},
        },
    }

    # Exact-match, case-sensitive, single-pass (no chaining).
    ag = effective_controls("antigravity-native", doc)
    assert ag.map_model("claude-opus") == "claude-opus-5-5-high"
    assert ag.map_model("Claude-Opus") == "Claude-Opus"
    assert ag.map_model("unlisted") == "unlisted"
    # Alias lookup finds canonical agent controls; ACP namespace stays isolated.
    assert effective_controls("agy-native", doc).map_model("claude-opus") == "claude-opus-5-5-high"
    assert effective_controls("acp:custom-agent", doc).map_model("smart") == "vendor/model-x"
    assert effective_controls("acp:other-agent", doc).map_model("smart") == "smart"

    # Refuse chained rules and cycles with clear messages.
    with pytest.raises(ValueError, match="B is itself mapped; map A straight to the final model"):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {"codex-native": {"model": {"map": {"A": "B", "B": "C"}}}},
            }
        )
    with pytest.raises(
        ValueError,
        match="B is itself mapped and forms a cycle with A; map A straight to the final model",
    ):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {"codex-native": {"model": {"map": {"A": "B", "B": "A"}}}},
            }
        )

    # Reject bad model sections / keys / targets / duplicate keys after trim.
    bad_docs = [
        {"version": 1, "agents": {"pi-native": {"model": "not-an-object"}}},
        {"version": 1, "agents": {"pi-native": {"model": {"extra": {}}}}},
        {"version": 1, "agents": {"pi-native": {"model": {"map": []}}}},
        {"version": 1, "agents": {"pi-native": {"model": {"map": {"bad id": "x"}}}}},
        {"version": 1, "agents": {"pi-native": {"model": {"map": {"a": "-flag"}}}}},
        {"version": 1, "agents": {"pi-native": {"model": {"map": {"a": "b; rm -rf /"}}}}},
        {
            "version": 1,
            "agents": {"pi-native": {"model": {"map": {"dup": "one", " dup ": "two"}}}},
        },
    ]
    for bad in bad_docs:
        with pytest.raises(ValueError):
            validate_agent_controls(bad)

    # Lenient parse keeps good mappings while warning on bad ones and legacy chains.
    parsed, warnings = parse_agent_controls_lenient(
        {
            "version": 1,
            "agents": {
                "pi-native": {
                    "model": {
                        "map": {
                            "fast": "model-fast",
                            "alias-a": "fast",
                            "bad id": "model-x",
                            "other": "--inject",
                        }
                    }
                },
                "codex-native": {"model": "broken"},
            },
        }
    )
    assert parsed["agents"] == {"pi-native": {"model": {"map": {"fast": "model-fast"}}}}
    assert effective_controls("pi-native", parsed).map_model("alias-a") == "alias-a"
    assert effective_controls("pi-native", parsed).map_model("fast") == "model-fast"
    assert any("Ignored chained" in warning for warning in warnings)
    assert len(warnings) >= 4

    # Snapshot exposes model_map, model_customized, model_failures
    # separately from permission customized.
    doc_with_failure = {
        **doc,
        "failures": {
            "antigravity-native": {
                "model:claude-opus": {
                    "host": "host-a",
                    "date": "2026-12-02",
                    "message": "Invalid model selection",
                },
                "model:stale": {
                    "host": "host-a",
                    "date": "2026-12-01",
                    "message": "Should be hidden when stale",
                },
            }
        },
    }
    snap = agent_controls_snapshot(doc_with_failure)
    ag_snap = snap["agents"]["antigravity-native"]
    assert ag_snap["customized"] is False
    assert ag_snap["model_customized"] is True
    assert ag_snap["model_map"] == {
        "claude-opus": "claude-opus-5-5-high",
        "claude-sonnet": "gemini-4-neon-high",
    }
    assert ag_snap["model_failures"] == {
        "claude-opus": {
            "host": "host-a",
            "date": "2026-12-02",
            "message": "Invalid model selection",
        }
    }
    acp_snap = snap["agents"]["acp:custom-agent"]
    assert acp_snap["model_customized"] is True
    assert acp_snap["model_map"] == {"smart": "vendor/model-x"}

    unreadable_model_snap = agent_controls_snapshot(doc_with_failure, unreadable=True)
    assert unreadable_model_snap["agents"]["antigravity-native"]["model_customized"] is False
    assert unreadable_model_snap["agents"]["antigravity-native"]["model_map"] == {}


def test_model_map_refuses_alias_equivalent_chain_and_skips_lenient() -> None:
    from omnigent.agent_controls import (
        agent_controls_snapshot,
        effective_controls,
        parse_agent_controls_lenient,
        validate_agent_controls,
    )
    from omnigent.models.model_reference import provider_groups

    groups = provider_groups([("old", "new")])
    with pytest.raises(
        ValueError,
        match=r"old/B \(alias of new/B\) is itself mapped; map A straight to the final",
    ):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {"codex": {"model": {"map": {"A": "old/B", "new/B": "C"}}}},
            },
            provider_groups=groups,
        )

    with pytest.raises(ValueError, match="cycle"):
        validate_agent_controls(
            {
                "version": 1,
                "agents": {"codex": {"model": {"map": {"old/A": "new/B", "old/B": "new/A"}}}},
            },
            provider_groups=groups,
        )

    stale_doc = {
        "version": 1,
        "agents": {"codex": {"model": {"map": {"A": "old/B", "new/B": "C"}}}},
    }
    parsed, warnings = parse_agent_controls_lenient(stale_doc, provider_groups=groups)
    assert parsed["agents"] == {"codex": {"model": {"map": {"new/B": "C"}}}}
    assert any("Ignored chained" in warning for warning in warnings)
    assert effective_controls("codex", stale_doc, provider_groups=groups).map_model("A") == "A"
    assert effective_controls("codex", stale_doc, provider_groups=groups).map_model("new/B") == "C"
    snap = agent_controls_snapshot(stale_doc, provider_groups=groups)
    assert snap["agents"]["codex"]["model_map"] == {"new/B": "C"}
