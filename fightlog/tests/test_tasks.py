"""Celery tasks and management commands."""

from contextlib import ExitStack, contextmanager
from datetime import timedelta
from io import StringIO
from unittest import mock

import requests
from celery.exceptions import Retry

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import InterfaceError, OperationalError
from django.test import TestCase
from django.utils import timezone

from fightlog import tasks
from fightlog.locks import LockBusy, cache_lock, retry_conflicts
from fightlog.models import CombatLog, DiscordPost, DiscordWebhook, Fight
from fightlog.services import deletion, ingest, zkb
from fightlog.services.fights import bump_versions
from fightlog.services.rebuild import FightRebuilder

from .test_deletion import combat_log
from .test_kills import Evening, at, killmail
from .test_sides import esi_down
from .utils import (
    ALL_PERMS,
    FIVE_LOGS,
    SAMPLE_LOG,
    fixture_bytes,
    fixture_filename,
    fleet_owner,
    ingest_fixture,
    offline,
)


class TaskTest(TestCase):
    def setUp(self):
        self.user = fleet_owner()

    def test_process_log_task(self):
        log = ingest.accept_upload(self.user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG)).log
        with offline(), self.captureOnCommitCallbacks(execute=False) as callbacks:
            tasks.process_log(log.pk)
        log.refresh_from_db()
        self.assertEqual(log.status, CombatLog.Status.PARSED)
        self.assertTrue(callbacks)  # the rebuild is queued after commit
        tasks.process_log(999999)

    def test_process_log_failure_notifies(self):
        log = ingest.accept_upload(self.user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG)).log
        with (
            mock.patch("fightlog.services.ingest.process_log", side_effect=RuntimeError("boom")),
            mock.patch("fightlog.tasks.notify") as notify,
        ):
            tasks.process_log(log.pk)
        log.refresh_from_db()
        self.assertEqual(log.status, CombatLog.Status.FAILED)
        notify.assert_called()

    def test_rejected_log_notifies(self):
        from .test_parser import log_text

        german = log_text(*["{} Schaden an X".format(i) for i in range(30)]).replace(b"Pilot Listener", b"Pilot 001")
        log = ingest.accept_upload(self.user, "20261025_195145_90000001.txt", german).log
        with mock.patch("fightlog.tasks.notify") as notify:
            tasks.process_log(log.pk)
        log.refresh_from_db()
        self.assertEqual(log.status, CombatLog.Status.REJECTED)
        notify.assert_called()

    def test_rebuild_task_queues_zkill_and_retries_when_busy(self):
        with offline():
            ingest_fixture(self.user, [SAMPLE_LOG], process=True)
        fight = Fight.objects.get()
        Fight.objects.filter(pk=fight.pk).update(data_version=fight.data_version + 1)
        with (
            offline(),
            mock.patch("fightlog.app_settings.FIGHTLOG_ZKB_ENABLED", True),
            mock.patch("fightlog.tasks.link_old_fights.apply_async") as link,
        ):
            tasks.rebuild_fight.apply(args=[fight.pk])
        link.assert_called_once()
        with cache_lock(f"rebuild-{fight.pk}"):
            with mock.patch.object(tasks.rebuild_fight, "retry", side_effect=Retry()) as retry:
                with self.assertRaises(Retry):
                    tasks.rebuild_fight.run(fight.pk)
            retry.assert_called_once()

    def test_link_zkill_task(self):
        with offline():
            ingest_fixture(self.user, FIVE_LOGS)
        fight = max(Fight.objects.all(), key=lambda f: f.engagements.count())
        with mock.patch("fightlog.app_settings.FIGHTLOG_ZKB_ENABLED", False):
            tasks.link_zkill(fight.pk)
        self.assertIsNone(Fight.objects.get(pk=fight.pk).zkb_checked_at)
        recent_end = timezone.now() - timedelta(minutes=30)
        Fight.objects.filter(pk=fight.pk).update(end_at=recent_end)
        with (
            offline(zkb=True),
            mock.patch("fightlog.app_settings.FIGHTLOG_ZKB_ENABLED", True),
            mock.patch("fightlog.tasks.link_zkill.apply_async") as recheck,
            self.captureOnCommitCallbacks(execute=False),
        ):
            tasks.link_zkill(fight.pk, 0)
        self.assertIsNotNone(Fight.objects.get(pk=fight.pk).zkb_checked_at)
        recheck.assert_called_once()
        tasks.link_zkill(999999)

    def test_link_zkill_retries(self):
        fight = Fight.objects.create(title="x", start_at=timezone.now(), end_at=timezone.now())
        with mock.patch("fightlog.app_settings.FIGHTLOG_ZKB_ENABLED", True):
            for exc in (
                zkb.ZkbRateLimited(timezone.now().timestamp() + 5),
                requests.ConnectionError("down"),
                LockBusy("zkb"),  # too many other checks were waiting for their turn
            ):
                with (
                    mock.patch("fightlog.services.zkb.link_fight", side_effect=exc),
                    mock.patch.object(tasks.link_zkill, "retry", side_effect=Retry()),
                ):
                    with self.assertRaises(Retry):
                        tasks.link_zkill.run(fight.pk)

    def test_discord_task(self):
        with offline():
            ingest_fixture(self.user, [SAMPLE_LOG])
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
        post = DiscordPost.objects.create(fight=Fight.objects.get(), webhook=webhook, user=self.user)
        with (
            mock.patch("fightlog.services.discord.send", side_effect=lambda p: p),
            mock.patch("fightlog.tasks.notify") as notify,
        ):
            tasks.post_fight_to_discord(post.pk)
        notify.assert_called_once()
        with (
            mock.patch("fightlog.services.discord.send", side_effect=requests.ConnectionError("x")),
            mock.patch("fightlog.tasks.notify"),
        ):
            tasks.post_fight_to_discord(post.pk)
        post.refresh_from_db()
        self.assertEqual(post.status, DiscordPost.Status.FAILED)
        from fightlog.services.discord import DiscordRateLimited

        with (
            mock.patch("fightlog.services.discord.send", side_effect=DiscordRateLimited(2)),
            mock.patch.object(tasks.post_fight_to_discord, "retry", side_effect=Retry()),
        ):
            with self.assertRaises(Retry):
                tasks.post_fight_to_discord.run(post.pk)
        tasks.post_fight_to_discord(999999)

    def test_reparse_and_purge(self):
        log = ingest.accept_upload(self.user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG)).log
        with mock.patch("fightlog.tasks.process_log.apply_async") as queue:
            self.assertEqual(tasks.reparse_all(), 1)
        queue.assert_called_once()
        CombatLog.objects.filter(pk=log.pk).update(
            status=CombatLog.Status.NO_PVP, purge_after=timezone.now() - timedelta(days=1)
        )
        self.assertEqual(tasks.purge_expired_logs(), 1)

    def test_locks(self):
        with cache_lock("x", blocking=False):
            with self.assertRaises(LockBusy):
                with cache_lock("x", blocking=False):
                    pass


