from __future__ import annotations

import threading
import traceback
from collections.abc import Callable

from tests.concurrency._helpers import run_concurrently


class ConcurrentRunner:
    """Run targets concurrently and fail the test if any worker fails."""

    def __init__(self) -> None:
        self.errors: list[BaseException] = []
        self._errors_lock = threading.Lock()

    def run(self, *targets: Callable[[], object]) -> None:
        if not targets:
            return

        errors = run_concurrently(*targets)
        if errors:
            self.errors = errors
            details = "\n".join(
                "".join(traceback.format_exception(error))
                for error in errors
            )
            raise AssertionError(
                f"{len(errors)} concurrent worker(s) failed:\n{details}"
            )

    def _safe(
        self,
        target: Callable[[], object],
        barrier: threading.Barrier,
    ) -> None:
        from django.db import close_old_connections, connections

        try:
            close_old_connections()
            barrier.wait()
            target()
        except BaseException as exc:
            with self._errors_lock:
                self.errors.append(exc)
        finally:
            connections.close_all()
