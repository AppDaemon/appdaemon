from collections.abc import Callable

import pytest
from appdaemon.exceptions import ErrorBlock
from appdaemon.logging import Logging

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def test_new_message_after_repeats_is_logged(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT", "format": "{message}", "filter_threshold": 1, "filter_timeout": 60}})
    logger = logs.config["main_log"]["logger"]

    logger.info("repeated line")
    logger.info("repeated line")
    logger.info("next line")
    logger.info("last line")

    assert _lines(capsys.readouterr().out) == [
        "repeated line",
        "Previous message repeated 1 times",
        "next line",
        "last line",
    ]


def test_repeat_count_with_higher_threshold(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT", "format": "{message}", "filter_threshold": 2, "filter_timeout": 60}})
    logger = logs.config["main_log"]["logger"]

    for _ in range(5):
        logger.info("repeated line")
    logger.info("next line")

    assert _lines(capsys.readouterr().out) == [
        "repeated line",
        "repeated line",
        "Previous message repeated 3 times",
        "next line",
    ]


def test_no_repeat_notice_without_repeats(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT", "format": "{message}", "filter_threshold": 1, "filter_timeout": 60}})
    logger = logs.config["main_log"]["logger"]

    logger.info("first line")
    logger.info("second line")
    logger.info("first line")

    assert _lines(capsys.readouterr().out) == ["first line", "second line", "first line"]


def test_no_zero_count_notice_after_periodic_notice(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT", "format": "{message}", "filter_threshold": 1, "filter_timeout": 60, "filter_repeat_delay": 0}})
    logger = logs.config["main_log"]["logger"]

    logger.info("repeated line")
    logger.info("repeated line")
    logger.info("repeated line")
    logger.info("next line")

    lines = _lines(capsys.readouterr().out)
    assert lines[-1] == "next line"
    assert "Previous message repeated 0 times" not in lines


def test_logger_has_one_duplicate_filter(make_logging: Callable[[dict], Logging]) -> None:
    logs = make_logging({"main_log": {"filename": "STDOUT"}})
    logger = logs.config["main_log"]["logger"]

    assert sum(type(f).__name__ == "DuplicateFilter" for f in logger.filters) == 1


def test_different_errors_with_the_same_summary_are_logged(make_logging: Callable[[dict], Logging], capsys: pytest.CaptureFixture[str]) -> None:
    logs = make_logging({"error_log": {"filename": "STDOUT", "format": "{message}", "filter_threshold": 1, "filter_timeout": 60}})
    logger = logs.get_error()

    for room in ("kitchen", "bathroom", "bathroom"):
        ErrorBlock("Failed", ["KeyError: 'state'", f"  reading {room}"], [0]).log(logger)
    logger.error("next line")

    lines = [line.strip() for line in _lines(capsys.readouterr().out) if "=" not in line]
    assert lines == [
        "KeyError: 'state'",
        "reading kitchen",
        "KeyError: 'state'",
        "reading bathroom",
        "Previous message repeated 1 times",
        "next line",
    ]
