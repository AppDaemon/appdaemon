from logging import Logger
from typing import Any

from pydantic import BaseModel


class Singleton(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]


def deep_compare(check: dict, data: dict) -> bool:
    """Compares 2 nested dictionaries of values"""
    data = data or {}  # Replaces a None value with an empty dict

    for k, v in tuple(check.items()):
        current = data.get(k)
        if isinstance(v, dict) and isinstance(current, dict):
            if deep_compare(v, current):
                continue
            else:
                return False
        elif v != current:
            return False
    else:
        return True


def rreplace(s, old, new, occurrence):
    li = s.rsplit(old, occurrence)
    return new.join(li)


def deepcopy(data, memo: dict[int, Any] | None = None):
    memo = {} if memo is None else memo
    data_id = id(data)
    if data_id in memo:
        return memo[data_id]
    if type(data) is dict:
        result = {}
        memo[data_id] = result
        for key, value in data.items():
            result[key] = deepcopy(value, memo)
    elif type(data) is list:
        result = []
        memo[data_id] = result
        for item in data:
            result.append(deepcopy(item, memo))
    elif type(data) is tuple:
        result = tuple(deepcopy(item, memo) for item in data)
        if data_id in memo:
            return memo[data_id]
        memo[data_id] = result
    else:
        result = data

    return result


def callback_kwargs_metadata(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Create copyable, JSON-compatible callback metadata without copying user objects."""
    def describe(value: Any) -> str:
        cls = type(value)
        return f"<{cls.__module__}.{cls.__qualname__}>"

    def key_string(key: Any) -> str:
        if type(key) is str:
            return key
        if key is None or type(key) in (int, float, bool):
            return str(key)
        return describe(key)

    def snapshot(value: Any, ancestors: set[int]) -> Any:
        if value is None or type(value) in (str, bool, int, float):
            return value
        if type(value) not in (dict, list, tuple):
            return describe(value)
        if id(value) in ancestors:
            return "<recursive>"
        ancestors.add(id(value))
        try:
            if type(value) is dict:
                return {key_string(key): snapshot(item, ancestors) for key, item in value.items()}
            return [snapshot(item, ancestors) for item in value]
        finally:
            ancestors.remove(id(value))

    return snapshot(kwargs, set())


def deprecation_warnings(model: BaseModel, logger: Logger):
    for field in model.model_fields_set:
        if model.__pydantic_extra__ is not None and field in model.__pydantic_extra__:
            logger.warning(f"Extra config field '{field}'. This will be ignored")
        elif (info := model.model_fields.get(field)) and info.deprecated:
            logger.warning(f"Deprecated field '{field}': {info.deprecation_message}")

        match attr := getattr(model, field):
            case dict():
                for val in attr.values():
                    if isinstance(val, BaseModel):
                        deprecation_warnings(val, logger)
            case BaseModel():
                deprecation_warnings(attr, logger)
