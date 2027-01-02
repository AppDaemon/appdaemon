"""Hides secrets in log messages.

Used on everything that's logged, so code doesn't have to avoid logging secrets itself. It hides the secrets from the
configuration wherever they appear, and anything that's labeled as a secret or looks like one. An unlabeled secret that
isn't in the configuration can't be recognized.
"""

import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

from pydantic import BaseModel, SecretBytes, SecretStr

REDACTED = "REDACTED"

MIN_LENGTH = 8
"""Shorter secrets from the configuration, such as ``admin``, are only hidden where they're labeled. Hiding them
everywhere would garble ordinary messages."""

# Only the end of a name counts, so that messages such as "TokenError: ..." are kept
_SECRET_NAME = (
    r"(?:pass(?:word|wd|phrase|code)|[-_](?:pass|pw)|pwd|secret|token|credentials?|authorization|cookie|pin_?code|adcreds"
    r"|x[-_](?:ad|ha)[-_]access|(?:api|access|private|secret|encryption|signing|session|ha)[-_]?key)"
)
_SPACE = r"[^\S\n]"

_SECRET_KEY = re.compile(rf"(?i).*(?:{_SECRET_NAME}|tokens)")

_URL_NAME = re.compile(r"(?<=[?&])([^=?&#\s]++)=")
_URL_VALUE = re.compile(r"[^&#\s]*")
_SECRET_URL_NAME = re.compile(rf"(?is).*{_SECRET_NAME}|key|appid")

_PATTERNS = (
    # ?token=value inside another URL's parameter
    re.compile(rf"(?i)((?:%3f|%26)[\w.-]*?{_SECRET_NAME}%3d)(?:(?!%26|%23)[^&#\s])*"),
    # scheme://user:password@host
    re.compile(r"(?i)((?<![a-z0-9+.-])[a-z][a-z0-9+.-]*+://[^/\s:@]*+:)[^/\s\"',?#]+(?=@)"),
    # password=value, "password": "value" and so on, including JSON inside a string
    re.compile(
        rf"(?i)((?<![-\w])[-\w]*?{_SECRET_NAME}(?![-\w])\\*+[\"']?{_SPACE}*[=:](?:[=:]|{_SPACE})*)"
        r"(?:b?(?P<quote>\\{0,9}[\"'])(?:(?!(?P=quote))(?:\\.|[^\\\n]))*(?P=quote)?|\[[^\]\n]*+\]?"
        rf"|(?:(?:bearer|basic|digest){_SPACE}+)?[^\"',}}&\s{{\[][^,}}&\s]*)"
    ),
    re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]{8,}"),
    # Login cookies (bcrypt) and Home Assistant tokens (JWT)
    re.compile(r"()\$2[aby]\$\d\d\$[./A-Za-z0-9]{53}"),
    re.compile(r"()(?<![\w-])eyJ[\w-]{5,}+\.[\w-]++\.[\w-]+"),
)

_known: re.Pattern | None = None


def _find_secrets(config: Any, is_secret: bool = False) -> Iterator[str]:
    """The secrets in the configuration, including values that are only known to be secret by their name."""
    match config:
        case SecretStr():
            yield str(config.get_secret_value() or "")
        case SecretBytes():
            yield config.get_secret_value().decode(errors="ignore")
        case BaseModel():
            for name, value in config:
                yield from _find_secrets(value, _SECRET_KEY.fullmatch(name) is not None)
        case dict():
            for name, value in config.items():
                yield from _find_secrets(value, _SECRET_KEY.fullmatch(str(name)) is not None)
        case list() | tuple():
            for value in config:
                yield from _find_secrets(value, is_secret)
        case str() | int() if is_secret:
            yield str(config)


def _any_form(secret: str) -> str:
    """Pattern for the secret in plain text, Python, JSON and URLs, which don't all escape the same characters."""

    def any_form(match: re.Match) -> str:
        char = match[0]
        if char[0] == "\\":
            return r"(?:\\++|(?i:%5c)++)"
        escaped = {char, json.dumps(char)[1:-1], repr(char.encode())[2:-1]}
        # Text inside other text is escaped again, so there can be any number of backslashes
        forms = "|".join(re.escape(form.lstrip("\\")).replace(r"\\", r"\\++") for form in sorted(escaped, key=len, reverse=True))
        encoded = "".join(f"%{byte:02x}" for byte in char.encode())
        space = r"|\+" if char == " " else ""
        return rf"(?:\\*+(?:{forms})|(?i:{encoded}){space})"

    # Starting only at the first of several backslashes keeps this fast
    if secret[0] == "\\":
        start = r"(?<!\\)(?<!%5c)(?<!%5C)"
    else:
        start = "" if secret[0].isalnum() and secret[0].isascii() else r"(?<!\\)"
    return start + re.sub(r"(?a)\\+|[^\w]|_", any_form, secret)


def hide_secrets_of(config: Any) -> None:
    """Hides the secrets in the configuration from now on, wherever they're logged."""
    global _known
    secrets = {secret for secret in _find_secrets(config) if len(secret) >= MIN_LENGTH}
    _known = re.compile("|".join(_any_form(secret) for secret in sorted(secrets, key=len, reverse=True))) if secrets else None


def _redact_url_params(text: str) -> str:
    """Hides the values of parameters with a secret name, which can be encoded. Other values can contain another URL."""
    parts = []
    end = 0
    while param := _URL_NAME.search(text, end):
        parts.append(text[end : param.end()])
        end = param.end()
        if _SECRET_URL_NAME.fullmatch(unquote(param[1])):
            parts.append(REDACTED)
            end = _URL_VALUE.match(text, end).end()
    return "".join(parts) + text[end:]


def redact(text: str) -> str:
    """Returns the text with any secrets replaced by ``REDACTED``."""
    if _known is not None:
        text = _known.sub(REDACTED, text)
    text = _redact_url_params(text)
    for pattern in _PATTERNS:
        text = pattern.sub(rf"\1{REDACTED}", text)
    return text
