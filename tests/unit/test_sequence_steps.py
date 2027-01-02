from datetime import timedelta

import pytest
from appdaemon.exceptions import BadSequenceStepDefinition
from appdaemon.models.config.sequence import Sequence, SleepStep
from pydantic import ValidationError

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


@pytest.mark.parametrize("value", [0, 0.0, "0", 1])
def test_sleep_step(value):
    (step,) = Sequence(steps=[{"sleep": value}]).steps
    assert isinstance(step, SleepStep)
    assert step.sleep == timedelta(seconds=float(value))


def test_empty_sleep_error():
    with pytest.raises((BadSequenceStepDefinition, ValidationError), match="sleep"):
        Sequence(steps=[{"sleep": None}])


def test_empty_wait_state_error():
    with pytest.raises(ValidationError, match="wait_state"):
        Sequence(steps=[{"wait_state": None}])
