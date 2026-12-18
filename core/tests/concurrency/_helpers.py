from __future__ import annotations

import threading
from collections.abc import Callable


_WORKER_JOIN_TIMEOUT = 30
_BARRIER_TIMEOUT = 10


def run_concurrently(
    *targets: Callable[[], object],
    barrier_timeout: float = _BARRIER_TIMEOUT,
    join_timeout: float = _WORKER_JOIN_TIMEOUT,
) -> list[BaseException]:
    """Run targets in threads on independent connections.

    Every worker:
      - calls close_old_connections() before its body,
      - synchronizes at a shared Barrier (barrier_timeout),
      - runs its body,
      - closes its own thread-local connection in its own finally,
      - signals completion via a per-worker Event.

    The main thread waits for every Event before returning, so
    pytest-django's flush() in teardown never races with an open
    worker connection. Without this, AccessExclusiveLock from flush()
    deadlocks against RowExclusiveLock held by a worker whose
    finally: connections.close_all() has not completed yet.

    Returns the list of exceptions raised by workers. Caller must
    assert errors == [] for the happy path.
    """
    if not targets:
        return []

    from django.db import close_old_connections, connections

    barrier = threading.Barrier(len(targets), timeout=barrier_timeout)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    done_events: list[threading.Event] = []

    def worker(target: Callable[[], object], done: threading.Event) -> None:
        try:
            close_old_connections()
            barrier.wait()
            target()
        except BaseException as exc:  # noqa: BLE001
            with errors_lock:
                errors.append(exc)
        finally:
            # Close THIS thread's connection inside this thread so the
            # worker connection is actually closed before done.set().
            connections.close_all()
            done.set()

    threads: list[threading.Thread] = []
    for index, target in enumerate(targets, start=1):
        done = threading.Event()
        done_events.append(done)
        thread = threading.Thread(
            target=worker,
            args=(target, done),
            name=f"concurrent-worker-{index}",
            daemon=False,
        )
        threads.append(thread)
        thread.start()

    # Wait for BOTH: every worker signaled done AND every thread joined.
    # done.wait(timeout) guarantees the worker's finally has run (i.e.
    # connections.close_all() has completed in that thread). thread.join
    # guarantees the thread has actually terminated.
    for done in done_events:
        if not done.wait(timeout=join_timeout):
            raise AssertionError(
                "Concurrent worker did not finish its cleanup within "
                f"{join_timeout}s."
            )

    for thread in threads:
        thread.join(timeout=5)
        if thread.is_alive():
            raise AssertionError(
                f"Concurrent worker thread {thread.name!r} is still alive "
                "after its completion event was set."
            )

    # Also close any connection the main thread opened during arrange.
    close_old_connections()
    connections.close_all()

    return errors