DEADLOCK = OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")


def fails_once(target, name: str, error: Exception = DEADLOCK):
    """Have a function do its work and then lose it: the first call ends with ``error``."""
    original, calls = getattr(target, name), []

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        if len(calls) == 1:
            raise error
        return result

    return mock.patch.object(target, name, wrapper)


@mock.patch("fightlog.locks.time.sleep")
class DeadlockTest(TestCase):
    """MariaDB rolls one of two transactions back when they wait for each other. Its task runs it again."""

    def setUp(self):
        self.user = fleet_owner()

    def test_a_rebuild_is_repeated(self, sleep):
        with offline():
            ingest_fixture(self.user, [SAMPLE_LOG])
            fight = Fight.objects.get()
            pilots = set(fight.participants.values_list("key", flat=True))
            Fight.objects.filter(pk=fight.pk).update(data_version=fight.data_version + 1)
            with fails_once(FightRebuilder, "_save_participants"):
                tasks.rebuild_fight.run(fight.pk)
        fight.refresh_from_db()
        self.assertTrue(fight.is_built)
        self.assertEqual(set(fight.participants.values_list("key", flat=True)), pilots)
        sleep.assert_called_once()

    def test_a_log_is_processed_again(self, sleep):
        log = ingest.accept_upload(self.user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG)).log
        with (
            offline(),
            fails_once(ingest, "_store_parsed"),
            mock.patch("fightlog.tasks.notify") as notify,
            self.captureOnCommitCallbacks(execute=False) as callbacks,
        ):
            tasks.process_log(log.pk)
        log.refresh_from_db()
        self.assertEqual((log.status, log.status_message), (CombatLog.Status.PARSED, ""))
        self.assertEqual(log.engagements.count(), 1)
        self.assertEqual(Fight.objects.count(), 1)
        self.assertTrue(callbacks)  # the rebuild
        notify.assert_not_called()

    def test_a_zkillboard_check_is_repeated(self, sleep):
        with offline():
            ingest_fixture(self.user, FIVE_LOGS)
        fight = max(Fight.objects.all(), key=lambda f: f.engagements.count())
        with (
            offline(zkb=True),
            mock.patch("fightlog.app_settings.FIGHTLOG_ZKB_ENABLED", True),
            fails_once(zkb, "link_fight"),
            self.captureOnCommitCallbacks(execute=False),
        ):
            tasks.link_zkill.run(fight.pk)
        self.assertTrue(zkb.is_covered(fight))

    def test_what_is_not_repeated(self, sleep):
        gone_away = OperationalError(2006, "Server has gone away")
        for error, calls in ((DEADLOCK, 5), (OperationalError(1205, "Lock wait timeout exceeded"), 5), (gone_away, 1)):
            with self.subTest(error=error):
                func = mock.Mock(side_effect=error)
                with self.assertRaises(OperationalError):
                    retry_conflicts(func, 1, 2)
                self.assertEqual(func.mock_calls, [mock.call(1, 2)] * calls)


