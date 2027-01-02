"""Capture exactly the configuration source bytes consumed by a read."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_sources: ContextVar[dict[Path, bytes] | None] = ContextVar("configuration_sources", default=None)


def read_bytes(path: Path) -> bytes:
    path = path.resolve()
    sources = _sources.get()
    if sources is not None and path in sources:
        return sources[path]
    data = path.read_bytes()
    if sources is not None:
        sources[path] = data
    return data


def sources_changed(sources: dict[Path, bytes]) -> bool:
    for path, data in sources.items():
        try:
            if path.read_bytes() != data:
                return True
        except OSError:
            return True
    return False


@contextmanager
def capture_sources(initial_sources: Mapping[Path, bytes] | None = None) -> Iterator[dict[Path, bytes]]:
    parent = _sources.get()
    sources = parent if initial_sources is None and parent is not None else {
        Path(path).resolve(): data for path, data in (initial_sources or {}).items()
    }
    token = _sources.set(sources)
    try:
        yield sources
    finally:
        _sources.reset(token)
