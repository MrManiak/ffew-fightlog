"""Two people edit the same fight at the same moment. MariaDB must not have to refuse one of them."""

import threading
from contextlib import ExitStack, suppress
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.db.models import QuerySet
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from fightlog import locks
from fightlog.models import (
    AttributionOverride,
    CombatLog,
    DiscordPost,
    DiscordWebhook,
    Engagement,
    Fight,
    FightChange,
    LogExclusion,
    Side,
    Tag,
)
from fightlog.services import curation, ingest
from fightlog.services.resolve import solar_system_by_name

from .test_deletion import combat_log
from .utils import ALL_PERMS, fleet_owner, offline

EARLY, LATE, ENEMY = "20:19:", "22:40:", "A[X](Rifter)"
WRITES = ("INSERT", "UPDATE", "DELETE")
SHARED = ("CombatLog", "Engagement", "Fight")  # what different edits have in common


class TwoFights:
    """Pilot 001's log is in both fights of the evening, Pilot 006's only in the early one."""

    def make_fights(self) -> None:
        self.user = fleet_owner(permissions=ALL_PERMS)
        self.both, self.single = self.upload(1, EARLY, LATE), self.upload(6, EARLY)
        self.early, self.late = Fight.objects.order_by("start_at")

    def upload(self, n: int, *minutes: str) -> CombatLog:
        data = combat_log(f"Pilot {n:03d}", *((minute, ENEMY) for minute in minutes))
        with mock.patch("fightlog.services.ingest._enqueue_processing"):
            log = ingest.accept_upload(self.user, f"20261025_195145_{90000000 + n}.txt", data).log
        ingest.process_log(log)
        return log

    # The edits read what they change like a request does: before they know about any other edit.

    def exclude(self, log: CombatLog, fight: Fight | None = None, excluded: bool = True) -> None:
        fight = Fight.objects.get(pk=(fight or self.early).pk)
        curation.set_excluded(fight, CombatLog.objects.get(pk=log.pk), excluded, "", self.user)

    def attribute(self, log: CombatLog) -> bool:
        actor = f"s:{log.pk}:hostile_act:Loki"
        return curation.attribute(Fight.objects.get(pk=self.early.pk), actor, "p:Pilot 006", self.user)

    def undo_attribute(self, log: CombatLog) -> bool:
        actor = f"s:{log.pk}:hostile_act:Loki"
        return curation.reset_attribution(Fight.objects.get(pk=self.early.pk), actor, self.user)

    def undo_system(self) -> bool:
        return curation.reset_system(Fight.objects.get(pk=self.early.pk), self.user)

    def move(self, log: CombatLog) -> None:
        engagement = Engagement.objects.get(log=log, fight=self.early)
        curation.move_engagement(engagement, Fight.objects.get(pk=self.late.pk), self.user)

    def split(self) -> Fight | None:
        fight = Fight.objects.get(pk=self.early.pk)
        return curation.split_fight(fight, self.early.start_at + timedelta(seconds=4), self.user)

    def merge(self) -> Fight:
        return curation.merge_fights(list(Fight.objects.filter(pk__in=[self.early.pk, self.late.pk])), self.user)

    def delete_log(self, log: CombatLog) -> list[int]:
        return curation.delete_log(CombatLog.objects.get(pk=log.pk), self.user)

    def set_side(self, undo: bool = False) -> None:
        fight = Fight.objects.get(pk=self.early.pk)
        if undo:
            curation.reset_side(fight, ["p:Pilot 006"], self.user)
        else:
            curation.set_side(fight, ["p:Pilot 006"], None, self.user)

    def simple_edits(self, fight: Fight) -> dict:
        """The edits that change nothing but the fight itself. They have read it already."""
        fight = Fight.objects.get(pk=fight.pk)
        side = Side.objects.create(fight=fight, order=0, name="Friendly")
        webhook = DiscordWebhook.objects.create(name="Ops", url="https://discord.com/api/webhooks/1/token")
        # A tag or a system that is new gets its row before the lock. These two are not new.
        Tag.objects.create(name="home")
        solar_system_by_name("Jita")
        return {
            "rename": lambda: curation.rename(fight, "Hole fight", self.user),
            "notes": lambda: curation.set_notes(fight, "We lost the logi", self.user),
            "tags": lambda: curation.set_tags(fight, ["home"], self.user),
            "system": lambda: curation.set_system(fight, "Jita", self.user),
            "side_rename": lambda: curation.rename_side(side, "WE", self.user),
            "discord": lambda: curation.add_discord_post(fight, webhook, self.user),
        }


