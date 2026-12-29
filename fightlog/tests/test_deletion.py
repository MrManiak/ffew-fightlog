"""Deleting fights: mark as deleted, restore, purge, and what everyone sees in between."""

import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.db.models import F
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from fightlog import app_settings, tasks
from fightlog.locks import LockBusy, cache_lock
from fightlog.models import CombatLog, CombatLogUpload, DiscordPost, DiscordWebhook, Engagement, Fight, FightChange
from fightlog.services import curation, deletion, ingest, zkb
from fightlog.services.fights import can_edit, can_view
from fightlog.services.rebuild import FightRebuilder, rebuild_fight

from .test_parser import DMG_OUT, HEADER, TACKLE
from .test_views import ViewTestCase
from .utils import ALL_PERMS, FIVE_LOGS, fixture_bytes, fixture_filename, fleet_owner, make_user, offline

EARLY, LATE = "20:19:", "22:40:"
ENEMY_A, ENEMY_B = "A[X](Rifter)", "B[Y](Rifter)"


def combat_log(listener: str, *stretches: tuple[str, str], hits: int = 8) -> bytes:
    """A gamelog with ``hits`` hits on ``label``, one a second, from each ``minute``."""
    lines = [HEADER.replace("Pilot Listener", listener)]
    for minute, label in stretches:
        for i in range(hits):
            hit = DMG_OUT.format(n=100 + i, label=label, weapon="425mm AutoCannon II", q="Hits")
            lines.append(f"[ 2026.10.25 {minute}{i:02d} ] (combat) {hit}\n")
    return "".join(lines).encode("utf-8")


def watch_log(listener: str, minute: str = EARLY, tackles: int = 8) -> bytes:
    """A gamelog of somebody who only watched: Foe tackles Friend, one attempt a second."""
    line = TACKLE.format(src="Rifter [X] [Foe]", tgt="<u><b>Rifter [Y] [Friend]</b></u>")
    lines = [HEADER.replace("Pilot Listener", listener)]
    lines += [f"[ 2026.10.25 {minute}{i:02d} ] (combat) {line}\n" for i in range(tackles)]
    return "".join(lines).encode("utf-8")


class DeletionTestCase(TestCase):
    """Two fights an evening apart. Pilot 001's log is in both, Pilot 006's only in the early one."""

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)
        cls.shared = cls.upload(combat_log("Pilot 001", (EARLY, ENEMY_A), (LATE, ENEMY_B)), 90000001)
        cls.single = cls.upload(combat_log("Pilot 006", (EARLY, ENEMY_A)), 90000006)

    @classmethod
    def upload(cls, data: bytes, character_id: int) -> CombatLog:
        log = ingest.accept_upload(cls.user, f"20261025_195145_{character_id}.txt", data).log
        ingest.process_log(log)
        return log

    def setUp(self):
        self.early, self.late = Fight.objects.order_by("start_at")

    def delete(self, fight: Fight | None = None, reason: str = "") -> Fight:
        fight = fight or self.early
        self.assertTrue(deletion.delete_fight(fight, self.user, reason))
        return fight


