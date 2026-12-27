"""Cross-process locks on the Django cache, and what to do when the database's own locks clash.

cache_lock uses django-redis' native lock when available, and an add()-based lock otherwise
(the local-memory cache in tests).
"""

import random
import time
import uuid
from contextlib import contextmanager

from django.core.cache import cache
from django.db import OperationalError

from allianceauth.services.hooks import get_extension_logger

logger = get_extension_logger(__name__)

LOCK_CONFLICTS = (1205, 1213)  # MariaDB and MySQL: lock wait timeout, deadlock


class LockBusy(RuntimeError):
    pass


@contextmanager
def cache_lock(name: str, timeout: int = 600, blocking: bool = True, wait: float = 30.0):
    key = f"fightlog-lock-{name}"
    native = getattr(cache, "lock", None)
    if native is not None:
        lock = native(key, timeout=timeout)
        acquired = lock.acquire(blocking=blocking, blocking_timeout=wait if blocking else None)
        if not acquired:
            raise LockBusy(name)
        try:
            yield
        finally:
            try:
                lock.release()
            except Exception:  # pragma: no cover - expired lock
                pass
        return
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait
    while not cache.add(key, token, timeout):
        if not blocking or time.monotonic() > deadline:
            raise LockBusy(name)
        time.sleep(0.05)
    try:
        yield
    finally:
        if cache.get(key) == token:
            cache.delete(key)


def retry_conflicts(func, *args, attempts: int = 5):
    """Call ``func``, and again when the database gave up its transaction in favour of another one.

    Two tasks that write at the same moment can deadlock although they work on different fights,
    because InnoDB also locks rows it only reads past. It then rolls one of them back, and that one
    only has to run again. Not for use inside a transaction: the database drops all of that.
    """
    for attempt in range(1, attempts):
        try:
            return func(*args)
        except OperationalError as ex:
            if not ex.args or ex.args[0] not in LOCK_CONFLICTS:
                raise
            name = getattr(func, "__name__", func)
            logger.info("%s lost its database transaction to another one, trying again: %s", name, ex)
            time.sleep(random.uniform(0.1, 0.5) * attempt)
    return func(*args)
