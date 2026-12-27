from django.core.management.base import BaseCommand, CommandError

from fightlog.models import CombatLog
from fightlog.parser import PARSER_VERSION

from ._sync import run_each


class Command(BaseCommand):
    help = "Re-parse logs written by an older parser version (or all logs with --all)."

    def add_arguments(self, parser):
        parser.add_argument("--all", action="store_true", help="Re-parse every log, not just stale ones.")
        parser.add_argument("--sync", action="store_true", help="Run here instead of queueing Celery tasks.")

    def handle(self, *args, **options):
        from fightlog.tasks import process_log

        logs = CombatLog.objects.exclude(status=CombatLog.Status.REJECTED)
        if not options["all"]:
            logs = logs.filter(parser_version__lt=PARSER_VERSION)
        ids = list(logs.values_list("pk", flat=True))
        if options["sync"]:
            self.run_here(ids)
            return
        # process_log queues the rebuilds of the fights each log touches.
        for log_id in ids:
            process_log.apply_async(args=[log_id], priority=8)
        self.stdout.write(self.style.SUCCESS(f"Queued {len(ids)} logs for re-parsing."))

    def run_here(self, ids: list[int]) -> None:
        from fightlog.services import ingest
        from fightlog.services.rebuild import rebuild_fight

        affected: set[int] = set()

        def reparse(log_id: int) -> None:
            log = CombatLog.objects.filter(pk=log_id).first()
            if log:
                affected.update(ingest.process_log(log))

        try:
            logs_failed = run_each(self, "Log", ids, reparse)
        finally:  # also after Ctrl+C: the logs that are done no longer count as stale, so a second run skips them
            fights_failed = run_each(self, "Fight", sorted(affected), rebuild_fight)
        done, rebuilt = len(ids) - logs_failed, len(affected) - fights_failed
        self.stdout.write(self.style.SUCCESS(f"Re-parsed {done} logs, rebuilt {rebuilt} fights."))
        if logs_failed or fights_failed:
            raise CommandError(
                f"{logs_failed} of {len(ids)} logs and {fights_failed} of {len(affected)} fights failed. "
                "The daily task will try them again."
            )