GONE_AWAY = OperationalError(2006, "Server has gone away")


@contextmanager
def failing(target, name: str, error: Exception, times: int = 1000):
    """Have a function fail its first calls. Yields a list that gets an entry with each call."""
    original, calls = getattr(target, name), []

    def wrapper(*args, **kwargs):
        calls.append(args)
        if len(calls) <= times:
            raise error
        return original(*args, **kwargs)

    with mock.patch.object(target, name, wrapper):
        yield calls


class PassingErrorTest(TestCase):
    """Work that fails because the database is away, or another task holds a lock for long, is tried again later."""

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.evening = stack.enter_context(Evening(self, at("22:30"), []).active())
        self.notify = stack.enter_context(mock.patch("fightlog.tasks.notify"))
        stack.enter_context(mock.patch.object(tasks.app_settings, "FIGHTLOG_ZKB_ENABLED", False))

    def upload(self, name: str = SAMPLE_LOG) -> CombatLog:
        self.evening.upload(name, fixture_bytes(name))
        return CombatLog.objects.latest("pk")

    def runs(self, name: str) -> list[int]:
        """When each run of a task began, in seconds since the start."""
        return [int((when - at("22:30")).total_seconds()) for when, task, _ in self.evening.ran if task == name]

    def test_a_log_is_tried_again_later(self):
        for error in (GONE_AWAY, InterfaceError(0, ""), LockBusy("clustering")):
            with self.subTest(error=error):
                CombatLog.objects.all().delete()
                Fight.objects.all().delete()
                self.evening.now = at("22:30")
                self.evening.ran.clear()
                log = self.upload()
                with failing(ingest, "_store_parsed", error, times=2):
                    self.evening.run_next()
                    log.refresh_from_db()
                    self.assertEqual((log.status, log.status_message), (CombatLog.Status.PARSING, ""))
                    self.evening.run()
                log.refresh_from_db()
                self.assertEqual(log.status, CombatLog.Status.PARSED)
                self.assertEqual(self.runs("process_log"), [0, 30, 150])
                self.assertTrue(Fight.objects.get().is_built)
        self.notify.assert_not_called()

    def test_a_log_fails_after_the_last_try(self):
        log = self.upload()
        with failing(ingest, "_store_parsed", GONE_AWAY), self.assertLogs("extensions.fightlog", "ERROR") as logs:
            self.evening.run()
        log.refresh_from_db()
        self.assertEqual(self.runs("process_log"), [0, 30, 150, 450])
        self.assertEqual((log.status, log.status_message), (CombatLog.Status.FAILED, ingest.FAILED_MESSAGE))
        self.notify.assert_called_once()
        self.assertIn(ingest.FAILED_MESSAGE, self.notify.call_args.args[2])
        for shown in (log.status_message, *self.notify.call_args.args[1:]):
            self.assertNotIn("gone away", shown)
        self.assertIn("gone away", "".join(logs.output))

    def test_other_errors_are_not_tried_again(self):
        log = self.upload()
        with failing(ingest, "_store_parsed", KeyError("bug")), self.assertLogs("extensions.fightlog", "ERROR"):
            self.evening.run()
        log.refresh_from_db()
        self.assertEqual((log.status, self.runs("process_log")), (CombatLog.Status.FAILED, [0]))

    def test_a_log_that_waits_for_its_next_try_is_not_queued_twice(self):
        log = self.upload()
        with failing(ingest, "_store_parsed", GONE_AWAY, times=2):
            for retry in (1, 2):
                self.evening.run_next()
                tasks.process_log.apply_async(args=[log.pk])
                self.assertEqual([retries for *_, retries in self.evening.queue], [retry])
            self.evening.run()
        self.assertEqual(len(self.runs("process_log")), 3)
        # And it leaves the way free for the next one.
        tasks.process_log.apply_async(args=[log.pk])
        self.evening.run()
        self.assertEqual(len(self.runs("process_log")), 4)

    def test_a_rebuild_is_tried_again_later(self):
        self.upload()
        with failing(FightRebuilder, "_save_participants", GONE_AWAY, times=2):
            self.evening.run()
        self.assertEqual(self.runs("rebuild_fight"), [15, 45, 165])
        self.assertTrue(Fight.objects.get().is_built)

    def test_a_change_does_not_wait_for_the_next_try(self):
        self.upload()
        with failing(FightRebuilder, "_save_participants", GONE_AWAY):
            self.evening.run(until=at("22:30:20"))
        self.upload(FIVE_LOGS[1])
        self.evening.run(until=at("22:30:40"))
        self.assertEqual(self.runs("rebuild_fight"), [15, 35])
        self.assertTrue(Fight.objects.get().is_built)
        self.evening.run()

    def test_a_rebuild_that_always_fails_ends(self):
        self.upload()
        with failing(FightRebuilder, "_save_participants", GONE_AWAY) as rebuilds:
            with self.assertRaises(OperationalError):
                self.evening.run()
            self.assertEqual(len(rebuilds), 4)
            self.assertFalse(self.evening.queue)
            # The daily task gives it one more round.
            tasks.purge_expired_logs.apply_async()
            with self.assertRaises(OperationalError):
                self.evening.run()
            self.assertEqual(len(rebuilds), 8)
            self.assertFalse(self.evening.queue)
        self.assertFalse(Fight.objects.get().is_built)

    def test_waiting_for_another_rebuild_does_not_count_as_a_failure(self):
        self.upload()
        self.evening.run_next()
        fight = Fight.objects.get()
        with cache_lock(f"rebuild-{fight.pk}"):
            self.evening.run(until=at("22:32"))
        self.assertGreater(len(self.runs("rebuild_fight")), 5)
        with failing(FightRebuilder, "_save_participants", GONE_AWAY, times=3):
            self.evening.run()
        fight.refresh_from_db()
        self.assertTrue(fight.is_built)


