import importlib.util
import logging
import traceback
from pathlib import Path
from types import ModuleType

import pytest
from appdaemon.exceptions import user_exception_block

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def load_app(tmp_path: Path, source: bytes) -> tuple[ModuleType, Path]:
    app_file = tmp_path / "apps" / "typo_app.py"
    app_file.parent.mkdir()
    app_file.write_bytes(source)
    spec = importlib.util.spec_from_file_location("typo_app", app_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, app_file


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
    module, app_file = load_app(tmp_path, f"def run():\n{source}\n".encode())

    with pytest.raises((NameError, ImportError)) as exc_info:
        module.run()
    user_exception_block(logging.getLogger("test"), exc_info.value, app_file.parent)

    # Skip the header, the error message and the footer
    assert caplog.messages[2:-1] == ["  line 2 in typo_app.py", *expected]


@pytest.mark.parametrize(
    ("new_line", "expected"),
    [
        pytest.param("    #éééééé", ["      #éééééé", "         ^^^^"], id="inside_character"),
        pytest.param("    x", ["      x"], id="shorter_line"),
        pytest.param("", [], id="empty_line"),
    ],
)
def test_app_edited_after_loading_is_shown(new_line: str, expected: list[str], tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    module, app_file = load_app(tmp_path, b"def run():\n    x = undefined_name + 1\n")
    app_file.write_text(f"def run():\n{new_line}\n", encoding="utf-8")

    with pytest.raises(NameError) as exc_info:
        module.run()
    user_exception_block(logging.getLogger("test"), exc_info.value, app_file.parent)

    assert caplog.messages[2:-1] == ["  line 2 in typo_app.py", *expected]


def test_null_byte_in_app_is_shown(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(SyntaxError) as exc_info:
        load_app(tmp_path, b"x = 1\0\n")
    user_exception_block(logging.getLogger("test"), exc_info.value, tmp_path)

    assert caplog.messages[1:-1] == ["SyntaxError: source code string cannot contain null bytes"]


def test_missing_columns_leave_out_markers(tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    # Python leaves out the columns when it runs with -X no_debug_ranges
    module, app_file = load_app(tmp_path, b"def run():\n    x = undefined_name + 1\n")
    frame = traceback.FrameSummary(str(app_file), 2, "run", end_lineno=2)
    monkeypatch.setattr(traceback, "extract_tb", lambda _: [frame])

    with pytest.raises(NameError) as exc_info:
        module.run()
    user_exception_block(logging.getLogger("test"), exc_info.value, app_file.parent)

    assert caplog.messages[2:-1] == ["  line 2 in typo_app.py", "      x = undefined_name + 1"]
