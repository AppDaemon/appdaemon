# REL-13 lifecycle race regression

From the AppDaemon repository root, using the project's test environment:

```sh
python -m pytest -q tests/functional/reproducers/reproduce_app_generation_race.py
```

The preserved reproducer uses the isolated `configured_appdaemon` fixture, not
a live installation, and now passes. The permanent regression is also included
in `tests/functional/test_app_lifecycle_generations.py`; it verifies that a
retiring generation cannot remove replacement registrations or state.

Existing focused tests for nested lifecycle operations and cancellation are:

```sh
python -m pytest -q \
  tests/functional/test_app_services.py::test_manual_start_hook_can_wait_for_another_app_initialized \
  tests/functional/test_app_services.py::test_stop_cancels_start_waiting_for_scanner_lock
```
