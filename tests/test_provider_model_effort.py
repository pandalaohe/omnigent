"""Regression checks for provider-qualified Pi and exact AG ACP catalog effort lookup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.routes._session_create_validation import require_session_effort
from omnigent.server.session_choice import parse_session_choice
from omnigent.server.session_choice_preview import validate_link_efforts
from omnigent.util.reasoning_effort import resolve_model_effort_support


def test_pi_catalog_preserves_provider_on_same_name_models() -> None:
    first = {"id": "alpha/shared", "model": "shared", "efforts": ["high", "xhigh"]}
    second_empty = {"id": "beta/shared", "model": "shared", "efforts": []}
    second_alt = {"id": "beta/shared", "model": "shared", "efforts": ["low", "high"]}

    for harness in ("pi", "pi-native", "native-pi"):
        for second, expected_beta in (
            (second_empty, (False, frozenset(), "none_supported")),
            (second_alt, (True, frozenset({"low", "high"}), None)),
        ):
            for rows in ([first, second], [second, first]):
                alpha = resolve_model_effort_support(harness, "alpha/shared", catalog_models=rows)
                beta = resolve_model_effort_support(harness, "beta/shared", catalog_models=rows)
                assert alpha.requires_effort and alpha.supported_efforts == {"high", "xhigh"}
                assert beta.requires_effort is expected_beta[0]
                assert beta.supported_efforts == expected_beta[1]
                assert beta.source_when_omitted == expected_beta[2]
                for model in ("shared", "other/shared"):
                    missing = resolve_model_effort_support(harness, model, catalog_models=rows)
                    assert missing.source_when_omitted == "unknown"

        disabled = resolve_model_effort_support(
            harness,
            "beta/disabled",
            catalog_models=[{"id": "beta/disabled", "reasoning": False, "efforts": ["high"]}],
        )
        assert not disabled.requires_effort and disabled.source_when_omitted == "none_supported"

        off_only = resolve_model_effort_support(
            harness,
            "beta/off-only",
            catalog_models=[{"id": "beta/off-only", "efforts": ["off", "none"]}],
        )
        assert not off_only.requires_effort and off_only.source_when_omitted == "none_supported"

        silent = resolve_model_effort_support(
            harness,
            "beta/silent",
            catalog_models=[{"id": "alpha/silent", "efforts": ["high"]}, {"id": "beta/silent"}],
        )
        assert not silent.requires_effort and silent.source_when_omitted == "unknown"

        unique = resolve_model_effort_support(harness, "shared", catalog_models=[first])
        assert unique.supported_efforts == {"high", "xhigh"}

        prefixed = {"id": "alpha/shared", "efforts": ["high"]}
        bare = {"id": "shared", "efforts": ["low"]}
        for rows in ([prefixed, bare], [bare, prefixed]):
            exact_bare = resolve_model_effort_support(harness, "shared", catalog_models=rows)
            assert exact_bare.supported_efforts == {"low"}

        gateway = {"id": "shared", "model": "gateway/shared", "efforts": ["low", "high"]}
        with pytest.raises(OmnigentError) as error:
            require_session_effort(
                agent_label="agent",
                harness=harness,
                model="gateway/shared",
                reasoning_effort=None,
                effort_source=None,
                catalog_models=[gateway],
                enforce=True,
            )
        assert error.value.code == ErrorCode.INVALID_INPUT
        assert (
            resolve_model_effort_support(
                harness, "gateway/shared", catalog_models=[gateway, gateway]
            ).source_when_omitted
            == "unknown"
        )

        # A row with a nested slash must not match shorter provider/model queries.
        nested_rows = [
            {
                "id": "alpha/beta/shared",
                "model": "beta/shared",
                "slug": "shared",
                "efforts": ["high"],
            }
        ]
        for missing_model in ("beta/shared", "shared"):
            nested = resolve_model_effort_support(
                harness, missing_model, catalog_models=nested_rows
            )
            assert nested.source_when_omitted == "unknown"
        exact_nested = resolve_model_effort_support(
            harness, "alpha/beta/shared", catalog_models=nested_rows
        )
        assert exact_nested.supported_efforts == {"high"}

        no_id = resolve_model_effort_support(
            harness, "beta/shared", catalog_models=[{"model": "beta/shared", "efforts": ["high"]}]
        )
        assert no_id.supported_efforts == {"high"}

        # Exact id beats ID-less fallback rows, and duplicate fallbacks stay unknown.
        fallback_empty = {"model": "beta/shared", "efforts": []}
        exact_id = {"id": "beta/shared", "efforts": ["high"]}
        for rows in ([fallback_empty, exact_id], [exact_id, fallback_empty]):
            preferred = resolve_model_effort_support(harness, "beta/shared", catalog_models=rows)
            assert preferred.requires_effort and preferred.supported_efforts == {"high"}
        fallback_low = {"model": "beta/shared", "efforts": ["low"]}
        fallback_high = {"model": "beta/shared", "efforts": ["high"]}
        for rows in ([fallback_low, fallback_high], [fallback_high, fallback_low]):
            ambiguous = resolve_model_effort_support(harness, "beta/shared", catalog_models=rows)
            assert not ambiguous.requires_effort and ambiguous.source_when_omitted == "unknown"

        for rows in ([first, second_empty], [second_empty, first]):
            try:
                require_session_effort(
                    agent_label="agent",
                    harness=harness,
                    model="alpha/shared",
                    reasoning_effort=None,
                    effort_source=None,
                    catalog_models=rows,
                    enforce=True,
                )
            except OmnigentError as exc:
                assert exc.code == ErrorCode.INVALID_INPUT
                assert "high" in str(exc) and "xhigh" in str(exc)
            else:
                raise AssertionError(f"Expected OmnigentError for {harness} alpha/shared")
            assert require_session_effort(
                agent_label="agent",
                harness=harness,
                model="beta/shared",
                reasoning_effort=None,
                effort_source=None,
                catalog_models=rows,
                enforce=True,
            ) == (None, "none_supported")


def test_ag_acp_catalog_requires_exact_model_id() -> None:
    pairs = [
        (
            {"id": "other/neon", "efforts": ["low"]},
            {"id": "neon", "efforts": ["low", "medium", "high", "xhigh"], "isActive": True},
            "neon",
            (True, frozenset({"low", "medium", "high", "xhigh"}), None),
        ),
        (
            {"id": "alias-row", "model": "neon", "efforts": []},
            {"id": "neon", "efforts": ["low", "medium", "high", "xhigh"], "isActive": True},
            "neon",
            (True, frozenset({"low", "medium", "high", "xhigh"}), None),
        ),
        (
            {"id": "other/carbon", "efforts": ["xhigh"]},
            {"id": "carbon", "efforts": [], "start_efforts": ["low", "medium", "high"]},
            "carbon",
            (True, frozenset({"low", "medium", "high"}), None),
        ),
        (
            {"id": "other/empty", "efforts": ["high"]},
            {"id": "empty", "efforts": []},
            "empty",
            (False, frozenset(), "none_supported"),
        ),
        (
            {"id": "other/empty-start", "efforts": ["high"]},
            {"id": "empty-start", "start_efforts": []},
            "empty-start",
            (False, frozenset(), "none_supported"),
        ),
        (
            {"id": "other/disabled", "efforts": ["high"]},
            {"id": "disabled", "reasoning": False, "efforts": ["high"]},
            "disabled",
            (False, frozenset(), "none_supported"),
        ),
        (
            {"id": "other/silent", "efforts": ["high"]},
            {"id": "silent"},
            "silent",
            (False, frozenset(), "unknown"),
        ),
        (
            {"id": "neon.v1", "efforts": []},
            {"id": "neon-v1", "efforts": ["high"]},
            "neon-v1",
            (True, frozenset({"high"}), None),
        ),
    ]

    for harness in ("ag-acp", "acp:ag-acp", "AG-ACP"):
        for decoy, exact, model, expected in pairs:
            for rows in ([decoy, exact], [exact, decoy]):
                got = resolve_model_effort_support(harness, model, catalog_models=rows)
                assert got.requires_effort is expected[0]
                assert got.supported_efforts == expected[1]
                assert got.source_when_omitted == expected[2]

        missing = resolve_model_effort_support(
            harness, "missing", catalog_models=[{"id": "other/missing", "efforts": ["high"]}]
        )
        assert not missing.requires_effort and missing.source_when_omitted == "unknown"

        allow = resolve_model_effort_support(
            harness,
            "gemini-pro-orchestrator-neon",
            catalog_models=[{"id": "gemini-pro-orchestrator-neon", "efforts": ["high"]}],
        )
        assert not allow.requires_effort and allow.source_when_omitted == "allowlist"

        default_row = resolve_model_effort_support(
            harness,
            None,
            catalog_models=[
                {"id": "other", "efforts": ["low"]},
                {"id": "neon", "efforts": ["high"], "isDefault": True},
            ],
        )
        assert default_row.requires_effort and default_row.supported_efforts == {"high"}

        if harness == "AG-ACP":
            for missing_catalog in (None, [{"id": "silent", "isDefault": True}]):
                default_missing = resolve_model_effort_support(
                    harness, None, catalog_models=missing_catalog
                )
                assert (
                    not default_missing.requires_effort
                    and default_missing.source_when_omitted == "none_supported"
                )

        for rows in (
            [
                {"id": "other/empty", "efforts": ["high"]},
                {"id": "empty", "efforts": []},
            ],
            [
                {"id": "empty", "efforts": []},
                {"id": "other/empty", "efforts": ["high"]},
            ],
        ):
            assert require_session_effort(
                agent_label="ag",
                harness=harness,
                model="empty",
                reasoning_effort=None,
                effort_source=None,
                catalog_models=rows,
                enforce=True,
            ) == (None, "none_supported")


def test_validate_link_efforts_uses_exact_provider_and_ag_acp_catalog_rows() -> None:
    host_id = "3" * 32

    def _make_app(harness: str, rows: list[dict[str, Any]]) -> Any:
        return SimpleNamespace(
            state=SimpleNamespace(
                agent_store=None,
                agent_cache=None,
                host_store=SimpleNamespace(
                    list_hosts=lambda _owner: [SimpleNamespace(host_id=host_id)]
                ),
                host_model_catalog_cache_store=SimpleNamespace(
                    list=lambda _ids: [{"harness": harness, "models": rows}]
                ),
            )
        )

    def _make_settings(agent: str, model: str) -> Any:
        return parse_session_choice(
            {
                "schemaVersion": 2,
                "limitRules": [],
                "enabled": True,
                "strategy": "drain",
                "presets": [
                    {"id": "p1", "name": "P1", "links": [{"agent": agent, "model": model}]}
                ],
                "workTypes": [],
                "hosts": {},
                "limits": {},
            }
        )

    async def _run() -> None:
        first = {"id": "alpha/shared", "model": "shared", "efforts": ["high", "xhigh"]}
        second = {"id": "beta/shared", "model": "shared", "efforts": []}
        for harness in ("pi", "pi-native"):
            for rows in ([first, second], [second, first]):
                app = _make_app(harness, rows)
                try:
                    await validate_link_efforts(
                        app, "owner", _make_settings(harness, "alpha/shared")
                    )
                except HTTPException as exc:
                    assert exc.status_code == 422
                    assert "high" in str(exc.detail) and "xhigh" in str(exc.detail)
                else:
                    raise AssertionError(f"Expected 422 for {harness} alpha/shared")
                await validate_link_efforts(app, "owner", _make_settings(harness, "beta/shared"))
                await validate_link_efforts(app, "owner", _make_settings(harness, "shared"))
            gateway = {"id": "shared", "model": "gateway/shared", "efforts": ["low", "high"]}
            with pytest.raises(HTTPException) as exc_info:
                await validate_link_efforts(
                    _make_app(harness, [gateway]),
                    "owner",
                    _make_settings(harness, "gateway/shared"),
                )
            assert exc_info.value.status_code == 422

        ag_empty = [
            {"id": "other/empty", "efforts": ["high"]},
            {"id": "empty", "efforts": []},
        ]
        ag_neon = [
            {"id": "other/neon", "efforts": ["low"]},
            {"id": "neon", "efforts": ["low", "medium", "high", "xhigh"]},
        ]
        for harness in ("ag-acp", "acp:ag-acp"):
            await validate_link_efforts(
                _make_app(harness, ag_empty), "owner", _make_settings(harness, "empty")
            )
            try:
                await validate_link_efforts(
                    _make_app(harness, ag_neon), "owner", _make_settings(harness, "neon")
                )
            except HTTPException as exc:
                assert exc.status_code == 422
                for level in ("low", "medium", "high", "xhigh"):
                    assert level in str(exc.detail)
            else:
                raise AssertionError(f"Expected 422 for {harness} neon")

    asyncio.run(_run())