class DeleteAndRestoreTest(DeletionTestCase):
    def test_fixture(self):
        self.assertEqual(Fight.objects.count(), 2)
        self.assertEqual(self.early.engagements.count(), 2)
        self.assertEqual(self.late.engagements.count(), 1)

    def test_delete_marks_the_fight_and_keeps_everything(self):
        before = timezone.now()
        fight = self.delete(reason="  a duel, not a fight  ")
        fight.refresh_from_db()
        self.assertTrue(fight.is_deleted)
        self.assertEqual((fight.deleted_by, fight.deleted_reason), (self.user, "a duel, not a fight"))
        days = (fight.purge_after - fight.deleted_at).days
        self.assertEqual(days, app_settings.FIGHTLOG_DELETED_FIGHT_RETENTION_DAYS)
        self.assertEqual(days, 7)
        self.assertGreaterEqual(fight.deleted_at, before)
        self.assertEqual(fight.engagements.count(), 2)
        self.assertEqual(CombatLog.objects.count(), 2)
        change = fight.changes.get()
        self.assertEqual((change.action, change.user), (FightChange.Action.DELETE, self.user))
        self.assertFalse(fight.is_curated)
        # Deleting twice changes nothing.
        self.assertFalse(deletion.delete_fight(fight, self.user, "again"))
        self.assertEqual(Fight.objects.get(pk=fight.pk).deleted_reason, "a duel, not a fight")

    def test_the_retention_is_a_setting(self):
        with mock.patch.object(app_settings, "FIGHTLOG_DELETED_FIGHT_RETENTION_DAYS", 30):
            fight = self.delete()
            self.assertEqual(deletion.retention_label(), "30 days")
        self.assertEqual((fight.purge_after - fight.deleted_at).days, 30)
        with mock.patch.object(app_settings, "FIGHTLOG_DELETED_FIGHT_RETENTION_DAYS", 1):
            self.assertEqual(deletion.retention_label(), "1 day")

    def test_restore_brings_it_back_as_it_was(self):
        fight = self.delete(reason="oops")
        with (
            mock.patch.object(app_settings, "FIGHTLOG_ZKB_ENABLED", True),
            mock.patch("fightlog.tasks.link_old_fights.apply_async") as link,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(deletion.restore_fight(fight, self.user))
        link.assert_called_once()  # zKillboard checks were skipped while it was deleted
        fight.refresh_from_db()
        self.assertFalse(fight.is_deleted)
        self.assertEqual((fight.deleted_by, fight.deleted_reason, fight.purge_after), (None, "", None))
        self.assertEqual(fight.engagements.count(), 2)
        self.assertEqual(list(fight.changes.values_list("action", flat=True)), ["restore", "delete"])
        self.assertFalse(deletion.restore_fight(fight, self.user))

    def test_a_rebuild_in_progress_does_not_undo_a_delete(self):
        rebuilder = FightRebuilder(Fight.objects.get(pk=self.early.pk))  # its copy predates the delete
        self.delete()
        with offline():
            rebuilder.run()
        self.assertTrue(Fight.objects.get(pk=self.early.pk).is_deleted)

    def test_deleted_fights_are_for_curators_only_and_read_only(self):
        member = make_user("member")
        self.assertTrue(can_view(member, self.early))
        self.assertTrue(can_edit(self.user, self.early))
        fight = self.delete()
        self.assertFalse(can_view(member, fight))
        self.assertTrue(can_view(self.user, fight))
        self.assertFalse(can_edit(self.user, fight))

    def test_zkill_is_not_asked_about_deleted_fights(self):
        fight = self.delete()
        with (
            mock.patch.object(app_settings, "FIGHTLOG_ZKB_ENABLED", True),
            mock.patch("fightlog.services.zkb.link_fight") as link,
        ):
            tasks.link_zkill(fight.pk)
        link.assert_not_called()

    def test_a_zkill_check_in_progress_does_not_undo_a_delete(self):
        def fetch(*args):
            # What a curator does while the slow requests run.
            deletion.delete_fight(Fight.objects.get(pk=self.early.pk), self.user, "oops")
            Fight.objects.filter(pk=self.early.pk).update(notes="written meanwhile")
            return []

        with (
            mock.patch.object(zkb, "_seed_entities", return_value=[("character", 1)]),
            mock.patch.object(zkb, "fetch_entity_kills", side_effect=fetch),
        ):
            zkb.link_fight(Fight.objects.get(pk=self.early.pk))
        fight = Fight.objects.get(pk=self.early.pk)
        self.assertEqual((fight.is_deleted, fight.deleted_reason), (True, "oops"))
        self.assertIsNotNone(fight.purge_after)
        self.assertEqual(fight.notes, "written meanwhile")
        self.assertIsNotNone(fight.zkb_checked_at)

    def test_a_merge_does_not_undo_a_delete(self):
        stale = Fight.objects.get(pk=self.early.pk)  # its copy predates the delete
        self.delete()
        merged = curation.merge_fights([stale, self.late])
        self.assertEqual(merged.pk, self.early.pk)
        self.assertTrue(Fight.objects.get(pk=self.early.pk).is_deleted)

    def test_a_queued_discord_post_is_not_sent_after_a_delete(self):
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
        post = DiscordPost.objects.create(fight=self.early, webhook=webhook, user=self.user)
        self.delete()
        with mock.patch("fightlog.services.discord.requests.post") as send, mock.patch.object(tasks, "notify") as told:
            tasks.post_fight_to_discord(post.pk)
        send.assert_not_called()
        post.refresh_from_db()
        self.assertEqual((post.status, post.error), (DiscordPost.Status.FAILED, "The fight was deleted."))
        self.assertEqual(told.call_args.args[1], "Discord post failed")


class LateUploadTest(DeletionTestCase):
    def test_a_late_log_joins_the_deleted_fight(self):
        fight = self.delete()
        late_log = self.upload(combat_log("Pilot 007", (EARLY, ENEMY_A)), 90000007)
        self.assertEqual(Fight.objects.count(), 2)
        self.assertEqual(Engagement.objects.get(log=late_log).fight, fight)
        self.assertTrue(Fight.objects.get(pk=fight.pk).is_deleted)

    def test_an_observer_log_joins_the_deleted_fight_it_overlaps(self):
        # No named pilots in it, so it can only be placed by time (third-party tackle seen from off grid).
        fight = self.delete()
        name = FIVE_LOGS[4]
        log = ingest.accept_upload(self.user, fixture_filename(name), fixture_bytes(name)).log
        ingest.process_log(log)
        self.assertEqual(Fight.objects.count(), 2)
        self.assertEqual(set(log.engagements.values_list("fight", flat=True)), {fight.pk})

    def test_a_log_that_names_the_watcher_of_a_deleted_fight_joins_it(self):
        between = "21:30:"
        watched = self.upload(watch_log("Pilot 007", between), 90000007).engagements.get().fight
        self.delete(watched)
        log = self.upload(combat_log("Pilot 013", (between, "Pilot 007[FFEW](Rifter)")), 90000013)
        self.assertEqual(log.engagements.get().fight, watched)
        self.assertTrue(Fight.objects.get(pk=watched.pk).is_deleted)

    def test_a_visible_fight_wins_over_a_deleted_one(self):
        # A second fight at the same time, against other people: the two only share a later log.
        self.upload(combat_log("Pilot 013", (EARLY, "C[Z](Rifter)")), 90000013)
        self.assertEqual(Fight.objects.count(), 3)
        visible = Fight.objects.get(engagements__log__listener_name="Pilot 013")
        self.delete()
        bridge = self.upload(combat_log("Pilot 007", (EARLY, ENEMY_A), (EARLY, "C[Z](Rifter)")), 90000007)
        self.assertEqual(Engagement.objects.get(log=bridge).fight, visible)
        self.assertEqual(Fight.objects.count(), 3)  # and nothing was merged

    def test_deleted_fights_are_never_merged(self):
        self.upload(combat_log("Pilot 013", (EARLY, "C[Z](Rifter)")), 90000013)
        other = Fight.objects.get(engagements__log__listener_name="Pilot 013")
        self.delete()
        self.delete(other)
        bridge = self.upload(combat_log("Pilot 007", (EARLY, ENEMY_A), (EARLY, "C[Z](Rifter)")), 90000007)
        self.assertEqual(Fight.objects.count(), 3)
        self.assertTrue(Engagement.objects.get(log=bridge).fight.is_deleted)

    def test_a_log_in_a_long_break_of_a_merged_fight(self):
        merged = curation.merge_fights([self.early, self.late], self.user)
        between = "21:30:"
        for deleted in (False, True):
            if deleted:
                self.delete(merged)
            # Not a part of it, or it would be hidden and purged with a deleted fight.
            log = self.upload(combat_log("Pilot 007", (between, ENEMY_A)), 90000007)
            fight = log.engagements.get().fight
            self.assertNotEqual(fight, merged)
            self.assertFalse(fight.is_deleted)
            if not deleted:
                curation.delete_log(log, self.user)
        # A fight that was going on then gets it, also when that one is deleted.
        self.delete(fight)
        log = self.upload(combat_log("Pilot 008", (between, ENEMY_A)), 90000008)
        self.assertEqual(log.engagements.get().fight, fight)

    def test_a_visible_fight_wins_in_a_short_break_too(self):
        later, between = [
            self.upload(combat_log(f"Pilot {n:03}", (clock, ENEMY_A)), 90000000 + n).engagements.get().fight
            for n, clock in ((8, "20:40:"), (9, "20:30:"))
        ]
        merged = curation.merge_fights([self.early, later], self.user)
        self.delete(between)
        log = self.upload(combat_log("Pilot 007", ("20:30:", ENEMY_A)), 90000007)
        self.assertEqual(log.engagements.get().fight, merged)

    def test_an_observer_log_is_placed_by_time_even_when_its_fight_is_deleted(self):
        name = FIVE_LOGS[4]
        log = ingest.accept_upload(self.user, fixture_filename(name), fixture_bytes(name)).log
        # An unrelated visible fight starts within the merge tolerance after the deleted one.
        start = self.early.end_at + timedelta(minutes=4)
        other = Fight.objects.create(title="Other", start_at=start, end_at=start + timedelta(minutes=3))
        self.delete()
        ingest.process_log(log)
        engagement = log.engagements.get()
        self.assertGreater(start, engagement.end_at)
        self.assertLess(start, engagement.end_at + timedelta(seconds=120))
        self.assertEqual(engagement.fight, self.early)
        other.refresh_from_db()
        self.assertEqual(other.start_at, start)
        # When both cover it equally, the visible one gets it.
        Fight.objects.filter(pk=other.pk).update(start_at=self.early.start_at)
        log.engagements.all().delete()
        ingest.process_log(log)
        self.assertEqual(log.engagements.get().fight, other)


class ReparseTest(DeletionTestCase):
    """A log that is parsed again stays in its deleted fight, even when nothing else is in that fight."""

    ALONE = ("21:30:", "D[W](Rifter)")

    def setUp(self):
        super().setUp()
        self.log = self.upload(combat_log("Pilot 007", self.ALONE), 90000007)
        self.fight = self.delete(Fight.objects.get(engagements__log=self.log))

    def replace(self, *stretches, hits: int = 8) -> ingest.UploadResult:
        data = combat_log("Pilot 007", *stretches, hits=hits)
        result = ingest.accept_upload(self.user, "20261025_195145_90000007.txt", data)
        self.assertEqual(result.status, "replaced")
        return result

    def test_a_reparse_keeps_the_fight_deleted(self):
        affected = ingest.process_log(self.log)
        self.assertEqual(affected, {self.fight.pk})
        self.assertEqual(self.log.engagements.get().fight, self.fight)
        self.assertEqual(Fight.objects.count(), 3)
        self.assertTrue(Fight.objects.get(pk=self.fight.pk).is_deleted)

    def test_a_longer_copy_keeps_the_fight_deleted(self):
        # The fight goes on in the longer copy, and a new one follows two hours later.
        result = self.replace(self.ALONE, ("23:50:", ENEMY_B))
        self.assertEqual(self.log.engagements.get().fight, self.fight)  # until it is processed
        ingest.process_log(result.log)
        placed = {f"{e.start_at:%H:%M}": e.fight for e in self.log.engagements.select_related("fight")}
        self.assertEqual(placed["21:30"], self.fight)
        self.assertFalse(placed["23:50"].is_deleted)
        self.assertEqual(Fight.objects.count(), 4)

    def test_the_deleted_fight_grows_with_a_longer_copy(self):
        ingest.process_log(self.replace(self.ALONE, ("21:31:", self.ALONE[1])).log)
        self.assertEqual(self.log.engagements.get().fight, self.fight)
        self.fight.refresh_from_db()
        self.assertEqual(f"{self.fight.end_at:%H:%M}", "21:31")

    def test_a_deleted_half_of_a_split_stays_deleted_and_the_other_half_visible(self):
        log = self.upload(combat_log("Pilot 013", ("21:50:", "E[V](Rifter)"), hits=20), 90000013)
        visible = Fight.objects.get(engagements__log=log)
        deleted = self.delete(curation.split_fight(visible, visible.start_at + timedelta(seconds=5), self.user))
        ingest.process_log(log)
        self.assertEqual(list(log.engagements.values_list("fight", "event_count")), [(visible.pk, 5), (deleted.pk, 15)])
        self.assertEqual([e.fight.is_deleted for e in log.engagements.all()], [False, True])

    def test_a_purge_during_a_reparse_is_final(self):
        parse = ingest.parse_log

        def purge_meanwhile(*args):
            parsed = parse(*args)
            deletion.purge_fight(fight)
            return parsed

        for log, fight in ((self.log, self.fight), (self.shared, self.delete())):
            with mock.patch.object(ingest, "parse_log", side_effect=purge_meanwhile):
                ingest.process_log(CombatLog.objects.get(pk=log.pk))
        self.assertFalse(CombatLog.objects.filter(pk=self.log.pk).exists())
        self.shared.refresh_from_db()
        self.assertEqual(len(self.shared.purged_ranges), 1)
        self.assertEqual([f"{e.start_at:%H:%M}" for e in self.shared.engagements.all()], [LATE[:5]])
        self.assertFalse(Fight.objects.exclude(start_at__hour=22).exists())

    def test_a_purge_before_a_longer_copy_is_processed_is_final(self):
        result = self.replace(self.ALONE, ("23:50:", ENEMY_B))
        deletion.purge_fight(self.fight)
        self.assertEqual(ingest.process_log(result.log), set())
        self.assertFalse(CombatLog.objects.filter(pk=self.log.pk).exists())
        self.assertEqual(Fight.objects.count(), 2)

    def test_a_longer_copy_that_comes_in_during_a_parse_is_parsed_too(self):
        parse = ingest.parse_log

        def replace_meanwhile(*args):
            parsed = parse(*args)
            if running.call_count == 1:
                self.replace(self.ALONE, ("23:50:", ENEMY_B))
            return parsed

        with mock.patch.object(ingest, "parse_log", side_effect=replace_meanwhile) as running:
            ingest.process_log(CombatLog.objects.get(pk=self.log.pk))
        self.log.refresh_from_db()
        self.assertEqual(self.log.status, CombatLog.Status.PARSED)
        self.assertIn(b"23:50:", self.log.raw_bytes())
        self.assertEqual([f"{e.start_at:%H:%M}" for e in self.log.engagements.all()], ["21:30", "23:50"])


class PurgeTest(DeletionTestCase):
    def test_merge_ranges(self):
        self.assertEqual(
            deletion.merge_ranges([[50, 60], [1, 5], [5, 9], [20, 30], [25, 26]]), [[1, 9], [20, 30], [50, 60]]
        )
        self.assertEqual(deletion.merge_ranges([]), [])

    def test_purge_deletes_the_fight_and_the_logs_only_it_uses(self):
        fight = self.delete()
        span = [
            [int(e.start_at.timestamp()), int(e.end_at.timestamp())] for e in fight.engagements.filter(log=self.shared)
        ]
        result = deletion.purge_fight(fight, self.user)
        self.assertEqual((result.fights, result.logs_deleted, result.logs_trimmed), (1, 1, 1))
        self.assertFalse(Fight.objects.filter(pk=fight.pk).exists())
        self.assertFalse(CombatLog.objects.filter(pk=self.single.pk).exists())
        # The log the later fight also uses stays, without the deleted fight's part.
        self.shared.refresh_from_db()
        self.assertEqual(self.shared.purged_ranges, span)
        self.assertEqual(list(self.shared.engagements.values_list("fight", flat=True)), [self.late.pk])
        self.late.refresh_from_db()
        self.assertFalse(self.late.is_deleted)

    def test_a_reparse_does_not_bring_a_purged_fight_back(self):
        deletion.purge_fight(self.delete())
        self.shared.refresh_from_db()
        ingest.process_log(self.shared)
        engagement = self.shared.engagements.get()
        self.assertEqual(f"{engagement.start_at:%H:%M}", LATE[:5])
        self.assertFalse(Fight.objects.filter(start_at__hour=20).exists())

    def test_purging_half_of_a_split_fight_trims_the_log_to_the_second(self):
        # One 20-second engagement, cut in two by a curator: the purged half's range ends where the kept half begins.
        log = self.upload(combat_log("Pilot 007", ("21:30:", "D[W](Rifter)"), hits=20), 90000007)
        first_half = Fight.objects.get(engagements__log=log)
        start, cut = first_half.start_at, first_half.start_at + timedelta(seconds=10)
        second_half = curation.split_fight(first_half, cut, self.user)
        deletion.purge_fight(self.delete(second_half))
        log.refresh_from_db()
        self.assertEqual(log.purged_ranges, [[int(cut.timestamp()), int(cut.timestamp()) + 9]])
        kept = log.engagements.get()
        self.assertEqual((kept.fight, kept.event_count), (first_half, 10))
        # A re-parse finds the whole engagement again and leaves out exactly the purged seconds, ends included.
        ingest.process_log(log)
        again = log.engagements.get()
        self.assertEqual((again.event_count, again.start_at, again.end_at), (10, start, cut - timedelta(seconds=1)))

    def test_each_purge_adds_its_range_to_a_shared_log(self):
        stretches = [("20:40:", "D[W](Rifter)"), ("21:10:", "E[V](Rifter)"), ("21:50:", "F[U](Rifter)")]
        log = self.upload(combat_log("Pilot 007", *stretches), 90000007)
        first, second, third = Fight.objects.filter(engagements__log=log).order_by("start_at")
        deletion.purge_fight(self.delete(first))
        deletion.purge_fight(self.delete(second))
        log.refresh_from_db()
        self.assertEqual(len(log.purged_ranges), 2)
        self.assertEqual(list(log.engagements.values_list("fight", flat=True)), [third.pk])
        ingest.process_log(log)
        self.assertEqual([f"{e.start_at:%H:%M}" for e in log.engagements.all()], ["21:50"])

    def test_a_longer_copy_of_a_trimmed_log_stays_trimmed(self):
        deletion.purge_fight(self.delete())
        longer = combat_log("Pilot 001", (EARLY, ENEMY_A), (LATE, ENEMY_B), ("23:50:", ENEMY_B))
        result = ingest.accept_upload(self.user, "20261025_195145_90000001.txt", longer)
        self.assertEqual((result.status, result.log), ("replaced", self.shared))
        ingest.process_log(result.log)
        self.assertEqual([f"{e.start_at:%H:%M}" for e in self.shared.engagements.all()], ["22:40", "23:50"])

    def test_a_log_whose_fights_are_all_purged_goes_with_the_last_one(self):
        deletion.purge_fight(self.delete())
        self.assertTrue(CombatLog.objects.filter(pk=self.shared.pk).exists())
        result = deletion.purge_fight(self.delete(self.late))
        self.assertEqual((result.logs_deleted, result.logs_trimmed), (1, 0))
        self.assertEqual((Fight.objects.count(), CombatLog.objects.count(), Engagement.objects.count()), (0, 0, 0))

    def test_only_deleted_fights_can_be_purged(self):
        self.assertIsNone(deletion.purge_fight(self.early))
        self.assertEqual(Fight.objects.count(), 2)
        self.assertEqual(CombatLog.objects.count(), 2)

    def test_a_fight_being_rebuilt_is_not_purged(self):
        fight = self.delete()
        with cache_lock(f"rebuild-{fight.pk}"):
            with self.assertRaises(LockBusy):
                deletion.purge_fight(fight)
            Fight.objects.filter(pk=fight.pk).update(purge_after=timezone.now() - timedelta(minutes=1))
            self.assertEqual(deletion.purge_expired_fights().fights, 0)
        self.assertTrue(Fight.objects.filter(pk=fight.pk).exists())
        self.assertEqual(deletion.purge_expired_fights().fights, 1)

    def test_the_daily_task_purges_once_the_retention_is_over(self):
        fight = self.delete()
        self.assertEqual(tasks.purge_expired_logs(), 0)
        self.assertTrue(Fight.objects.filter(pk=fight.pk).exists())
        Fight.objects.filter(pk=fight.pk).update(purge_after=timezone.now() - timedelta(minutes=1))
        self.assertEqual(tasks.purge_expired_logs(), 1)
        self.assertFalse(Fight.objects.filter(pk=fight.pk).exists())
        self.assertTrue(Fight.objects.filter(pk=self.late.pk).exists())

    def test_a_restored_fight_is_not_purged(self):
        fight = self.delete()
        Fight.objects.filter(pk=fight.pk).update(purge_after=timezone.now() - timedelta(minutes=1))
        deletion.restore_fight(fight, self.user)
        self.assertEqual(deletion.purge_expired_fights().fights, 0)
        self.assertEqual(Fight.objects.count(), 2)


class DeletionViewTest(ViewTestCase):
    def post(self, name: str, user, data=None, fight=None):
        self.login(user)
        with self.captureOnCommitCallbacks(execute=False):
            return self.client.post(reverse(f"fightlog:{name}", args=[(fight or self.fight).pk]), data or {})

    def deleted(self, reason: str = "") -> Fight:
        deletion.delete_fight(self.fight, self.curator, reason)
        return Fight.objects.get(pk=self.fight.pk)

    def test_the_permission_says_what_it_allows(self):
        self.assertIn("delete any fight", Permission.objects.get(codename="curate_fights").name)

    def test_only_curators_delete_and_restore(self):
        for user in (self.member, self.owner, self.outsider):  # the owner uploaded this fight's logs
            self.assertEqual(self.post("delete_fight", user).status_code, 302)
            self.assertFalse(Fight.objects.get(pk=self.fight.pk).is_deleted)
        response = self.post("delete_fight", self.curator, {"reason": "test fleet"})
        self.assertRedirects(response, self.fight.get_absolute_url(), fetch_redirect_response=False)
        fight = Fight.objects.get(pk=self.fight.pk)
        self.assertEqual((fight.is_deleted, fight.deleted_reason, fight.deleted_by), (True, "test fleet", self.curator))
        for user in (self.member, self.owner):
            self.post("restore_fight", user)
            self.post("purge_fight", user)
            self.assertTrue(Fight.objects.get(pk=self.fight.pk).is_deleted)
        self.post("restore_fight", self.curator)
        self.assertFalse(Fight.objects.get(pk=self.fight.pk).is_deleted)
        self.assertEqual(self.client.get(reverse("fightlog:delete_fight", args=[self.fight.pk])).status_code, 405)

    def test_the_fight_list_hides_deleted_fights(self):
        url = reverse("fightlog:index")
        self.login(self.curator)
        page = self.client.get(url)
        self.assertContains(page, self.fight.title)
        self.assertContains(page, "Show deleted")
        self.assertContains(page, "bulk-form")
        self.deleted("not a real fight")
        self.assertNotContains(self.client.get(url), self.fight.title)
        shown = self.client.get(url, {"deleted": "on"})
        self.assertContains(shown, self.fight.title)
        self.assertContains(shown, "Deleted by curator")
        self.assertContains(shown, "not a real fight")
        self.assertContains(shown, "Restore selected")
        # Searching still works on deleted fights, and the option survives paging.
        self.assertContains(self.client.get(url, {"deleted": "on", "who": "Pilot 001"}), self.fight.title)
        self.assertEqual(shown.context["query"], "deleted=on")
        # The option does nothing for anyone else, uploaders included.
        for user in (self.member, self.owner):
            self.login(user)
            page = self.client.get(url, {"deleted": "on"})
            self.assertNotContains(page, self.fight.title)
            self.assertNotContains(page, "Show deleted")
            self.assertNotContains(page, "bulk-form")

    def test_a_deleted_fight_is_not_found_except_by_curators(self):
        self.deleted("why")
        pk = self.fight.pk
        urls = [
            reverse("fightlog:fight", args=[pk]),
            reverse("fightlog:api_analysis", args=[pk]),
            reverse("fightlog:api_events", args=[pk]),
            reverse("fightlog:api_pilot", args=[pk]) + "?key=p:Pilot 001",
            reverse("fightlog:api_fight_status", args=[pk]),
        ]
        for user in (self.member, self.owner):
            self.login(user)
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 404, url)
            rename = self.client.post(reverse("fightlog:edit", args=[pk, "rename"]), {"title": "x"})
            self.assertEqual(rename.status_code, 404)
        self.login(self.curator)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        page = self.client.get(urls[0])
        self.assertContains(page, "This fight is deleted.")
        self.assertContains(page, "Reason: why")
        self.assertContains(page, "Restore")
        self.assertContains(page, "Delete for good now")
        self.assertNotContains(page, "Edit this fight")
        self.assertNotContains(page, "Post to Discord")

    def test_a_deleted_fight_cannot_be_edited_merged_into_or_posted(self):
        other = Fight.objects.create(title="Other", start_at=self.fight.start_at, end_at=self.fight.end_at)
        self.deleted()
        self.login(self.curator)
        url = reverse("fightlog:edit", args=[self.fight.pk, "rename"])
        self.assertEqual(self.client.post(url, {"title": "x"}).status_code, 403)
        # A deleted fight isn't offered as a merge or move target, and is refused as one.
        self.assertNotIn(self.fight, self.client.get(other.get_absolute_url()).context["other_fights"])
        url = reverse("fightlog:edit", args=[other.pk, "merge"])
        merge = self.client.post(url, {"other": self.fight.pk}, follow=True)
        self.assertContains(merge, f"Fight #{self.fight.pk} is deleted. Restore it first.")
        self.assertEqual(Fight.objects.filter(pk__in=[self.fight.pk, other.pk]).count(), 2)
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
        post = self.client.post(reverse("fightlog:discord", args=[self.fight.pk]), {"webhook": webhook.pk})
        self.assertEqual(post.status_code, 404)

    def test_the_delete_card_is_for_curators(self):
        url = reverse("fightlog:fight", args=[self.fight.pk])
        self.login(self.owner)
        self.assertNotContains(self.client.get(url), "delete-form")
        self.login(self.curator)
        page = self.client.get(url)
        self.assertContains(page, "delete-form")
        self.assertContains(page, "restore it for 7 days")

    def test_purge_now(self):
        self.assertEqual(self.post("purge_fight", self.curator).status_code, 302)
        self.assertTrue(Fight.objects.filter(pk=self.fight.pk).exists())  # delete it first
        self.deleted()
        log_ids = set(self.fight.engagements.values_list("log", flat=True))
        with cache_lock(f"rebuild-{self.fight.pk}"):
            self.post("purge_fight", self.curator)
        self.assertTrue(Fight.objects.filter(pk=self.fight.pk).exists())
        response = self.post("purge_fight", self.curator)
        self.assertRedirects(response, reverse("fightlog:index") + "?deleted=on", fetch_redirect_response=False)
        self.assertFalse(Fight.objects.filter(pk=self.fight.pk).exists())
        shared = set(Engagement.objects.filter(log__in=log_ids).values_list("log", flat=True))
        self.assertEqual(set(CombatLog.objects.filter(pk__in=log_ids).values_list("pk", flat=True)), shared)
        self.assertEqual(self.client.get(reverse("fightlog:fight", args=[self.fight.pk])).status_code, 404)

    def test_bulk_delete_and_restore(self):
        url = reverse("fightlog:bulk")
        ids = list(Fight.objects.values_list("pk", flat=True))
        back = reverse("fightlog:index") + "?deleted=on"
        self.login(self.owner)
        self.client.post(url, {"action": "delete", "fights": ids})
        self.assertFalse(Fight.objects.filter(deleted_at__isnull=False).exists())
        self.login(self.curator)
        self.assertEqual(self.client.post(url, {"action": "purge", "fights": ids}).status_code, 403)
        response = self.client.post(url, {"action": "delete", "fights": ids + ["x"], "reason": "cleanup", "next": back})
        self.assertRedirects(response, back, fetch_redirect_response=False)
        self.assertEqual(Fight.objects.filter(deleted_reason="cleanup").count(), len(ids))
        evil = self.client.post(url, {"action": "restore", "fights": ids[:1], "next": "https://evil.example/"})
        self.assertRedirects(evil, reverse("fightlog:index"), fetch_redirect_response=False)
        self.assertEqual(Fight.objects.filter(deleted_at__isnull=False).count(), len(ids) - 1)
        self.client.post(url, {"action": "restore", "fights": ids})
        self.assertFalse(Fight.objects.filter(deleted_at__isnull=False).exists())
        nothing = self.client.post(url, {"action": "restore"}, follow=True)
        self.assertContains(nothing, "No fight was selected.", count=1)  # Alliance Auth's base shows it, once

    def test_uploaders_are_told_their_log_is_in_a_deleted_fight(self):
        fight = self.deleted()
        log = CombatLog.objects.filter(engagements__fight=fight).first()
        self.login(self.owner)
        page = self.client.get(reverse("fightlog:my_logs"))
        self.assertContains(page, "in a deleted fight")
        self.assertNotContains(page, fight.get_absolute_url())
        row = next(
            f for f in self.client.get(reverse("fightlog:api_log", args=[log.pk])).json()["fights"] if f["deleted"]
        )
        self.assertEqual(sorted(row), ["built", "deleted", "id"])  # no title, no link
        self.login(self.curator)
        row = next(
            f for f in self.client.get(reverse("fightlog:api_log", args=[log.pk])).json()["fights"] if f["deleted"]
        )
        self.assertEqual(row["url"], fight.get_absolute_url())
        # Uploaders can still delete their own log from a deleted fight.
        self.login(self.owner)
        with self.captureOnCommitCallbacks(execute=False):
            self.client.post(reverse("fightlog:delete_log", args=[log.pk]))
        self.assertFalse(CombatLog.objects.filter(pk=log.pk).exists())

    def test_help_explains_deleted_fights(self):
        self.login(self.member)
        self.assertContains(self.client.get(reverse("fightlog:help")), "For 7 days a curator can still restore it")


