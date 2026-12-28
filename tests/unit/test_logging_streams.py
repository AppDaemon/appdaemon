from collections.abc import Callable
from io import BytesIO, TextIOWrapper
from types import SimpleNamespace

import pytest
from appdaemon.logging import Logging

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def test_log_source_discovery_does_not_read_files(monkeypatch) -> None:
    config = {
        "main_log": {"name": "AppDaemon", "filename": "/not/read/main.log"},
        "error_log": {"name": "Error", "filename": "STDERR"},
        "custom_log": {"name": "Custom", "filename": "/not/read/custom.log"},
        "alias_log": {"name": "Alias", "alias": "custom_log"},
        "broken_alias": {"name": "Broken", "alias": "missing_log"},
        "cycle_a": {"name": "Cycle A", "alias": "cycle_b"},
        "cycle_b": {"name": "Cycle B", "alias": "cycle_a"},
        "unnamed": {"name": None, "filename": "STDOUT"},
    }
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: pytest.fail("discovery opened a file"))

    assert Logging.get_log_sources(SimpleNamespace(config=config)) == [
        {"id": "main_log", "name": "AppDaemon", "canonical_id": "main_log"},
        {"id": "error_log", "name": "Error", "canonical_id": "error_log"},
        {"id": "custom_log", "name": "Custom", "canonical_id": "custom_log"},
        {"id": "alias_log", "name": "Alias", "canonical_id": "custom_log"},
        {"id": "broken_alias", "name": "Broken", "canonical_id": None},
        {"id": "cycle_a", "name": "Cycle A", "canonical_id": None},
        {"id": "cycle_b", "name": "Cycle B", "canonical_id": None},
        {"id": "unnamed", "name": "unnamed", "canonical_id": "unnamed"},
    ]


@pytest.mark.asyncio
async def test_history_handler_captures_console_logs_without_changing_output(make_logging, capsys) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT"}})
    subscription, snapshot = logs.log_history.subscribe()
    logs.config["main_log"]["logger"].warning("first line\nsecond line")
    update = await subscription.get(snapshot["epoch"], snapshot["sequence"])
    assert update["records"][-1]["source"] == "main_log"
    assert update["records"][-1]["message"] == "first line\nsecond line"
    assert update["records"][-1]["logger"] == logs.config["main_log"]["name"]
    assert "first line\nsecond line" in capsys.readouterr().out
    logs.log_history.unsubscribe(subscription)


def test_stream_filenames_write_to_matching_stream(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging(
        {
            "out_log": {"filename": "STDOUT"},
            "err_log": {"filename": "STDERR"},
        }
    )

    logs.config["out_log"]["logger"].info("to stdout")
    logs.config["err_log"]["logger"].info("to stderr")

    captured = capsys.readouterr()
    assert "to stdout" in captured.out
    assert "to stdout" not in captured.err
    assert "to stderr" in captured.err
    assert "to stderr" not in captured.out


def test_stream_output_is_utf8_when_stream_defaults_to_ascii(make_logging, monkeypatch) -> None:
    output = BytesIO()
    stream = TextIOWrapper(output, encoding="ascii")
    monkeypatch.setattr("appdaemon.logging.sys.stdout", stream)
    logs = make_logging({"main_log": {"filename": "STDOUT"}})

    logs.config["main_log"]["logger"].info("Jó reggelt")
    logs.config["main_log"]["handler"].flush()

    assert "Jó reggelt" in output.getvalue().decode("utf-8")


def test_file_output_is_utf8(make_logging, tmp_path) -> None:
    path = tmp_path / "appdaemon.log"
    logs = make_logging({"main_log": {"filename": str(path)}})

    logs.config["main_log"]["logger"].info("Jó reggelt")
    logs.config["main_log"]["handler"].flush()

    assert "Jó reggelt" in path.read_bytes().decode("utf-8")
