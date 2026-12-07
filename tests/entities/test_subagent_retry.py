"""Persisted retry journal entities do not coerce untrusted values."""

import pytest
from pydantic import ValidationError

from omnigent.entities.subagent_retry import RetryControl


@pytest.mark.parametrize("generation", [True, "1", -1])
def test_generation_does_not_coerce_untrusted_values(generation):
    with pytest.raises(ValidationError):
        RetryControl(child_id="child", generation=generation, turn_id=None, input_id=None)