class LogPanelTest(DeletionTestCase):
    """The list of logs on the fight page."""

    def panel(self, user, fight: Fight) -> str:
        self.client.force_login(user)
        page = self.client.get(fight.get_absolute_url()).content.decode()
        return page[page.index('id="log-panel"') : page.index("</table>", page.index('id="log-panel"'))]

    def test_when_each_log_saw_the_fight(self):
        """The log's stretch in this fight, by the clock of the chart, with the whole log's behind it."""
        self.assertIn(">20:19:00–20:19:07<", self.panel(self.user, self.early))
        # The offset counts that this fight was built with. The log itself has the one of the fight rebuilt last.
        Fight.objects.filter(pk=self.early.pk).update(summary={"offsets": {str(self.shared.pk): 3}})
        Fight.objects.filter(pk=self.late.pk).update(summary={"offsets": {str(self.shared.pk): 0}})
        CombatLog.objects.filter(pk=self.shared.pk).update(clock_offset=9)
        self.early.refresh_from_db()
        panel = self.panel(self.user, self.early)
        self.assertIn(">20:18:57–20:19:04<", panel)
        self.assertIn("The whole log: 2026-10-25 20:18:57 to 2026-10-25 22:40:04", panel)
        self.assertIn(">3s<", panel)
        self.assertIn(">20:19:00–20:19:07<", panel)  # the other log
        panel = self.panel(self.user, self.late)
        self.assertIn(">22:40:00–22:40:07<", panel)
        self.assertIn(">0s<", panel)

    def test_only_curators_get_a_delete_button(self):
        url = reverse("fightlog:delete_log", args=[self.single.pk])
        self.assertIn(url, self.panel(self.user, self.early))
        contributor = make_user("contributor")
        CombatLogUpload.objects.create(log=self.single, user=contributor)
        panel = self.panel(contributor, self.early)
        self.assertIn("Exclude for everyone", panel)  # may edit the fight, and has the button in My logs
        self.assertNotIn(url, panel)
        self.assertNotIn(url, self.panel(self.user, self.delete()))  # restore it first

    def test_deleting_a_log_goes_back_to_a_page_that_stays(self):
        def after(fight):
            return re.findall('name="next" value="([^"]*)"', self.panel(self.user, fight))

        early, late, index = self.early.get_absolute_url(), self.late.get_absolute_url(), reverse("fightlog:index")
        self.assertEqual(after(self.early), [early, early])
        self.assertEqual(after(self.late), [index])  # its only log: the fight goes with it
        response = self.client.post(reverse("fightlog:delete_log", args=[self.shared.pk]), {"next": index})
        self.assertRedirects(response, index)
        self.assertFalse(CombatLog.objects.filter(pk=self.shared.pk).exists())
        self.assertEqual(after(self.early), [index])
        curation.set_notes(self.early, "keep it", self.user)
        self.assertEqual(after(self.early), [early])
        self.assertEqual(self.client.get(late).status_code, 200)  # until the rebuild


