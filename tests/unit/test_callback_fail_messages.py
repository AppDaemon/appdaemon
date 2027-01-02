import functools

import pytest
from appdaemon.exceptions import EventCallbackFail

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]

FUNCREF = functools.partial(print)


def test_event_callback_fail_names_event():
    exc = EventCallbackFail("my_app", FUNCREF, "my_event")
    assert str(exc) == "Event callback failed for 'my_event' from 'my_app'"


def test_event_callback_fail_without_event():
    assert str(EventCallbackFail("my_app", FUNCREF)) == "Event callback failed for app 'my_app'"


def test_event_callback_fail_signature_advice():
    exc = EventCallbackFail("my_app", FUNCREF, "my_event")
    exc.__cause__ = TypeError("wrong arguments")
    lines = str(exc).splitlines()
    assert lines[1:3] == ["wrong arguments", "Event callbacks should have the following signature:"]
