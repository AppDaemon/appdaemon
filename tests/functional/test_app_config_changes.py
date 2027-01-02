"""Tests for reading app config files that were added or changed while AppDaemon is running."""

import logging
from pathlib import Path

import pytest
from appdaemon import AppDaemon
from appdaemon.models.config.app import AppConfig, GlobalModule
from appdaemon.models.config.sequence import SequenceConfig

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.filterwarnings("error:Pydantic serializer warnings"),
]

FIRST = """
hello:
  module: hello
  class: Hello
  password: secret
shared:
  module: shared
  global: true
global_modules: [one]
sequence:
  first:
    steps:
      - light/turn_on:
          entity_id: light.a
  replaced:
    steps:
      - sleep: 1
"""

SECOND = """
other:
  module: hello
  class: Hello
  dependencies: hello
sequence:
  replaced:
    steps:
      - light/turn_off:
          entity_id: light.b
"""


@pytest.mark.asyncio(loop_scope="session")
async def test_read_all_merges_files_without_warnings(ad_obj: AppDaemon, tmp_path: Path):
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    first.write_text(FIRST)
    second.write_text(SECOND)

    config = (await ad_obj.app_management.read_all([first, second])).root

    assert set(config) == {"hello", "shared", "global_modules", "other", "sequence"}
    assert isinstance(config["hello"], AppConfig)
    assert config["hello"].args == {
        "name": "hello",
        "config_path": first,
        "module": "hello",
        "class": "Hello",
        "password": "secret",
    }
    assert isinstance(config["shared"], GlobalModule)
    assert config["global_modules"].root == {"one"}
    assert config["other"].dependencies == {"hello"}
    assert config["other"].config_path == second

    sequences = config["sequence"].root
    assert set(sequences) == {"first", "replaced"}
    assert sequences["first"].config_path == first
    assert sequences["replaced"].config_path == second
    assert sequences["replaced"].steps[0].service == "turn_off"


@pytest.mark.asyncio(loop_scope="session")
async def test_read_all_warns_about_redefined_apps(ad_obj: AppDaemon, tmp_path: Path, caplog: pytest.LogCaptureFixture):
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    first.write_text("hello: {module: hello, class: First}")
    second.write_text("hello: {module: hello, class: Second}")

    with caplog.at_level(logging.WARNING, "AppDaemon"):
        config = await ad_obj.app_management.read_all([first, second])

    assert config["hello"].class_name == "Second"
    assert "Apps re-defined: {'hello'}" in caplog.text


def test_sequence_can_be_dumped_and_validated_again():
    steps = [
        {"sleep": 1},
        {"wait_state": {"entity_id": "light.a", "state": "on"}},
        {"light/turn_on": {"entity_id": "light.a"}},
    ]
    config = SequenceConfig.model_validate({"test": {"steps": steps}})

    assert SequenceConfig.model_validate(config.model_dump()) == config
