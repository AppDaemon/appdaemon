import sys
from pathlib import Path

import pytest
from appdaemon.__main__ import parse_arguments, parse_config

pytestmark = [pytest.mark.ci, pytest.mark.unit]


@pytest.mark.parametrize("flags, timewarp", [([], 1), (["-t", "0"], 0), (["-t", "10"], 10), (["-s", "", "-e", ""], 1)])
def test_timewarp_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], timewarp: float):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}")
    monkeypatch.setattr(sys, "argv", ["appdaemon", "-c", str(tmp_path), *flags])

    assert parse_config(parse_arguments()).appdaemon.timewarp == timewarp