class LookupTest(TestCase):
    """ESI doesn't answer while a fight is built. One of ours shot Pilot 002, who died of it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)
        stack = ExitStack()
        self.addCleanup(stack.close)
        killmails = [killmail(1, "20:19:05", 2, 1)]
        killmails[0]["victim"].update(corporation_id=98808057, alliance_id=99015161)
        self.evening = stack.enter_context(Evening(self, at("22:30"), killmails).active())

    def upload(self, pilot: int = 1) -> None:
        name = f"20261025_195145_{90000000 + pilot}.txt"
        self.evening.upload(name, combat_log(f"Pilot {pilot:03}", ("20:19:", "Pilot 002[SH-R](Rifter)")))

    def fight(self) -> Fight:
        return Fight.objects.get()

    def has_note(self) -> bool:
        return 'id="lookups-banner"' in self.client.get(self.fight().get_absolute_url()).content.decode()

    def rebuilds(self) -> list[str]:
        return [f"{when:%H:%M}" for when, task, _ in self.evening.ran if task == "rebuild_fight"]

    def test_a_fight_is_completed_when_esi_is_back(self):
        with esi_down():
            self.upload()
            self.evening.run(until=at("22:50"))
        enemy = self.fight().participants.get(name="Pilot 002")
        self.assertEqual((enemy.character_id, enemy.alliance_ticker), (None, ""))
        self.assertFalse(self.fight().fight_killmails.exists())
        self.assertTrue(self.has_note())
        self.evening.run(until=at("23:30"))
        enemy = self.fight().participants.get(name="Pilot 002")
        self.assertEqual((enemy.character_id, enemy.alliance_ticker), (90000002, "-PS-"))
        # The checks so far found nothing, because they knew nobody. The next is made at once.
        self.assertEqual(self.fight().fight_killmails.count(), 1)
        self.assertFalse(self.has_note())
        rebuilds = self.rebuilds()
        self.evening.run()
        self.assertEqual(self.rebuilds(), rebuilds)

    def test_a_fight_from_before_the_upgrade_is_completed_by_the_reparse(self):
        """Version 0.3.0 didn't note that something was missing."""
        with esi_down():
            self.upload()
            self.evening.run()
        fight = self.fight()
        del fight.summary["lookups_missing_since"]
        fight.save()
        bump_versions([fight.pk])
        tasks.rebuild_fight.apply_async(args=[fight.pk])
        self.evening.run()
        self.assertEqual(self.fight().fight_killmails.count(), 1)

    def test_a_long_outage_is_left_to_the_daily_task(self):
        with esi_down():
            self.upload()
            self.evening.run()
            rebuilds = self.rebuilds()
            self.assertEqual(rebuilds[:6], ["22:30", "22:35", "22:40", "22:50", "23:10", "23:51"])
            self.assertLess(len(rebuilds), 16)
            tasks.purge_expired_logs.run()
            self.evening.run()
            self.assertEqual(len(self.rebuilds()), len(rebuilds) + 1)
        self.assertTrue(self.has_note())
        tasks.purge_expired_logs.run()
        self.evening.run()
        self.assertFalse(self.has_note())
        self.assertEqual(self.fight().fight_killmails.count(), 1)
        ran = len(self.evening.ran)
        tasks.purge_expired_logs.run()
        self.evening.run()
        self.assertNotIn("rebuild_fight", [task for _, task, _ in self.evening.ran[ran:]])

    def test_a_new_log_does_not_wait_for_the_next_try(self):
        with esi_down():
            self.upload()
            self.evening.run(until=at("22:51"))  # the next try is 20 minutes away
            self.upload(6)
            self.evening.run(until=at("22:52"))
            self.assertEqual(self.fight().summary["logs"], 2)
            self.assertEqual([task.name for _, _, task, _, _ in self.evening.queue].count(tasks.retry_lookups.name), 1)

    def test_an_old_answer_about_a_corporation_is_good_enough(self):
        self.upload()
        self.evening.run()
        self.evening.now += timedelta(days=10)
        with esi_down():
            bump_versions([self.fight().pk])
            tasks.rebuild_fight.apply_async(args=[self.fight().pk])
            self.evening.run()
        self.assertFalse(self.has_note())

    def test_a_deleted_fight_is_not_tried_again(self):
        with esi_down():
            self.upload()
            self.evening.run(until=at("22:31"))
            fight = self.fight()
            deletion.delete_fight(fight, self.user)
            rebuilds = self.rebuilds()
            self.evening.run()
            tasks.purge_expired_logs.run()
            self.evening.run()
        self.assertEqual(self.rebuilds(), rebuilds)


