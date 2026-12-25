"""Bounded in-process admission for authentication attempts."""

import time
from collections import deque


class AuthRateLimiter:
    def __init__(self) -> None:
        self.attempts: dict[tuple[str, str], deque[float]] = {}
        self.inflight = 0

    def admit(self, source: str, subject: str | None = None) -> bool:
        now = time.monotonic()
        for key in list(self.attempts):
            attempts = self.attempts[key]
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if not attempts:
                del self.attempts[key]
        source_key: tuple[str, str] = ("source", source)
        keys: list[tuple[str, str]] = [source_key]
        if subject is not None:
            keys.append(("user", subject))
        if (
            len(self.attempts.get(source_key, ())) >= 30
            or (subject is not None and len(self.attempts.get(("user", subject), ())) >= 10)
            or len(self.attempts) + sum(key not in self.attempts for key in keys) > 4096
            or self.inflight >= 4
        ):
            return False
        for key in keys:
            self.attempts.setdefault(key, deque()).append(now)
        self.inflight += 1
        return True

    def release(self) -> None:
        self.inflight -= 1
