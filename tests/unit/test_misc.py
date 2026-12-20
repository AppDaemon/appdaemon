import threading

import pytest
from appdaemon.utils.misc import deep_compare, deepcopy

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def test_deep_compare_missing_nested_key_returns_false() -> None:
    check = {"guest": {"sleepguest": True}}
    data = {"guest": {}}

    assert deep_compare(check, data) is False


def test_deep_compare_equal_nested_dict_returns_true() -> None:
    check = {"guest": {"sleepguest": True}}
    data = {"guest": {"sleepguest": True, "other": "value"}}

    assert deep_compare(check, data) is True


def test_deep_compare_missing_top_level_key_returns_false() -> None:
    check = {"sleepguest": True}
    data = {}

    assert deep_compare(check, data) is False


def test_deepcopy_preserves_objects_and_recursive_container_references() -> None:
    lock = threading.RLock()
    items = [lock]
    recursive = (items,)
    items.append(recursive)
    original = {"first": items, "second": items, "tuple": recursive}

    result = deepcopy(original)

    assert result is not original
    assert result["first"] is result["second"]
    assert result["first"] is not items
    assert result["first"][0] is lock
    assert result["first"][1] is result["tuple"]
    assert result["tuple"][0] is result["first"]