class LockOrderTest(TwoFights, TestCase):
    def setUp(self):
        self.make_fights()

    def before_the_first_write(self, edit) -> list[str]:
        """The shared rows an edit locks before it writes anything, by their model and in this order."""
        steps, select_for_update = [], QuerySet.select_for_update

        def locking(queryset, *args, **kwargs):
            if queryset.model.__name__ in SHARED:
                steps.append(queryset.model.__name__)
            return select_for_update(queryset, *args, **kwargs)

        def executing(execute, sql, *args):
            if sql.startswith(WRITES):
                steps.append("write")
            return execute(sql, *args)

        with mock.patch.object(QuerySet, "select_for_update", locking), connection.execute_wrapper(executing):
            edit()
        self.assertIn("write", steps)
        return steps[: steps.index("write")]

    def test_every_edit_locks_first_and_in_the_same_order(self):
        Fight.objects.update(system_source=Fight.SystemSource.MANUAL)
        for name, edit, locked in (
            ("exclude", lambda: self.exclude(self.both), ["CombatLog", "Fight"]),
            ("include", lambda: self.exclude(self.both, excluded=False), ["CombatLog", "Fight"]),
            ("attribute", lambda: self.attribute(self.both), ["CombatLog", "Fight"]),
            ("attribute undone", lambda: self.undo_attribute(self.both), ["Fight"]),
            ("system undone", self.undo_system, ["Fight"]),
            ("side", self.set_side, ["Fight"]),
            ("side undone", lambda: self.set_side(undo=True), ["Fight"]),
            ("move", lambda: self.move(self.single), ["Engagement", "Fight"]),
            ("split", self.split, ["CombatLog", "Engagement", "Fight"]),
            ("merge", self.merge, ["Engagement", "Fight"]),
            ("delete log", lambda: self.delete_log(self.both), ["CombatLog", "Engagement", "Fight"]),
        ):
            with self.subTest(name):
                self.assertEqual(self.before_the_first_write(edit), locked)

    def test_the_simple_edits_lock_their_fight_first(self):
        for name, edit in self.simple_edits(self.early).items():
            with self.subTest(name):
                self.assertEqual(self.before_the_first_write(edit), ["Fight"])


