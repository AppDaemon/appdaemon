import json

import pytest
from appdaemon.logging_preview import LoggingPreviewRequest, logging_preview

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def request(**changes):
    return LoggingPreviewRequest.model_validate({
        "log_format": "{asctime} {levelname:>8} {appname}: {message}",
        "date_format": "%Y-%m-%d %H:%M:%S.%f",
        "output_format": "text",
        "destination": "stdout",
        **changes,
    })


def test_synthetic_text_date_and_console_prefix():
    result = logging_preview(request(level_prefix="syslog"))
    assert result == {
        "valid": True,
        "output": "<6>2030-05-06 07:08:09.123456     INFO ExampleApp: Example log message",
    }
    assert logging_preview(request(log_format="{asctime} {message}", date_format="%Y"))["output"] == (
        "2030 Example log message"
    )


def test_json_uses_core_structured_format_not_text_format():
    result = logging_preview(request(output_format="json", log_format="{not_a_real_field}"))
    assert result["valid"]
    assert json.loads(result["output"]) == {
        "timestamp": "2030-05-06T07:08:09.123456+00:00",
        "level": "INFO",
        "app": "ExampleApp",
        "logger": "AppDaemon.ExampleApp",
        "message": "Example log message",
    }


def test_nested_format_specification_uses_synthetic_record_fields():
    result = logging_preview(request(log_format="{levelname:.{process}} {message!r}"))
    assert result == {"valid": True, "output": "I 'Example log message'"}


@pytest.mark.parametrize("expression", ["{missing}", "{message", "{message.__class__}", "{message:999999999}"])
def test_invalid_or_unsafe_formats_return_feedback(expression):
    result = logging_preview(request(log_format=expression))
    assert result["valid"] is False
    assert result["error"]


def test_file_prefix_is_rejected():
    assert not logging_preview(request(destination="file", level_prefix="syslog"))["valid"]
