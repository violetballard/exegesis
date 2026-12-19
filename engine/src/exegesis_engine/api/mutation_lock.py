"""The application service's mutation lock for its public writers.

Every executor action runs under the service's mutation lock. A public writer
that the client calls on a worker thread, outside any action, takes the same
lock through ``holding_mutation_lock``, so its write waits for a running
action instead of landing beside it.
"""
from __future__ import annotations

import functools
from typing import Any, Callable


def holding_mutation_lock(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a public writer of the service under its mutation lock.

    The lock keeps the documented lock order: the mutation lock is taken
    before the store's. Inside an action the thread already holds the lock,
    which is reentrant, so a writer nested in an action runs as before.
    """

    @functools.wraps(method)
    def locked(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._mutation_lock:
            return method(self, *args, **kwargs)

    return locked
