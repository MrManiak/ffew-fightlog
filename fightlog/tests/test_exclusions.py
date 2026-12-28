"""Excluding a log for everyone: only in the fight where it was done, and in every number that fight shows."""

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from fightlog.models import CombatLog, CombatLogUpload, Fight, LogExclusion
from fightlog.services import curation, discord, zkb
from fightlog.services.analysis import analysis, default_active_logs
from fightlog.services.rebuild import rebuild_fight

from .test_reparse import ENEMY_A, ENEMY_B, ENEMY_C, ReparseTestCase, at
from .utils import ALL_PERMS, FIVE_LOGS, fleet_owner, ingest_fixture, make_user, offline


def excluded_in(fight: Fight) -> set[int]:
    return set(fight.log_exclusions.values_list("log_id", flat=True))


class ExclusionTestCase(ReparseTestCase):
    def edit(self, fight: Fight, action: str, user=None, **data) -> int:
        """Post an edit like the fight page does. Returns the answer's status."""
        self.client.force_login(user or self.user)
        with offline(), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("fightlog:edit", args=[fight.pk, action]), data)
        return response.status_code

    def exclude(self, fight: Fight, log: CombatLog, reason: str = "", user=None) -> int:
        return self.edit(fight, "exclude", user, log=log.pk, reason=reason)


class OneFightTest(ExclusionTestCase):
    """Pilot 001's log is in both fights of the evening, Pilot 006's only in the early one."""

    def setUp(self):
        self.shared = self.upload(1, ("20:19:", ENEMY_A), ("22:40:", ENEMY_B))
        self.single = self.upload(6, ("20:19:", ENEMY_A))
        self.early, self.late = Fight.objects.order_by("start_at")

    def test_it_counts_only_in_the_fight_where_it_was_made(self):
        contributor = make_user("contributor")
        CombatLogUpload.objects.create(log=self.single, user=contributor)
        self.assertEqual(self.exclude(self.late, self.shared, user=contributor), 403)
        before = Fight.objects.values("data_version", "is_curated", "summary").get(pk=self.late.pk)
        self.assertEqual(self.exclude(self.early, self.shared, "other fight", contributor), 302)
        self.assertEqual(default_active_logs(self.early), {self.single.pk})
        self.assertEqual(default_active_logs(self.late), {self.shared.pk})
        self.assertEqual(Fight.objects.values(*before).get(pk=self.late.pk), before)
        self.assertFalse(self.late.changes.exists())
        page = self.client.get(self.early.get_absolute_url())
        self.assertContains(page, 'title="other fight"')
        self.assertNotContains(self.client.get(self.late.get_absolute_url()), "Re-include")

        self.exclude(self.late, self.shared)
        self.assertEqual(self.edit(self.early, "include", contributor, log=self.shared.pk), 302)
        self.assertEqual((excluded_in(self.early), excluded_in(self.late)), (set(), {self.shared.pk}))
        actions = self.early.changes.filter(action__in=["exclude", "include"]).values_list("action", flat=True)
        self.assertEqual(list(actions), ["include", "exclude"])

    def test_excluding_again_changes_the_reason(self):
        self.exclude(self.early, self.shared, "bad clock")
        self.exclude(self.early, self.shared, "wrong fight")
        self.assertEqual(self.early.log_exclusions.get().reason, "wrong fight")

    def test_a_merge_keeps_it(self):
        self.exclude(self.late, self.shared, "bad clock")
        self.exclude(self.early, self.single, "a copy")
        merged = curation.merge_fights([self.early, self.late], self.user)
        reasons = dict(merged.log_exclusions.values_list("log_id", "reason"))
        self.assertEqual(reasons, {self.shared.pk: "bad clock", self.single.pk: "a copy"})
        self.assertEqual(LogExclusion.objects.count(), 2)

    def test_a_merge_of_two_fights_that_both_exclude_the_log(self):
        self.exclude(self.early, self.shared, "here")
        self.exclude(self.late, self.shared, "there")
        survivor = curation.merge_fights([self.early, self.late], self.user)
        self.assertEqual(survivor.log_exclusions.get().reason, "here")

    def test_a_log_moved_to_its_own_fight_counts_there(self):
        self.exclude(self.early, self.shared, "wrong fight")
        curation.move_engagement(self.early.engagements.get(log=self.shared), self.late, self.user)
        self.assertEqual(excluded_in(self.late), set())
        merged = curation.merge_fights([self.late, self.early], self.user)
        self.assertEqual(excluded_in(merged), set())

    def test_both_halves_of_a_split_keep_it(self):
        log = self.upload(7, ("21:19:", ENEMY_C), ("21:20:", ENEMY_C))
        other = self.upload(13, ("21:20:", ENEMY_C))
        fight = self.fight_of(log)
        self.exclude(fight, log, "bad clock")
        new = curation.split_fight(fight, at("21:20:00"), self.user)
        self.assertEqual(default_active_logs(new), {other.pk})
        self.assertEqual([e.reason for e in LogExclusion.objects.order_by("fight")], ["bad clock"] * 2)
        self.assertEqual([excluded_in(half) for half in (fight, new)], [{log.pk}] * 2)
        # The other half knows nothing of a log that isn't in it.
        self.exclude(new, other)
        self.assertEqual(excluded_in(fight), {log.pk})

    def test_parsing_the_log_again_keeps_it(self):
        self.exclude(self.early, self.shared)
        self.reparse()
        self.assertEqual((excluded_in(self.early), excluded_in(self.late)), ({self.shared.pk}, set()))
        self.assertEqual(default_active_logs(self.early), {self.single.pk})

    def test_a_log_with_two_stretches_in_the_fight(self):
        self.upload(7, *((f"21:{minute}:", ENEMY_C) for minute in (10, 13, 16, 19, 22)))
        log = self.upload(13, ("21:10:", ENEMY_C), ("21:22:", ENEMY_C))
        fight = self.fight_of(log)
        self.assertEqual(fight.engagements.filter(log=log).count(), 2)
        self.assertEqual(self.exclude(fight, log), 302)
        self.assertEqual(excluded_in(fight), {log.pk})
        self.assertEqual(self.edit(fight, "include", log=log.pk), 302)
        self.assertEqual(excluded_in(fight), set())


