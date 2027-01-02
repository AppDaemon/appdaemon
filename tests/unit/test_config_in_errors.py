import logging
from pathlib import Path

import pytest
from appdaemon import exceptions as ade
from appdaemon.models.config.app import AllAppConfig
from appdaemon.models.config.sequence import Sequence

pytestmark = [pytest.mark.ci, pytest.mark.unit]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"lights": "my-secret"}, ["'lights'"]),
        ({"global_modules": "my-secret"}, ["'global_modules'", "Input should be a valid set"]),
        ({"sequence": {"hall": "my-secret"}}, ["'sequence'", "hall: Input should be a valid dictionary"]),
        ({"sequence": {"hall": {"steps": [], "loop": "my-secret"}}}, ["'sequence'", "hall.loop: Input should be a valid boolean"]),
        ({"sequence": {"hall": {"steps": ["my-secret"]}}}, ["'sequence'", "hall.steps.0: Invalid value"]),
        ({"sequence": {"hall": {"steps": [{"unlock": {"code": "my-secret"}}]}}}, ["'sequence'", "hall.steps.0.service_call: Invalid value"]),
        ({"sequence": {"hall": {"steps": [{"lock/unlock": "my-secret"}]}}}, ["'sequence'", "step definition for 'lock/unlock'"]),
        ({"lights": {"module": "lights", "code": "my-secret"}}, ["App config error in 'lights', missing field 'class'"]),
    ],
)
def test_invalid_config_is_logged_without_values(tmp_path: Path, caplog, config: dict, expected: list[str]):
    path = tmp_path / "apps.yaml"
    with ade.exception_context(logging.getLogger("Error"), tmp_path):
        try:
            AllAppConfig.model_validate(config)
        except Exception as exc:
            raise ade.BadAppConfigFile(path) from exc

    assert str(path) in caplog.text
    for text in expected:
        assert text in caplog.text
    assert "my-secret" not in caplog.text


def test_failed_step_is_logged_without_values(tmp_path: Path, caplog):
    [step] = Sequence(steps=[{"lock/unlock": {"code": "my-secret"}}]).steps
    with ade.exception_context(logging.getLogger("Error"), tmp_path):
        raise ade.SequenceStepExecutionFail(2, step) from ade.DomainException("default", "lock")

    assert "step 2: lock/unlock" in caplog.text
    assert "domain 'lock' does not exist" in caplog.text
    assert "my-secret" not in caplog.text
