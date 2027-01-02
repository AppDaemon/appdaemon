import importlib.util
import logging
from pathlib import Path

import pytest
from appdaemon.exceptions import user_exception_block

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            "    x = undefined_name + 1",
            ["      x = undefined_name + 1", "          ^^^^^^^^^^^^^^"],
            id="name_error",
        ),
        pytest.param(
            "    x = 'é' + undefined_name",
            ["      x = 'é' + undefined_name", "                ^^^^^^^^^^^^^^"],
            id="non_ascii",
        ),
        pytest.param(
            "    from os import (\n        missing_name,\n    )",
            ["      from os import ("],
            id="multiple_lines",
        ),
    ],
)
def test_typo_in_app_is_shown(source: str, expected: list[str], tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app_file = tmp_path / "apps" / "typo_app.py"
    app_file.parent.mkdir()
    app_file.write_text(f"def run():\n{source}\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("typo_app", app_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with pytest.raises((NameError, ImportError)) as exc_info:
        module.run()
    user_exception_block(logging.getLogger("test"), exc_info.value, app_file.parent)

    # Skip the header, the error message and the footer
    assert caplog.messages[2:-1] == ["  line 2 in typo_app.py", *expected]
