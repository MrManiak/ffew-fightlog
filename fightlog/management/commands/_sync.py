"""What the commands share that can do their work here instead of queueing tasks (--sync)."""

from django.core.management.base import BaseCommand

from allianceauth.services.hooks import get_extension_logger

from fightlog.locks import drop_broken_connection, retry_conflicts

logger = get_extension_logger(__name__)


def run_each(command: BaseCommand, kind: str, ids, func) -> int:
    """Call ``func`` with each ID. One that fails is named and doesn't stop the others. Returns how many failed."""
    failed = 0
    for pk in ids:
        try:
            retry_conflicts(func, pk)
        except Exception as ex:  # noqa: BLE001 - whatever it is, the others can still work
            logger.exception("%s %s failed", kind, pk)
            command.stderr.write(f"{kind} {pk} failed: {type(ex).__name__}: {ex}")
            failed += 1
            drop_broken_connection()
    return failed