class NumbersTest(ExclusionTestCase):
    """What the header, the fight list and Discord say goes by the logs that count."""

    def setUp(self):
        self.stays = self.upload(1, ("20:19:", ENEMY_A), ("20:21:", ENEMY_A))
        self.leaves = self.upload(6, ("20:19:", ENEMY_A), ("20:23:", ENEMY_B), ("20:26:", ENEMY_B))
        self.fight = Fight.objects.get()

    def summary(self) -> dict:
        self.fight.refresh_from_db()
        self.assertTrue(self.fight.is_built)
        pilots = {side.order: self.fight.summary["pilots"].get(str(side.pk), 0) for side in self.fight.sides.all()}
        return {
            "logs": self.fight.summary["logs"],
            "events": self.fight.summary["events"],
            "pilots": pilots,
            "coverage": self.fight.summary["coverage"],
            "time": (self.fight.start_at, self.fight.end_at),
        }

    WHOLE = {
        "logs": 2,
        "events": 40,
        "pilots": {0: 2, 1: 2},
        "coverage": {"logged": 2, "pilots": 2},
        "time": (at("20:19:00"), at("20:26:07")),
    }

    def test_an_excluded_log_counts_nowhere(self):
        self.assertEqual(self.summary(), self.WHOLE)
        self.exclude(self.fight, self.leaves)
        without = self.summary()
        self.assertEqual(
            without,
            {
                "logs": 1,
                "events": 16,
                "pilots": {0: 1, 1: 1},
                "coverage": {"logged": 1, "pilots": 1},
                "time": (at("20:19:00"), at("20:21:07")),
            },
        )
        page = self.client.get(self.fight.get_absolute_url())
        self.assertContains(page, "1 of 1 friendly pilots uploaded")
        self.assertContains(page, "20:19:00 – 20:21:07 EVE")
        row = self.client.get(reverse("fightlog:index")).context["rows"][0]
        self.assertEqual((row["logs"], [side["pilots"] for side in row["sides"]]), (1, [1, 1]))
        embed = discord.build_message(self.fight)["embeds"][0]
        self.assertIn("20:19–20:21 EVE · 1 logs", embed["description"])
        self.assertTrue(embed["fields"][1]["value"].startswith("1 pilots"))

        self.edit(self.fight, "include", log=self.leaves.pk)
        self.assertEqual(self.summary(), self.WHOLE)

    def test_its_pilots_stay_listed_but_it_places_nobody(self):
        sides = dict(self.fight.participants.values_list("name", "side__order"))
        self.assertEqual(sides, {"Pilot 001": 0, "Pilot 006": 0, "A": 1, "B": 1})
        self.exclude(self.fight, self.leaves)
        sides = dict(self.fight.participants.values_list("name", "side__order"))
        self.assertEqual(sides, {"Pilot 001": 0, "Pilot 006": 0, "A": 1, "B": None})
        # A viewer who switches the log on for themselves still sees what it says.
        both = analysis(Fight.objects.get(), {self.stays.pk, self.leaves.pk}, None, 30, False)
        self.assertIn("B", {pilot["name"] for pilot in both["pilots"]})

    def test_with_every_log_excluded_nobody_is_counted(self):
        sides = dict(self.fight.participants.values_list("name", "side__order"))
        for log in (self.stays, self.leaves):
            self.exclude(self.fight, log)
        nothing = self.summary()
        self.assertEqual((nothing["logs"], nothing["events"], nothing["pilots"]), (0, 0, {0: 0, 1: 0}))
        self.assertEqual(nothing["coverage"], {"logged": 0, "pilots": 0})
        self.assertEqual(nothing["time"], self.WHOLE["time"])
        self.assertEqual(dict(self.fight.participants.values_list("name", "side__order")), sides)

    def test_kills_are_looked_up_again_once_the_log_counts_again(self):
        """A check made without the log looked at a shorter fight."""
        self.exclude(self.fight, self.leaves)
        checked = Fight.objects.filter(pk=self.fight.pk)
        checked.update(zkb_checked_at=timezone.now(), zkb_coverage=zkb.coverage(self.fight))
        self.assertTrue(zkb.is_covered(self.fight))
        self.edit(self.fight, "include", log=self.leaves.pk)
        self.assertFalse(zkb.is_covered(self.fight))


