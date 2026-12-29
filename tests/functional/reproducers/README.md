# REL-13 lifecycle race reproducer

From the AppDaemon repository root, using the project's test environment:

```sh
python -m pytest -q tests/functional/reproducers/reproduce_app_generation_race.py
```

This uses the isolated `configured_appdaemon` fixture, not a live installation.
The expected regression is a failing assertion: an older stop clears the
replacement application's callback and timer and marks it stopped. The filename
keeps this known failing reproducer out of normal pytest discovery.

Existing focused tests for nested lifecycle operations and cancellation are:

```sh
python -m pytest -q \
  tests/functional/test_app_services.py::test_manual_start_hook_can_wait_for_another_app_initialized \
  tests/functional/test_app_services.py::test_stop_cancels_start_waiting_for_scanner_lock
```