class LeftBehindTest(TestCase):
    """What the daily task finds when tasks failed for good, or were lost with their worker."""

    def setUp(self):
        self.user = fleet_owner(permissions=ALL_PERMS)
        cache.clear()

    def daily(self) -> tuple[list, list]:
        """The options with which it queues logs and rebuilds."""
        with (
            offline(),
            mock.patch.object(tasks.process_log, "apply_async") as logs,
            mock.patch.object(tasks.rebuild_fight, "apply_async") as rebuilds,
            self.captureOnCommitCallbacks(execute=True),
        ):
            tasks.purge_expired_logs()
        return logs.mock_calls, rebuilds.mock_calls

    def test_logs(self):
        log = ingest.accept_upload(self.user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG)).log
        long_ago, just_now = timezone.now() - timedelta(minutes=61), timezone.now() - timedelta(minutes=59)
        for status in CombatLog.Status.values:
            for created_at in (long_ago, just_now):
                with self.subTest(status=status, created_at=created_at):
                    CombatLog.objects.update(status=status, created_at=created_at)
                    is_stuck = status in ("pending", "parsing") and created_at == long_ago
                    self.assertEqual(self.daily()[0], [mock.call(args=[log.pk], priority=8)] * is_stuck)

    def test_fights(self):
        with offline():
            ingest_fixture(self.user, [SAMPLE_LOG])
        fight = Fight.objects.get()
        self.assertEqual(self.daily()[1], [])
        bump_versions([fight.pk])
        once = [mock.call(args=[fight.pk], countdown=0, priority=8)]
        self.assertEqual(self.daily()[1], once)
        deletion.delete_fight(fight, self.user)
        self.assertEqual(self.daily()[1], once)

    def test_what_is_still_queued_is_not_queued_twice(self):
        self.client.force_login(self.user)
        with Evening(self, at("22:30"), []).active() as evening:
            for name in FIVE_LOGS[:2]:
                evening.upload(name, fixture_bytes(name))
            evening.run_next()  # leaves one log and one rebuild in the queue
            CombatLog.objects.update(created_at=evening.now - timedelta(hours=2))
            queued = list(evening.queue)
            tasks.purge_expired_logs.run()
            new = [task.name for due, number, task, *_ in evening.queue if number not in [entry[1] for entry in queued]]
            self.assertEqual(new, ["fightlog.tasks.link_old_fights"])
            cache.clear()  # a restart of Redis lost everything that was queued
            evening.queue.clear()
            tasks.purge_expired_logs.run()
            evening.run()
        self.assertEqual(set(CombatLog.objects.values_list("status", flat=True)), {CombatLog.Status.PARSED})
        self.assertTrue(all(fight.is_built for fight in Fight.objects.all()))


