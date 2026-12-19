import os
from pathlib import Path

import pytest
from appdaemon.dependency_manager import PythonDeps

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


MODULE_A = """\
import os


def a():
    return os.getcwd()
"""

MODULE_B = """\
import module_a


def b():
    return module_a.a()
"""


@pytest.fixture
def app_dir(tmp_path: Path) -> Path:
    (tmp_path / "module_a.py").write_text(MODULE_A)
    (tmp_path / "module_b.py").write_text(MODULE_B)
    return tmp_path


def python_files(path: Path) -> set[Path]:
    return set(path.glob("*.py"))


class CountingPythonDeps(PythonDeps):
    def refresh_dep_graph(self):
        self.refresh_count = getattr(self, "refresh_count", 0) + 1
        return super().refresh_dep_graph()


def test_graph_is_built_on_init(app_dir: Path):
    deps = CountingPythonDeps.from_paths(python_files(app_dir))

    assert deps.refresh_count == 1
    assert deps.dep_graph["module_b"] == {"module_a"}


def test_unchanged_files_do_not_rebuild_the_graph(app_dir: Path):
    deps = CountingPythonDeps.from_paths(python_files(app_dir))
    before = deps.refresh_count

    for _ in range(5):
        deps.update(python_files(app_dir))

    assert deps.refresh_count == before


@pytest.mark.parametrize("change", ["modified", "new", "deleted"])
def test_changed_files_rebuild_the_graph(app_dir: Path, change: str):
    deps = CountingPythonDeps.from_paths(python_files(app_dir))
    before = deps.refresh_count

    if change == "modified":
        target = app_dir / "module_b.py"
        target.write_text(MODULE_B + "\nimport json\n")
        # mtime resolution can be coarse enough to hide a same-instant write
        stat = target.stat()
        os.utime(target, (stat.st_atime, stat.st_mtime + 10))
    elif change == "new":
        (app_dir / "module_c.py").write_text(MODULE_A)
    else:
        (app_dir / "module_b.py").unlink()

    deps.update(python_files(app_dir))

    assert deps.refresh_count == before + 1


def test_fixing_a_bad_file_retries_it(app_dir: Path):
    broken = app_dir / "module_broken.py"
    broken.write_text("def oops(:\n")

    deps = CountingPythonDeps.from_paths(python_files(app_dir))
    assert broken in {path for path, _ in deps.bad_files}

    before = deps.refresh_count
    deps.update(python_files(app_dir))
    assert deps.refresh_count == before
    assert broken in {path for path, _ in deps.bad_files}

    broken.write_text(MODULE_A)
    stat = broken.stat()
    os.utime(broken, (stat.st_atime, stat.st_mtime + 10))

    deps.update(python_files(app_dir))

    assert deps.refresh_count == before + 1
    assert broken not in {path for path, _ in deps.bad_files}
    assert "module_broken" in deps.dep_graph


def test_deleted_bad_python_file_is_removed_from_bad_files(tmp_path):
    bad_file = tmp_path / "bad.py"
    bad_file.write_text("import (")
    dependencies = PythonDeps.from_paths([bad_file])

    assert dependencies.bad_files

    bad_file.unlink()
    dependencies.update([])

    assert dependencies.bad_files == set()
    assert dependencies.dep_graph == {}