class DeletedAccountTest(DeletionTestCase):
    """A log stays when an account that uploaded it is deleted in Auth."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.others = [make_user(f"fc{n}", permissions=ALL_PERMS) for n in range(2)]
        for user in cls.others:
            data = combat_log("Pilot 006", (EARLY, ENEMY_A))
            again = ingest.accept_upload(user, "20261025_195145_90000006.txt", data)
            assert (again.status, again.log) == ("duplicate", cls.single)

    def assert_all_still_works(self):
        self.assertEqual(CombatLogUpload.objects.filter(log=self.single, user=None).count(), 2)
        self.client.force_login(self.user)
        page = self.client.get(self.early.get_absolute_url())
        self.assertContains(page, "Pilot 001, deleted user, deleted user")
        for name, found in (("owner", True), ("fc0", False)):
            fights = self.client.get(reverse("fightlog:index"), {"uploader": name})
            self.assertEqual(self.early.title in fights.content.decode(), found, name)
        with (
            mock.patch.object(ingest, "process_log", side_effect=RuntimeError("broken")),
            self.assertLogs("extensions.fightlog", "ERROR"),
        ):
            tasks.process_log(self.single.pk)
        self.assertEqual(self.user.notification_set.get().title, "Fight log processing failed")

    def test_two_uploaders_of_a_log_deleted_one_after_the_other(self):
        for user in self.others:
            user.delete()
        self.assert_all_still_works()

    def test_two_uploaders_of_a_log_deleted_together(self):
        User.objects.filter(pk__in=[user.pk for user in self.others]).delete()
        self.assert_all_still_works()

    def test_uploaders_are_listed_in_the_order_they_uploaded(self):
        """MariaDB lists them by account when nothing else is asked for, deleted ones first."""
        last = CombatLogUpload.objects.filter(log=self.single, user=self.others[1])
        last.update(uploaded_at=F("uploaded_at") - timedelta(hours=1))
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.early.get_absolute_url()), "fc1 main, Pilot 001, fc0 main")

    def test_the_uploader_of_record_is_the_first_one_left(self):
        self.assertEqual(self.single.uploader, self.user)
        self.user.delete()
        self.assertEqual(self.single.uploader, self.others[0])
        self.assertTrue(can_edit(self.others[0], self.early))
        User.objects.filter(pk__in=[user.pk for user in self.others]).delete()
        self.assertIsNone(self.single.uploader)


class UploadMigrationTest(TransactionTestCase):
    """Forward from the version in which every upload needed an account, and back, as uninstalling does too."""

    serialized_rollback = True

    def test_uploads_go_to_a_shared_user(self):
        self.addCleanup(call_command, "migrate", "fightlog", verbosity=0)
        logs = [CombatLog.objects.create(listener_name=name, sha256=name, raw_gz=b"") for name in "ab"]
        for log in (logs[0], logs[0], logs[1]):
            CombatLogUpload.objects.create(log=log)
        call_command("migrate", "fightlog", "0006", verbosity=0)
        uploads = CombatLogUpload.objects.order_by("log").values_list("log", "user__username")
        self.assertEqual(list(uploads), [(log.pk, "deleted") for log in logs])
        somebody = User.objects.create_user("somebody")
        CombatLogUpload.objects.create(log=logs[0], user=somebody)
        call_command("migrate", "fightlog", verbosity=0)
        self.assertEqual(
            sorted(CombatLogUpload.objects.values_list("log", "user"), key=str),
            sorted([(logs[0].pk, None), (logs[0].pk, somebody.pk), (logs[1].pk, None)], key=str),
        )


class AdminTest(DeletionTestCase):
    """The Django admin deletes logs like the plugin's own pages do, and leaves fights to those."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = User.objects.create_superuser("root")
        with offline():
            for fight in Fight.objects.all():
                rebuild_fight(fight.pk)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def post(self, name: str, *args, **data):
        with offline(), self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse(f"admin:fightlog_{name}", args=args), data)

    def test_deleting_a_log_rebuilds_its_fights(self):
        pilots = self.early.participants.filter(name="Pilot 006")
        self.assertEqual((self.early.summary["logs"], pilots.count()), (2, 1))
        self.assertEqual(self.post("combatlog_delete", self.single.pk, post="yes").status_code, 302)
        self.assertFalse(CombatLog.objects.filter(pk=self.single.pk).exists())
        self.early.refresh_from_db()
        self.assertTrue(self.early.is_built)
        self.assertEqual((self.early.summary["logs"], pilots.count()), (1, 0))
        change = self.early.changes.get()
        self.assertEqual((change.action, change.user), (FightChange.Action.DELETE_LOG, self.admin))
        self.assertEqual(change.details["listener"], "Pilot 006")

    def test_deleting_several_logs(self):
        logs = [self.shared.pk, self.single.pk]
        self.post("combatlog_changelist", action="delete_selected", _selected_action=logs, post="yes")
        self.assertFalse(CombatLog.objects.exists())
        self.assertFalse(Fight.objects.exists())  # nothing is left of them

    def test_fights_are_not_deleted_here(self):
        self.assertEqual(self.post("fight_delete", self.early.pk, post="yes").status_code, 403)
        self.post("fight_changelist", action="delete_selected", _selected_action=[self.early.pk], post="yes")
        self.assertTrue(Fight.objects.filter(pk=self.early.pk).exists())
        page = self.client.get(reverse("admin:fightlog_fight_changelist"))
        self.assertNotContains(page, "delete_selected")
        self.assertContains(page, "Fights can&#x27;t be deleted here.")
        page = self.client.get(reverse("admin:fightlog_fight_change", args=[self.early.pk]))
        self.assertNotContains(page, reverse("admin:fightlog_fight_delete", args=[self.early.pk]))
        self.assertContains(page, f'<a href="{self.early.get_absolute_url()}">its page</a>')

    def test_the_state_of_a_deleted_fight_is_shown_and_not_edited(self):
        self.delete(reason="a duel")
        url = reverse("admin:fightlog_fight_change", args=[self.early.pk])
        page = self.client.get(url)
        self.assertContains(page, "a duel")
        fields = page.context["adminform"].form.fields
        self.assertFalse({"deleted_at", "deleted_by", "deleted_reason", "purge_after"} & set(fields))
        self.assertIn("notes", fields)


__all__ = ["curation"]
