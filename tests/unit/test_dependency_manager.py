import pytest
from appdaemon.dependency_manager import PythonDeps

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def test_deleted_bad_python_file_is_removed_from_bad_files(tmp_path):
    bad_file = tmp_path / "bad.py"
    bad_file.write_text("import (")
    dependencies = PythonDeps.from_paths([bad_file])

    assert dependencies.bad_files

    bad_file.unlink()
    dependencies.update([])

    assert dependencies.bad_files == set()
    assert dependencies.dep_graph == {}