class CommandTest(TestCase):
    def test_reparse_and_rebuild_commands(self):
        user = fleet_owner()
        ingest.accept_upload(user, fixture_filename(SAMPLE_LOG), fixture_bytes(SAMPLE_LOG))
        out = StringIO()
        with offline():
            call_command("fightlog_reparse", "--sync", stdout=out)
            self.assertIn("rebuilt 1 fights", out.getvalue())
            call_command("fightlog_rebuild", "--sync", stdout=out)
        self.assertIn("Rebuilt 1 fights", out.getvalue())
        with (
            mock.patch("fightlog.tasks.process_log.apply_async") as queue,
            self.captureOnCommitCallbacks(execute=False),
        ):
            call_command("fightlog_reparse", "--all", stdout=out)
            call_command("fightlog_rebuild", stdout=out)
        queue.assert_called()
        self.assertIn("Queued 1 rebuilds", out.getvalue())

    def sync(self, command: str, *args, fails: str) -> tuple[str, str, str]:
        """Run a command to the end although something in it fails. Returns its output, its errors and the last word."""
        out, err = StringIO(), StringIO()
        with offline(), self.assertRaises(CommandError) as end, self.assertLogs("extensions.fightlog", "ERROR") as logs:
            call_command(command, *args, "--sync", stdout=out, stderr=err)
        self.assertIn(fails, "".join(logs.output))
        return out.getvalue(), err.getvalue(), str(end.exception)

    def test_reparse_carries_on_after_an_error(self):
        user = fleet_owner()
        with offline():
            logs, _ = ingest_fixture(user, FIVE_LOGS)
        process_log = ingest.process_log
        for bad in (logs[0], logs[2], logs[4]):
            with self.subTest(bad=bad):

                def fail_one(log, bad=bad):
                    if log.pk == bad.pk:
                        raise KeyError("odd line")
                    return process_log(log)

                versions = dict(Fight.objects.values_list("pk", "built_version"))
                with mock.patch.object(ingest, "process_log", fail_one):
                    out, err, end = self.sync("fightlog_reparse", "--all", fails="odd line")
                self.assertIn(f"Re-parsed 4 logs, rebuilt {len(versions)} fights.", out)
                self.assertIn(f"Log {bad.pk} failed: KeyError: 'odd line'", err)
                self.assertIn(f"1 of 5 logs and 0 of {len(versions)} fights failed", end)
                for fight in Fight.objects.all():
                    self.assertTrue(fight.is_built)
                    self.assertGreater(fight.built_version, versions[fight.pk])

    def test_reparse_rebuilds_what_it_touched_when_it_is_stopped(self):
        user = fleet_owner()
        ingest_fixture(user, FIVE_LOGS[:2], process=False)
        process_log = ingest.process_log
        with (
            offline(),
            mock.patch.object(ingest, "process_log", side_effect=[mock.DEFAULT, KeyboardInterrupt], wraps=process_log),
            self.assertRaises(KeyboardInterrupt),
        ):
            call_command("fightlog_reparse", "--sync")
        self.assertTrue(Fight.objects.get().is_built)

    def test_one_fight_that_fails_does_not_stop_the_others(self):
        user = fleet_owner()
        with offline():
            ingest_fixture(user, [SAMPLE_LOG])
        fight = Fight.objects.get()
        bad = Fight.objects.create(title="x", start_at=fight.start_at, end_at=fight.end_at)
        other = Fight.objects.create(title="y", start_at=fight.start_at, end_at=fight.end_at, is_curated=True)
        rebuild = FightRebuilder.run

        def fail_one(rebuilder):
            if rebuilder.fight.pk == bad.pk:
                raise KeyError("odd event")
            return rebuild(rebuilder)

        with mock.patch.object(FightRebuilder, "run", fail_one):
            out, err, end = self.sync("fightlog_rebuild", fails="odd event")
            self.assertIn("Rebuilt 2 fights.", out)
            self.assertIn(f"Fight {bad.pk} failed: KeyError: 'odd event'", err)
            self.assertIn("1 of 3 fights failed", end)
            behind = [pk for pk in (fight.pk, bad.pk, other.pk) if not Fight.objects.get(pk=pk).is_built]
            self.assertEqual(behind, [bad.pk])
            with mock.patch("fightlog.services.clustering.assign_log_engagements", return_value={bad.pk, other.pk}):
                out, _, end = self.sync("fightlog_reparse", "--all", fails="odd event")
        self.assertIn("Re-parsed 1 logs, rebuilt 2 fights.", out)
        self.assertIn("0 of 1 logs and 1 of 3 fights failed", end)