class TooLateTest(TwoFights, TestCase):
    """The other edit was first, and what this one is about is gone."""

    def setUp(self):
        self.make_fights()

    def test_a_fight_merged_by_somebody_else(self):
        stale = list(Fight.objects.all())
        merged = self.merge()
        self.assertEqual(curation.merge_fights(stale, self.user), merged)
        self.assertEqual(merged.changes.filter(action=FightChange.Action.MERGE).count(), 1)
        Fight.objects.all().delete()
        with self.assertRaises(Fight.DoesNotExist):
            curation.merge_fights(stale, self.user)

    def test_a_merge_keeps_what_was_edited_meanwhile(self):
        stale = list(Fight.objects.all())
        curation.rename(self.early, "Hole fight", self.user)
        self.attribute(self.both)
        at = AttributionOverride.objects.get().at
        merged = curation.merge_fights(stale, self.user)
        merged.refresh_from_db()
        self.assertEqual((merged.title, merged.title_is_manual), ("Hole fight", True))
        override = merged.attribution_overrides.get()
        self.assertEqual((override.log, override.user, override.at), (self.both, self.user, at))

    def test_a_fight_split_by_somebody_else(self):
        self.assertTrue(self.split())
        self.assertIsNone(self.split())
        self.assertEqual(Fight.objects.count(), 3)
        self.client.force_login(self.user)
        self.early.refresh_from_db()
        # The page still showed the whole fight.
        Fight.objects.filter(pk=self.early.pk).update(end_at=self.early.end_at + timedelta(minutes=1))
        at = f"{self.early.end_at + timedelta(seconds=1):%Y-%m-%d %H:%M:%S}"
        url = reverse("fightlog:edit", args=[self.early.pk, "split"])
        self.assertContains(self.client.post(url, {"at": at}, follow=True), "Pick a split time inside the fight.")
        self.assertEqual(Fight.objects.count(), 3)

    def test_a_log_deleted_by_somebody_else(self):
        stale = CombatLog.objects.get(pk=self.both.pk)
        self.assertEqual(self.delete_log(self.both), [self.early.pk, self.late.pk])
        self.assertEqual(curation.delete_log(stale, self.user), [])
        self.assertFalse(self.attribute(stale))
        self.assertEqual(FightChange.objects.filter(action=FightChange.Action.DELETE_LOG).count(), 2)

    def test_a_fight_merged_away_before_an_edit_is_saved(self):
        edits = self.simple_edits(self.late)
        self.assertEqual(self.merge(), self.early)
        for name, edit in edits.items():
            with self.subTest(name), self.assertRaises(Fight.DoesNotExist):
                edit()
        self.assertEqual(FightChange.objects.get().action, FightChange.Action.MERGE)
        self.assertFalse(DiscordPost.objects.exists())

    def test_the_page_says_that_it_is_gone(self):
        self.client.force_login(self.user)
        engagement = self.single.engagements.get()
        side = Side.objects.create(fight=self.early, order=0, name="Friendly")
        webhook = DiscordWebhook.objects.create(name="Ops", url="https://discord.com/api/webhooks/1/token")
        with (
            mock.patch("fightlog.services.curation._lock", return_value=set()),
            mock.patch("fightlog.tasks.post_fight_to_discord.apply_async") as send,
        ):
            for action, data in (
                ("exclude", {"log": self.single.pk}),
                ("move", {"engagement": engagement.pk, "target": self.late.pk}),
                ("rename", {"title": "Hole fight"}),
                ("notes", {"notes": "We lost the logi"}),
                ("tags", {"tags": "home"}),
                ("system", {"system": "Jita"}),
                ("side_rename", {"side": side.pk, "name": "WE"}),
            ):
                with self.subTest(action):
                    response = self.client.post(reverse("fightlog:edit", args=[self.early.pk, action]), data)
                    self.assertEqual(response.status_code, 404)
            response = self.client.post(reverse("fightlog:discord", args=[self.early.pk]), {"webhook": webhook.pk})
            self.assertEqual(response.status_code, 404)
        send.assert_not_called()
        self.assertFalse(FightChange.objects.exists())

    def test_a_log_deleted_while_the_page_of_its_fight_loads(self):
        """The page has read the log's stretches, and must not go back to the database for them."""
        self.client.force_login(self.user)
        with mock.patch.object(Engagement, "refresh_from_db", side_effect=Engagement.DoesNotExist):
            response = self.client.get(reverse("fightlog:fight", args=[self.early.pk]))
        for log in (self.both, self.single):
            engagement = log.engagements.get(fight=self.early)
            self.assertContains(response, f'<option value="{engagement.pk}">{log.listener_name} ')


