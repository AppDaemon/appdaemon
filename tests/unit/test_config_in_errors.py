import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from appdaemon import exceptions as ade
from appdaemon.app_management import AppManagement
from appdaemon.models.config.app import AllAppConfig, AppConfig
from appdaemon.models.config.http import HTTPConfig
from appdaemon.models.config.sequence import Sequence, SequenceConfig
from appdaemon.sequences import Sequences
from appdaemon.utils.functools import warning_decorator
from pydantic import BaseModel, ValidationError, field_validator

pytestmark = [pytest.mark.ci, pytest.mark.unit]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"lights": "my-secret"}, ["The config for 'lights' is not valid: it isn't a dictionary"]),
        ({"lights": None}, ["The config for 'lights' is not valid: it's empty"]),
        ({"global_modules": "my-secret"}, ["'global_modules'", "Input should be a valid set"]),
        ({"sequence": {"hall": "my-secret"}}, ["'sequence'", "hall: Input should be a valid dictionary"]),
        ({"sequence": {"hall": {"steps": [], "loop": "my-secret"}}}, ["'sequence'", "hall.loop: Input should be a valid boolean"]),
        ({"sequence": {"hall": {"steps": ["my-secret"]}}}, ["'sequence'", "hall.steps.0: Invalid value"]),
        ({"sequence": {"hall": {"steps": [{"unlock": {"code": "my-secret"}}]}}}, ["'sequence'", "hall.steps.0.service_call: 'unlock' should be in the form 'domain/service'"]),
        ({"sequence": {"hall": {"steps": [{"lock/unlock": "my-secret"}]}}}, ["'sequence'", "step definition for 'lock/unlock'"]),
        ({"lights": {"module": "lights", "code": "my-secret"}}, ["App config error in 'lights', missing field 'class'"]),
        ({"lights": {"module": "lights", "class": "Lights", "priority": "my-secret"}}, ["App config error in 'lights', priority: Input should be a valid number"]),
        ({"lights": {"global": True, "module": "lights", "disable": "my-secret"}}, ["App config error in 'lights', disable: Input should be a valid boolean"]),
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
    assert "SequenceConfig" not in caplog.text
    assert "GlobalModules" not in caplog.text
    assert "File " not in caplog.text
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


@pytest.mark.asyncio
async def test_invalid_inline_sequence_is_logged_without_values(caplog):
    sequences = object.__new__(Sequences)
    sequences.logger = logging.getLogger("test.sequences")

    await sequences.run_sequence("app", "default", [{"lock.unlock": {"code": "my-secret"}}])

    assert "steps.0.service_call: 'lock.unlock' should be in the form 'domain/service'" in caplog.text
    assert "my-secret" not in caplog.text


@pytest.mark.asyncio
async def test_bad_inline_step_is_logged_without_values(caplog):
    sequences = object.__new__(Sequences)
    sequences.logger = logging.getLogger("test.sequences")
    await sequences.run_sequence("app", "default", [{"lock/unlock": "my-secret"}])

    assert "Error creating inline sequence" in caplog.text
    assert "step definition for 'lock/unlock'" in caplog.text
    assert "my-secret" not in caplog.text


@pytest.mark.asyncio
async def test_warning_decorator_logs_validation_error_without_values(caplog):
    @warning_decorator(error_text="Unexpected error")
    async def validate(self):
        Sequence(steps=[], loop="my-secret")

    logger = logging.getLogger("test.decorator")
    await validate(SimpleNamespace(logger=logger, error=logger))

    assert "Invalid Sequence\nloop: Input should be a valid boolean" in caplog.text
    assert "my-secret" not in caplog.text


def test_failed_app_update_is_logged_without_values(caplog):
    config = AppConfig(name="lights", module="lights", **{"class": "Lights"})
    manager = SimpleNamespace(app_config=SimpleNamespace(root={"lights": config}), logger=logging.getLogger("test.update"))

    AppManagement.update_app(manager, "lights", priority="my-secret")

    assert "Failed to update app 'lights': priority: Input should be a valid number" in caplog.text
    assert "my-secret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
async def test_failed_app_restore_is_logged_without_values(caplog):
    config = AppConfig.model_construct(name="lights", module_name="lights", class_name="Lights", priority="my-secret")
    manager = SimpleNamespace(
        app_config=SimpleNamespace(root={"lights": config}),
        logger=logging.getLogger("test.restore"),
        objects={"lights": None},
        start_app=AsyncMock(),
        stop_app=AsyncMock(),
    )

    async with AppManagement.app_run_context(manager, "lights"):
        pass

    assert "Failed to restore app 'lights' to original state: priority: Input should be a valid number" in caplog.text
    assert "my-secret" not in caplog.text


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://bob:my-secret@host:port", "invalid port number"),
        ("ftp://bob:my-secret@host", "URL scheme should be 'http' or 'https'"),
    ],
)
def test_invalid_url_is_logged_without_password(tmp_path: Path, caplog, url: str, reason: str):
    with pytest.raises(ValidationError) as exc_info:
        HTTPConfig(url=url)
    ade.user_exception_block(logging.getLogger("Error"), exc_info.value, tmp_path)

    assert "Invalid URL for url" in caplog.text
    assert reason in caplog.text
    assert "my-secret" not in caplog.text


def test_bad_sequence_step_says_where_it_is() -> None:
    with pytest.raises(ValidationError) as exc:
        SequenceConfig.model_validate({"good": {"steps": [{"sleep": 1}]}, "bad": {"steps": [{"sleep": 1}, {"light/toggle": None}]}})

    assert ade.describe_validation_errors(exc.value) == (
        "bad.steps.1.service_call: Bad sequence step definition for 'light/toggle': expected a service name with a dictionary of arguments"
    )


def test_errors_are_only_listed_once(caplog: pytest.LogCaptureFixture) -> None:
    step = {"light/toggle": {"loop_step": {"times": "my-secret", "interval": 1}}}
    with pytest.raises(ade.BadAppConfig) as exc:
        AllAppConfig.model_validate({"sequence": {"hall": {"steps": [step]}}})

    ade.user_exception_block(logging.getLogger("Error"), exc.value, Path("/apps"))
    assert caplog.text.count("loop_step.times") == 1
    assert "my-secret" not in caplog.text


def test_custom_validator_messages_are_hidden() -> None:
    class Model(BaseModel):
        token: str

        @field_validator("token")
        @classmethod
        def check(cls, value: str) -> str:
            raise ValueError(f"bad {value}")

    with pytest.raises(ValidationError) as exc:
        Model(token="my-secret")
    assert ade.describe_validation_errors(exc.value) == "token: Invalid value"
