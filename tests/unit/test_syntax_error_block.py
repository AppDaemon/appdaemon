import logging

import pytest
from appdaemon.exceptions import user_exception_block

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(
            SyntaxError("source code string cannot contain null bytes"),
            ["SyntaxError: source code string cannot contain null bytes"],
            id="no source line",
        ),
        pytest.param(
            SyntaxError("invalid syntax", ("bad.py", 1, None, "x = (1\n")),
            ["SyntaxError: invalid syntax (bad.py, line 1)"],
            id="no offset",
        ),
        pytest.param(
            SyntaxError("invalid syntax", ("bad.py", 1, 7, "def f(:\n", 1, 8)),
            ["SyntaxError: invalid syntax (bad.py, line 1)", "  def f(:", "        ^"],
            id="ordinary",
        ),
        pytest.param(
            SyntaxError("'(' was never closed", ("bad.py", 1, 5, "x = (1\n", 1, 0)),
            ["SyntaxError: '(' was never closed (bad.py, line 1)", "  x = (1", "      ^^"],
            id="end offset 0",
        ),
        pytest.param(
            IndentationError("unexpected indent", ("bad.py", 2, 2, "  y = 2\n", 2, -1)),
            ["IndentationError: unexpected indent (bad.py, line 2)", "    y = 2", "   ^^^^^^"],
            id="end offset -1",
        ),
        pytest.param(
            SyntaxError("invalid syntax", ("bad.py", 1, 5, "x = (1\n")),
            ["SyntaxError: invalid syntax (bad.py, line 1)", "  x = (1", "      ^^"],
            id="no end offset",
        ),
    ],
)
def test_syntax_error_block(caplog: pytest.LogCaptureFixture, error: SyntaxError, expected: list[str]):
    with caplog.at_level(logging.ERROR):
        user_exception_block(logging.getLogger("test_syntax_error_block"), error)
    assert caplog.messages[1:-1] == expected
