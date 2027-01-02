import logging
from pathlib import Path

import pytest
from appdaemon.models.config.app import AllAppConfig

pytestmark = [pytest.mark.ci, pytest.mark.unit]

GOOD_APP = "good:\n  module: good\n  class: Good\n"


@pytest.mark.parametrize(
    ("config", "name", "reason"),
    [
        ("lights:\n  module: good\n  token: my-secret\n", "lights", "class: Field required"),
        ("lights:\n  module: good\n  class: Good\n  priority: my-secret\n", "lights", "priority: Input should be a valid number"),
        ("lights: my-secret\n", "lights", "it isn't a dictionary"),
        ("lights:\n", "lights", "it's empty"),
        ("lights:\n  global: true\n  token: my-secret\n", "lights", "module: Field required"),
        ("global_modules: my-secret\n", "global_modules", "Input should be a valid set"),
        ("sequence:\n  hall:\n    steps:\n      - my-secret\n", "sequence", "hall.steps.0: Invalid value"),
        ("sequence:\n  hall:\n    steps:\n      - lock/unlock: my-secret\n", "sequence", "hall.steps.0.service_call: Bad sequence step definition for 'lock/unlock'"),
        ("sequence:\n  hall:\n    steps:\n      - unlock:\n          code: my-secret\n", "sequence", "hall.steps.0.service_call: 'unlock' should be in the form 'domain/service'"),
    ],
)
def test_skipped_definition_is_logged_without_values(tmp_path: Path, caplog, config: str, name: str, reason: str):
    file = tmp_path / "apps.yaml"
    file.write_text(config + GOOD_APP)

    with caplog.at_level(logging.WARNING):
        loaded = AllAppConfig.from_config_files([file])

    assert set(loaded.root) == {"good"}
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage().startswith(f"Skipped invalid config in {file}: '{name}' ({reason}")
    assert "my-secret" not in caplog.text


def test_valid_config_logs_nothing(tmp_path: Path, caplog):
    file = tmp_path / "apps.yaml"
    file.write_text(GOOD_APP)

    with caplog.at_level(logging.WARNING):
        assert set(AllAppConfig.from_config_files([file]).root) == {"good"}
    assert not caplog.records


def test_file_with_many_skipped_keys_logs_one_short_warning(tmp_path: Path, caplog):
    file = tmp_path / "translations.yaml"
    file.write_text("".join(f"key{n}: text\n" for n in range(40)) + "lights:\n  module: lights\n" + GOOD_APP)

    with caplog.at_level(logging.WARNING):
        assert set(AllAppConfig.from_config_files([file]).root) == {"good"}

    assert caplog.messages == [
        f"Skipped invalid config in {file}: 'key0', 'key1', 'key2', 'key3', 'key4' and 35 more (it isn't a dictionary); 'lights' (class: Field required)"
    ]
