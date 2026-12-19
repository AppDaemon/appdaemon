from collections.abc import Callable
from io import BytesIO, TextIOWrapper

import pytest
from appdaemon.logging import Logging

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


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
