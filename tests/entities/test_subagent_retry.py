"""Persisted retry journal entities do not coerce untrusted values."""

import pytest
from pydantic import ValidationError

from omnigent.entities.subagent_retry import InputExecutionClaim, RetryControl


@pytest.mark.parametrize("generation", [True, "1", -1])
def test_generation_does_not_coerce_untrusted_values(generation):
    with pytest.raises(ValidationError):
        RetryControl(child_id="child", generation=generation, turn_id=None, input_id=None)


_RETIRED_KEYS = ("retry", "native_turn_id", "native_reason", "native_detail")


def test_claim_accepts_null_retired_keys_from_older_runners():
    claim = InputExecutionClaim.model_validate(
        {"input_id": "input-1", **dict.fromkeys(_RETIRED_KEYS)}
    )

    assert claim.input_id == "input-1"
    assert not hasattr(claim, "retry")


@pytest.mark.parametrize("key", _RETIRED_KEYS)
def test_claim_rejects_non_null_retired_keys(key):
    value = {"chain_id": "0" * 32} if key == "retry" else "retired"

    with pytest.raises(ValidationError):
        InputExecutionClaim.model_validate({"input_id": "input-1", key: value})


def test_claim_rejects_unknown_keys():
    with pytest.raises(ValidationError):
        InputExecutionClaim.model_validate({"input_id": "input-1", "unexpected": None})