class ReferenceFightTest(TestCase):
    def test_the_numbers_are_those_of_the_fight_without_the_log(self):
        user = fleet_owner(permissions=ALL_PERMS)
        with offline():
            logs, _ = ingest_fixture(user, FIVE_LOGS)
        fight = max(Fight.objects.all(), key=lambda f: f.engagements.count())

        def numbers():
            with offline():
                rebuild_fight(fight.pk)
            fight.refresh_from_db()
            shown = {key: fight.summary[key] for key in ("logs", "events", "pilots", "coverage")}
            return shown, fight.start_at, fight.end_at, fight.title

        whole = numbers()
        for log in logs:
            with self.subTest(log=log.listener_name):
                curation.set_excluded(fight, log, True, "", user)
                excluded = numbers()
                self.assertNotEqual(excluded, whole)
                engagements = list(log.engagements.filter(fight=fight))
                log.engagements.filter(fight=fight).update(fight=None)
                Fight.objects.filter(pk=fight.pk).update(built_version=0)
                self.assertEqual(numbers(), excluded)
                for engagement in engagements:
                    engagement.save()
                curation.set_excluded(fight, log, False, "", user)
                self.assertEqual(numbers(), whole)


class UpgradeTest(TransactionTestCase):
    """An exclusion used to be a mark on the log, which counted in all its fights."""

    serialized_rollback = True

    def migrate(self, name: str):
        executor = MigrationExecutor(connection)
        executor.migrate([("fightlog", name)])
        return MigrationExecutor(connection).loader.project_state([("fightlog", name)]).apps

    def test_todays_exclusions_stay_in_all_their_fights(self):
        self.addCleanup(call_command, "migrate", "fightlog", verbosity=0)
        apps = self.migrate("0004_group_moves")
        old = {name: apps.get_model("fightlog", name) for name in ("CombatLog", "Engagement", "Fight")}
        user = apps.get_model("auth", "User").objects.create(username="curator")
        when = at("23:00:00")
        excluded = old["CombatLog"].objects.create(
            listener_name="A",
            sha256="a",
            raw_gz=b"",
            excluded=True,
            excluded_reason="bad clock",
            excluded_by=user,
            excluded_at=when,
        )
        counted = old["CombatLog"].objects.create(listener_name="B", sha256="b", raw_gz=b"")
        fights = [old["Fight"].objects.create(title=str(n), start_at=when, end_at=when) for n in range(2)]
        for log, fight in ((excluded, 0), (excluded, 0), (excluded, 1), (counted, 1)):
            old["Engagement"].objects.create(log=log, fight=fights[fight], start_at=when, end_at=when, store=b"")

        self.migrate("0006_remove_combatlog_excluded")
        rows = LogExclusion.objects.order_by("fight").values_list("fight", "log", "reason", "user", "at")
        self.assertEqual(list(rows), [(fight.pk, excluded.pk, "bad clock", user.pk, when) for fight in fights])

        old_log = self.migrate("0004_group_moves").get_model("fightlog", "CombatLog").objects
        self.assertEqual(
            list(old_log.order_by("listener_name").values_list("excluded", "excluded_reason", "excluded_at")),
            [(True, "bad clock", when), (False, "", None)],
        )