@skipUnlessDBFeature("has_select_for_update")
class SimultaneousEditTest(TwoFights, TransactionTestCase):
    """The real thing. SQLite has no such locks, so this only runs when the tests use MariaDB or MySQL."""

    serialized_rollback = True  # as UpgradeTest needs it, in whichever order they run

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(offline())
        stack.enter_context(mock.patch("fightlog.services.curation.queue_rebuilds"))
        self.make_fights()

    def at_once(self, *edits) -> None:
        """Run edits side by side. After each write they wait for each other, until one is held up by the other."""
        gate, errors = threading.Barrier(len(edits)), []

        def meet():
            try:
                gate.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass

        def executing(execute, sql, *args):
            result = execute(sql, *args)
            if sql.startswith(WRITES) or "FOR UPDATE" in sql:
                meet()
            return result

        def run(edit):
            try:
                meet()
                with connection.execute_wrapper(executing):
                    edit()
            except Exception as ex:  # noqa: BLE001 - a thread's error would go unnoticed
                errors.append(ex)
            finally:
                gate.abort()
                connection.close()

        threads = [threading.Thread(target=run, args=[edit]) for edit in edits]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

    def test_exclude_and_exclude(self):
        self.at_once(lambda: self.exclude(self.both), lambda: self.exclude(self.single))
        self.assertEqual(LogExclusion.objects.filter(fight=self.early).count(), 2)

    def test_the_same_log(self):
        self.at_once(lambda: self.exclude(self.both), lambda: self.exclude(self.both))
        self.assertEqual(LogExclusion.objects.filter(fight=self.early).count(), 1)

    def test_attribute_and_attribute(self):
        self.at_once(lambda: self.attribute(self.both), lambda: self.attribute(self.single))
        self.assertEqual(self.early.attribution_overrides.count(), 2)

    def test_move_and_move(self):
        self.at_once(lambda: self.move(self.both), lambda: self.move(self.single))
        self.assertEqual(self.late.engagements.count(), 3)

    def test_move_and_exclude(self):
        self.at_once(lambda: self.move(self.single), lambda: self.exclude(self.both, self.late))
        self.assertEqual((self.late.engagements.count(), self.late.log_exclusions.count()), (2, 1))

    def test_split_and_split(self):
        events = sum(Engagement.objects.values_list("event_count", flat=True))
        self.at_once(self.split, self.split)
        self.assertEqual(Fight.objects.count(), 3)
        self.assertEqual(sum(Engagement.objects.values_list("event_count", flat=True)), events)

    def test_split_and_delete(self):
        self.at_once(self.split, lambda: self.delete_log(self.both))
        self.assertEqual(set(Engagement.objects.values_list("log", flat=True)), {self.single.pk})

    def test_merge_and_attribute(self):
        self.at_once(self.merge, lambda: self.attribute(self.both))
        self.assertEqual(AttributionOverride.objects.get().fight, Fight.objects.get())

    def test_merge_and_simple_edits(self):
        """Whoever is first: an edit is saved with its history or not at all."""
        for name in ("rename", "notes", "tags", "system", "side_rename", "discord"):
            with self.subTest(name):
                Fight.objects.all().delete()
                CombatLog.objects.all().delete()
                DiscordWebhook.objects.all().delete()
                Tag.objects.all().delete()
                self.both, self.single = self.upload(1, EARLY, LATE), self.upload(6, EARLY)
                self.early, self.late = Fight.objects.order_by("start_at")
                edit = self.simple_edits(self.late)[name]

                def unless_gone(edit=edit):
                    with suppress(Fight.DoesNotExist):
                        edit()

                self.at_once(self.merge, unless_gone)
                fight = Fight.objects.get()
                saved = {
                    "rename": fight.title == "Hole fight",
                    "notes": "We lost the logi" in fight.notes,
                    "tags": fight.tags.exists(),
                    "system": fight.system_source == Fight.SystemSource.MANUAL,
                    "discord": fight.discord_posts.exists(),
                }
                changes = fight.changes.exclude(action=FightChange.Action.MERGE)
                if name in saved:  # a merge keeps no names of sides
                    self.assertEqual(changes.count(), saved[name])

    def test_delete_and_delete(self):
        self.at_once(lambda: self.delete_log(self.both), lambda: self.delete_log(self.single))
        self.assertFalse(CombatLog.objects.exists())

    def test_delete_and_exclude(self):
        self.at_once(lambda: self.delete_log(self.single), lambda: self.exclude(self.both))
        self.assertEqual(LogExclusion.objects.get().log, self.both)


class BrokenConnectionTest(TestCase):
    @mock.patch("fightlog.locks.close_old_connections")
    def test_a_transaction_keeps_its_connection(self, close):
        locks.drop_broken_connection()
        close.assert_not_called()
        with mock.patch.object(connection, "in_atomic_block", False):
            locks.drop_broken_connection()
        close.assert_called_once_with()
